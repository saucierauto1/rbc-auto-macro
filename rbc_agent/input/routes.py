"""Stage 7: routes from your hive to each field, recorded by you and played back.

A route is the list of movement keys you pressed and when, starting right after a
reset (Roblox respawns you at your hive), so recording and playback start from
the same place. Keys are stored as actions ("forward", "camera_left"), so
rebinding a key in the Controls tab still works.

Recording only looks at the keys bound to movement actions in
``input.key_bindings`` (never other keys, so chat isn't recorded) and only while
Roblox is in front. Turning with the mouse can't be recorded: turn with , and .

Routes live in ``config/routes.json``: they are yours, aren't in the repo or the
release zip, and survive updates when you copy the config folder.

shortcut: playback uses the recorded timing as-is; movespeed changes during a run
(upgrades, Mechsquito toxin) make it land short or long. The agent checks it arrived.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

from ..core.config import AppConfig
from ..core.errors import AutomationCancelled
from ..core.paths import ROUTES_FILE
from ..core.timing import DEFAULT_CLOCK, CancelToken, Clock, interruptible_sleep
from .controller import InputController

# Actions a route may contain (subset of input.key_bindings).
ROUTE_ACTIONS = ("forward", "back", "left", "right", "jump", "camera_left", "camera_right", "zoom_in", "zoom_out")
RIGHT_MOUSE_VK = 0x02


@dataclass(frozen=True)
class Route:
    field: str
    events: tuple[tuple[float, str, bool], ...]    # (seconds after start, action, pressed?)
    recorded_at: str = ""
    mouse_turned: bool = False                     # right mouse was held while recording

    @property
    def duration_s(self) -> float:
        return self.events[-1][0] if self.events else 0.0


def load_routes(path: Path = ROUTES_FILE) -> dict[str, Route]:
    if not Path(path).exists():
        return {}
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return {f: Route(f, tuple((float(t), a, bool(d)) for t, a, d in r["events"]), r.get("recorded_at", ""),
                     bool(r.get("mouse_turned", False)))
            for f, r in raw.items()}


def save_route(route: Route, path: Path = ROUTES_FILE) -> None:
    routes = load_routes(path)
    routes[route.field] = route
    _write(routes, path)


def delete_route(field: str, path: Path = ROUTES_FILE) -> bool:
    routes = load_routes(path)
    if routes.pop(field, None) is None:
        return False
    _write(routes, path)
    return True


def _write(routes: dict[str, Route], path: Path) -> None:
    data = {f: {"events": [list(e) for e in r.events], "recorded_at": r.recorded_at,
                "mouse_turned": r.mouse_turned} for f, r in sorted(routes.items())}
    tmp = Path(path).with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    tmp.replace(path)                       # never leave a half-written routes file


def reset_character(ctl: InputController, cfg: AppConfig, focused: Callable[[], bool],
                    clock: Clock = DEFAULT_CLOCK) -> None:
    """Reset (Esc, R, Enter by default) and wait until the character has respawned at the hive."""
    from ..core.errors import WindowLostError
    for key in cfg.movement.reset_keys:
        if not focused():
            raise WindowLostError("Roblox is not the window in front")
        ctl.tap(key)
        interruptible_sleep(cfg.movement.reset_key_gap_s, token=ctl.token, clock=clock)
    interruptible_sleep(cfg.movement.respawn_wait_s, token=ctl.token, clock=clock)


def play_route(route: Route, ctl: InputController, cfg: AppConfig, focused: Callable[[], bool],
               clock: Clock = DEFAULT_CLOCK) -> None:
    """Reset to the hive, then walk the route. Releases every key however it ends."""
    bindings = cfg.input.key_bindings
    reset_character(ctl, cfg, focused, clock)
    ctl.play([(t, bindings[a], d) for t, a, d in route.events], focused)


def record_route(field: str, cfg: AppConfig, token: CancelToken, *, is_down: Callable[[int], bool],
                 focused: Callable[[], bool], vk_for: Callable[[str], int], poll_s: float = 0.01,
                 clock: Clock = DEFAULT_CLOCK) -> Route:
    """Record movement keys until ``token`` is stopped (stop key / Stop button) or record_max_s.

    The caller resets the character first. Keys are only recorded while Roblox is in front;
    keys still held at the end get a release, so playback never leaves one down.
    """
    bindings = cfg.input.key_bindings
    vks = {a: vk_for(bindings[a]) for a in ROUTE_ACTIONS if a in bindings}
    down: set[str] = set()
    events: list[tuple[float, str, bool]] = []
    mouse_turned = False
    start = clock.now()
    t = 0.0
    try:
        while t < cfg.movement.record_max_s:
            t = clock.now() - start
            if focused():
                mouse_turned = mouse_turned or is_down(RIGHT_MOUSE_VK)
                for action, vk in vks.items():
                    now_down = is_down(vk)
                    if now_down != (action in down):
                        events.append((round(t, 3), action, now_down))
                        (down.add if now_down else down.discard)(action)
            interruptible_sleep(poll_s, token=token, clock=clock)
    except AutomationCancelled:
        pass                                # the stop key / Stop button ends a recording normally
    end = round(clock.now() - start, 3)
    events += [(end, a, False) for a in sorted(down)]
    return Route(field, tuple(events), datetime.now().isoformat(timespec="seconds"), mouse_turned)
