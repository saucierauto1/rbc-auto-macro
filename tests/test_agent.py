"""Stage 5: agent loop = run tracking + state machine + decisions, fed scripted screens."""

import pytest

from rbc_agent.agent import Agent, DryRunActor, describe_decision
from rbc_agent.core.config import parse_config
from rbc_agent.core.errors import AutomationCancelled, RecoveryExhausted
from rbc_agent.core.states import AgentState
from rbc_agent.core.timing import CancelToken, FakeClock
from rbc_agent.decision.engine import Decision
from rbc_agent.game.hive import load_catalog
from rbc_agent.game.rules import RBCRules
from rbc_agent.game.screens import BeeOffer, Objective, QuestOffer, ScreenState, ShopOffer

RULES = RBCRules.load()
CAT = load_catalog()
RED = Objective("collect_color_pollen", 187500, "red", text="collect 187,500 red pollen")
ANY = Objective("collect_pollen", 225000, text="collect 225,000 pollen")


def quest(a=(RED,), b=(ANY,), rnd=3, cogs=34):
    return ScreenState("quest_choice", round_no=rnd, cogs=cogs, free_rerolls=1,
                       quests=[QuestOffer(tuple(a), 11, ""), QuestOffer(tuple(b), 11, "")])


def bees(*names, rnd=3, cogs=34):
    return ScreenState("bee_pick", round_no=rnd, cogs=cogs, reroll_cost=5,
                       bees=[BeeOffer(n, n in CAT, 21, "") for n in names])


def shop(rows, rnd=3, cogs=34):
    return ScreenState("upgrade_shop", round_no=rnd, cogs=cogs, reroll_cost=5,
                       shop=[ShopOffer(n, i, p, 1, "") for n, i, p in rows])


def hud(rnd=3, t=297):
    return ScreenState("in_round", round_no=rnd, cogs=34, time_left_s=t, objectives=[ANY])


class Script:
    def __init__(self, *screens):
        self.screens = list(screens)

    def read_state(self):
        return self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]


class Log:
    def __init__(self):
        self.lines = []

    def action(self, m): self.lines.append(("action", m))
    def state(self, m): self.lines.append(("state", m))
    def decision(self, m): self.lines.append(("decision", m))
    def recovery(self, m): self.lines.append(("recovery", m))

    def of(self, kind):
        return [m for k, m in self.lines if k == kind]


class Recorder:
    def __init__(self, live=False):
        self.live, self.done = live, []

    def act(self, d):
        self.done.append(d)
        return True


def agent(screens, overrides=None, live=False, clock=None):
    cfg = parse_config({"hive": {"color_override": "red"}, **(overrides or {})})
    clock = clock or FakeClock()
    actor = Recorder(live)
    return Agent(cfg, RULES, CAT, Script(*screens), actor, Log(), clock), actor, clock


def steps(a, clock, n, dt=1.0):
    for _ in range(n):
        a.step()
        clock.advance(dt)


def test_quest_decided_once_per_screen_not_per_read():
    a, actor, clock = agent([quest()] * 10)
    steps(a, clock, 10)
    assert [(d.action, d.target) for d in actor.done] == [("choose_quest", 0)]   # red quest for a red hive
    assert a.machine.state is AgentState.RBC_SELECTING_QUEST


def test_half_read_card_means_wait_not_a_guess():
    a, actor, clock = agent([quest(b=())] * 4)
    steps(a, clock, 4)
    assert [d.action for d in actor.done] == ["wait"] and "quest B unreadable" in actor.done[0].reason


def test_two_bee_screens_in_one_round_each_decided_after_confirming():
    first, second = bees("Spicy", "Spicy", "Precise"), bees("Vector", "Ninja", "Vector")
    a, actor, clock = agent([first] * 3 + [second] * 3)
    steps(a, clock, 4)                                   # 3 reads confirm the first, 1 of the second
    assert len(actor.done) == 1 and actor.done[0].action == "pick_bee"
    steps(a, clock, 2)
    assert len(actor.done) == 2 and a.run.snapshot().bee_offers[0].name == "Vector"
    assert actor.done[0].target in (0, 1, 2) and actor.done[1].target in (0, 1, 2)


def test_unknown_bee_waits():
    a, actor, clock = agent([bees("Spicy", "Notabee")] * 3)
    steps(a, clock, 3)
    assert actor.done[0].action == "wait" and "Notabee" in actor.done[0].reason


def test_shop_rows_and_order_red_hive_skips_blue():
    rows = [("Overfit: Blue", "overfit_blue", 8), ("Credit", "credit", 7), ("Crypto", "crypto", 9)]
    a, actor, clock = agent([shop(rows)] * 3)
    steps(a, clock, 3)
    acts = [(d.action, d.target) for d in actor.done]
    assert acts[-1] == ("start_round", None)
    bought = {t for act, t in acts if act == "buy_upgrade"}
    assert 0 not in bought and bought <= {1, 2} and bought


def test_shop_same_upgrade_twice_maps_to_two_rows():
    rows = [("Credit", "credit", 7), ("Credit", "credit", 7)]
    a, actor, clock = agent([shop(rows, cogs=50)] * 3)
    steps(a, clock, 3)
    assert sorted(d.target for d in actor.done if d.action == "buy_upgrade") == [0, 1]


def test_shop_unreadable_price_waits():
    a, actor, clock = agent([shop([("Credit", "credit", None)])] * 3)
    steps(a, clock, 3)
    assert actor.done[0].action == "wait"


