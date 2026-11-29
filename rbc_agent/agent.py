"""Stage 5: the agent loop. Read the screen -> track the run -> pick the state -> decide -> act.

Each ``step()`` reads the screen once. Decisions for a dialog are made once per
screen content (screen, round, Cogs, offers), not once per read, so the same
click is never sent twice. The actor carries decisions out: ``DryRunActor``
only logs them (Watch); Stage 6 adds one that presses keys. Timeouts only
count when the actor is live, because in Watch you are the one acting.
"""

from __future__ import annotations

from typing import Protocol

from .core.config import AppConfig
from .core.errors import RecoveryExhausted
from .core.state_machine import StateMachine
from .core.states import AgentState
from .core.timing import DEFAULT_CLOCK, CancelToken, Clock, interruptible_sleep
from .decision.engine import Decision, DecisionContext, decide
from .decision.hotbar import HotbarContext, HotbarState, slots_to_use
from .game.hive import BeeInfo, HiveProfile
from .game.rules import RBCRules
from .game.screens import ScreenState
from .game.state import DIALOGS, GameState, RunState

SCREEN_STATE = {
    "quest_choice": AgentState.RBC_SELECTING_QUEST,
    "bee_pick": AgentState.RBC_MANAGING_BEES,
    "upgrade_shop": AgentState.RBC_SELECTING_UPGRADES,
    "in_round": AgentState.RBC_FARMING,
    "unknown": AgentState.WAITING_FOR_RBC,
}

_VERB = {"choose_quest": "choose", "reroll_quest": "use the", "pick_bee": "pick", "buy_upgrade": "buy",
         "lock_upgrade": "lock", "press_slot": "press hotbar slot"}


def describe_decision(d: Decision, *, done: bool = False) -> str:
    """'Would choose Quest A (...)' for a dry run, 'Choose Quest A (...)' for something done."""
    if d.action == "wait":
        return f"Waiting: {d.reason}"
    verb = "start the round" if d.action == "start_round" else f"{_VERB[d.action]} {d.what}"
    text = verb[0].upper() + verb[1:] if done else f"Would {verb}"
    return text + (f" ({d.reason})" if d.reason else "")


class Eyes(Protocol):
    def read_state(self) -> ScreenState: ...


class Log(Protocol):
    def action(self, msg: str) -> None: ...
    def state(self, msg: str) -> None: ...
    def decision(self, msg: str) -> None: ...
    def recovery(self, msg: str) -> None: ...


class DryRunActor:
    """Logs what the agent would do and touches nothing."""

    live = False

    def __init__(self, log: Log):
        self.log = log

    def act(self, d: Decision) -> None:
        self.log.decision(describe_decision(d))


# Decision -> (dialog it is on, click point name in data/rbc_screens.json)
CLICKS = {"choose_quest": ("quest_choice", "card"), "reroll_quest": ("quest_choice", "reroll"),
          "pick_bee": ("bee_pick", "row"), "buy_upgrade": ("upgrade_shop", "row"),
          "lock_upgrade": ("upgrade_shop", "lock"), "start_round": ("upgrade_shop", "start_round")}


class LiveActor:
    """Carries decisions out with real clicks and key presses. ``act`` returns True only if
    it did something; it refuses (and says why, once) when the game isn't in front, the click
    point can't be trusted, or a hotbar key would land outside a round."""

    live = True

    def __init__(self, controller, eyes, log: Log):
        self.ctl, self.eyes, self.log = controller, eyes, log
        self._refused = ""

    def _refuse(self, why: str) -> bool:
        if why != self._refused:
            self.log.decision(f"Not clicking: {why}")
            self._refused = why
        return False

    def act(self, d: Decision) -> bool:
        if d.action == "press_slot":
            last = self.eyes.last
            if last is None or last.raw.kind != "in_round":
                return self._refuse("hotbar keys only during a round")
            if not self.eyes.game_focused():
                return self._refuse("Roblox is not the window in front")
            self.ctl.tap(str(d.target))
        else:
            kind, name = CLICKS[d.action]
            point, why = self.eyes.click_target(kind, name, d.target or 0)
            if point is None:
                return self._refuse(why)
            self.ctl.click(*point)
        self._refused = ""
        self.log.action(describe_decision(d, done=True))
        return True


class Agent:
    def __init__(self, cfg: AppConfig, rules: RBCRules, catalog: dict[str, BeeInfo], eyes: Eyes,
                 actor, log: Log, clock: Clock = DEFAULT_CLOCK):
        self.cfg, self.eyes, self.actor, self.log, self._clock = cfg, eyes, actor, log, clock
        self.run = RunState(cfg.detection, clock)
        self.machine = StateMachine(cfg, clock)
        self.ctx = DecisionContext(cfg, rules, catalog, HiveProfile.from_config(cfg.hive, catalog))
        self.hotbar = HotbarState()
        self._decided: tuple | None = None          # screen content the last decisions were for
        self._acted_at: float | None = None          # when the live actor last clicked on this content
        self._acted_on: tuple | None = None          # the screen content of that click
        self._failures = 0                            # clicks in a row that changed nothing
        self._round_first_seen: tuple[int | None, float] = (None, 0.0)

    def step(self) -> GameState:
        for event in self.run.observe(self.eyes.read_state()):
            self.log.state(event)
        gs = self.run.snapshot()
        if self.machine.go(SCREEN_STATE[gs.screen]):
            self._decided = None
        if gs.screen in DIALOGS:
            content = (gs.screen, gs.round_no, gs.cogs, gs.quest_offers, gs.bee_offers, gs.shop)
            if content != self._decided:
                if content != self._acted_on:
                    self._failures = 0                  # a different screen than the last click: it worked
                self._decided, self._acted_at = content, None
                self._carry_out(gs, decide(gs, self.ctx), content)
            elif self._acted_at is not None:
                self._check_stuck(gs)
        elif gs.screen == "in_round":
            self._hotbar(gs)
        return gs

    def _hotbar(self, gs: GameState) -> None:
        now = self._clock.now()
        if self._round_first_seen[0] != gs.round_no:
            self._round_first_seen = (gs.round_no, now)
        just_started = now - self._round_first_seen[1] <= self.cfg.hotbar.round_start_window_s
        # Where the player is (field / hive) is unknown until Stage 7, so only time-based phases are used.
        ctx = HotbarContext(now, in_round=True, round_no=gs.round_no or 0,
                            phase="round_start" if just_started else "unknown", time_left_s=gs.time_left_s)
        for n in slots_to_use(self.cfg.hotbar, ctx, self.hotbar, self.cfg.drives, self.ctx.hive):
            slot = self.cfg.hotbar.slot(n)
            done = self.actor.act(Decision("press_slot", n, f"{n} ({slot.item})", slot.use_when))
            if done or not self.actor.live:     # a dry run moves cooldowns as if it pressed
                self.hotbar.record(n, now)

    def _carry_out(self, gs: GameState, decisions: list[Decision], content: tuple) -> None:
        if not self.actor.live:
            for d in decisions:
                self.actor.act(d)
            return
        # Live: do only the first thing, then wait for the screen to change and decide again.
        for d in decisions:
            if d.action == "wait":
                self.log.decision(describe_decision(d))
                return
            if d.action == "lock_upgrade":
                self.log.decision(f"Not locking {d.what}: the lock state can't be read, "
                                  "and a second click would unlock it")
                continue
            if self.actor.act(d):
                self._acted_at, self._acted_on = self._clock.now(), content
                self._record(gs, d)
            else:
                self._decided = None                    # couldn't click (e.g. game not in front): try next read
            return

    def _record(self, gs: GameState, d: Decision) -> None:
        if d.action == "pick_bee":
            self.run.record_bee(gs.bee_offers[d.target].name)
        elif d.action == "buy_upgrade":
            self.run.record_upgrade(gs.shop[d.target].upgrade_id)
        elif d.action == "reroll_quest":
            self.run.record_free_reroll_used()

    def _check_stuck(self, gs: GameState) -> None:
        """After a click the screen should change. Click again only when a read made after the
        click still shows the same screen: without one, the click may have worked and the reads
        are just slow, and a second click could buy something twice."""
        limit = self.cfg.timeout_for(self.machine.state)
        now = self._clock.now()
        if limit is None or now - self._acted_at < limit or gs.seen_at <= self._acted_at:
            return
        self._failures += 1
        most = self.cfg.recovery.max_consecutive_failures
        if self._failures > most:
            raise RecoveryExhausted(f"{self.machine.state.value}: {most} clicks in a row changed nothing")
        self.log.recovery(f"Nothing changed {limit:.0f} s after the click, trying again ({self._failures}/{most})")
        self._decided = None

    def run_until_stopped(self, token: CancelToken, on_step=None) -> None:
        """Loop until the token is stopped (raises AutomationCancelled)."""
        while True:
            token.check()
            gs = self.step()
            if on_step is not None:
                on_step(gs, self.machine.state)
            interruptible_sleep(1.0 / self.cfg.scan_rates.ocr_hz, token=token, clock=self._clock)