def test_timeout_only_when_live_then_retries():
    a, actor, clock = agent([quest()] * 30, live=True)
    steps(a, clock, 20)                                  # quest state times out after 15 s
    assert a.log.of("recovery") and [d.action for d in actor.done].count("choose_quest") == 2
    dry, dry_actor, dclock = agent([quest()] * 30, live=False)
    steps(dry, dclock, 20)
    assert not dry.log.of("recovery") and len(dry_actor.done) == 1


def test_hotbar_round_start_and_cooldown_in_dry_run():
    slots = [{"slot": 2, "item": "Glitter", "use_when": "round_start"},
             {"slot": 3, "item": "Micro-Converter", "use_when": "always", "every_s": 30}]
    a, actor, clock = agent([hud()] * 40, {"hotbar": {"slots": slots}})
    steps(a, clock, 40)
    pressed = [d.target for d in actor.done]
    assert pressed.count(2) == 1                         # round start: once
    assert pressed.count(3) == 2                         # every 30 s over ~37 s of round
    assert all(d.action == "press_slot" for d in actor.done)


def test_dry_run_actor_text_and_loop_stops():
    log = Log()
    DryRunActor(log).act(Decision("choose_quest", 1, "Quest B", "collect_pollen ranks highest"))
    assert log.of("decision") == ["Would choose Quest B (collect_pollen ranks highest)"]
    assert describe_decision(Decision("start_round")) == "Would start the round"
    a, _, clock = agent([quest()])
    token = CancelToken()
    seen = []

    def on_step(gs, state):
        seen.append(state)
        if len(seen) == 3:
            token.stop("test")
    with pytest.raises(AutomationCancelled):
        a.run_until_stopped(token, on_step)
    assert len(seen) == 3


# ------------------------------------------------------------------ Stage 6: live mode
def test_live_does_one_thing_then_waits_for_the_screen():
    rows = [("Credit", "credit", 7), ("Crypto", "crypto", 9)]
    after = [("Crypto", "crypto", 9)]
    a, actor, clock = agent([shop(rows)] * 4 + [shop(after, cogs=27)] * 4, live=True)
    steps(a, clock, 4)
    assert [d.action for d in actor.done] == ["buy_upgrade"] and actor.done[0].what == "Credit"
    assert a.run.snapshot().upgrades == (("credit", 1),)
    steps(a, clock, 4)                                   # Cogs dropped: new content, decide again
    assert [d.action for d in actor.done] == ["buy_upgrade", "buy_upgrade"]


def test_live_skips_lock_and_does_the_next_thing():
    cfg = {"upgrades": {"priority": ["nullify"], "lock_unaffordable_priority": True}}
    a, actor, clock = agent([shop([("Nullify", "nullify", 99)], cogs=5)] * 3, cfg, live=True)
    steps(a, clock, 3)
    assert [d.action for d in actor.done] == ["start_round"]
    assert any("Not locking Nullify" in m for m in a.log.of("decision"))


def test_live_wait_clicks_nothing():
    a, actor, clock = agent([quest(b=())] * 4, live=True)
    steps(a, clock, 4)
    assert actor.done == [] and any("quest B unreadable" in m for m in a.log.of("decision"))


def test_no_retry_without_a_fresh_read_after_the_click():
    unknown = ScreenState("unknown")
    a, actor, clock = agent([quest()] * 3 + [unknown] * 40, live=True)
    steps(a, clock, 25)                                  # reads fail after the click: never re-click
    assert [d.action for d in actor.done] == ["choose_quest"] and not a.log.of("recovery")


def test_gives_up_after_max_failures():
    a, actor, clock = agent([quest()] * 200, {"recovery": {"max_consecutive_failures": 2}}, live=True)
    with pytest.raises(RecoveryExhausted):
        steps(a, clock, 200)
    assert [d.action for d in actor.done].count("choose_quest") == 3   # first try + 2 retries


def test_refused_click_is_tried_again_next_read():
    class Refuses(Recorder):
        def act(self, d):
            self.done.append(d)
            return len(self.done) > 2                    # e.g. game window not in front twice
    a, _, clock = agent([quest()] * 10, live=True)
    a.actor = Refuses(live=True)
    steps(a, clock, 6)
    assert len(a.actor.done) == 3 and a._acted_at is not None


def test_live_actor_refuses_unsafe_clicks_and_keys():
    from rbc_agent.agent import LiveActor
    from rbc_agent.decision.engine import Decision

    class Eyes:
        last = None
        focused = True

        def game_focused(self):
            return self.focused

        def click_target(self, kind, name, index=0):
            return ((100 + index, 200), "") if self.focused else (None, "Roblox is not the window in front")

    class Ctl:
        def __init__(self):
            self.calls = []

        def click(self, x, y):
            self.calls.append(("click", x, y))

        def tap(self, k):
            self.calls.append(("tap", k))
    eyes, ctl, log = Eyes(), Ctl(), Log()
    live = LiveActor(ctl, eyes, log)
    assert live.act(Decision("choose_quest", 1, "Quest B")) and ctl.calls == [("click", 101, 200)]
    assert not live.act(Decision("press_slot", 2, "2 (Glitter)"))          # no round on screen
    eyes.focused = False
    assert not live.act(Decision("pick_bee", 0, "Spicy Bee"))
    assert not live.act(Decision("pick_bee", 0, "Spicy Bee"))
    assert log.of("decision").count("Not clicking: Roblox is not the window in front") == 1   # said once
    assert ctl.calls == [("click", 101, 200)]
