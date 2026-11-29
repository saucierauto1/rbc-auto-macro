"""Stage 7: recording, saving and playing back routes (fake keyboard and clock only)."""

import pytest

from rbc_agent.core.config import parse_config
from rbc_agent.core.errors import WindowLostError
from rbc_agent.core.timing import CancelToken, FakeClock
from rbc_agent.input.controller import FakeInput, InputController
from rbc_agent.input.routes import (RIGHT_MOUSE_VK, Route, delete_route, load_routes, play_route,
                                    record_route, save_route)

CFG = parse_config({"input": {"timing_jitter_ms": 0}, "movement": {"respawn_wait_s": 5}})
VK = {"w": 87, "a": 65, "s": 83, "d": 68, "space": 32, ",": 188, ".": 190, "i": 73, "o": 79}


def test_save_load_delete(tmp_path):
    f = tmp_path / "routes.json"
    assert load_routes(f) == {}
    r = Route("Rose Field", ((0.0, "forward", True), (2.5, "forward", False)), "2026-11-29T10:00:00")
    save_route(r, f)
    save_route(Route("Pine Tree Forest", ((0.0, "left", True), (1.0, "left", False))), f)
    assert load_routes(f)["Rose Field"] == r and load_routes(f)["Rose Field"].duration_s == 2.5
    assert delete_route("Rose Field", f) and not delete_route("Rose Field", f)
    assert list(load_routes(f)) == ["Pine Tree Forest"]


def test_record_only_bound_keys_only_in_focus():
    clock, token = FakeClock(), CancelToken()

    def is_down(vk):
        t = clock.now()
        if t > 3.0:
            token.stop("F10 pressed")
        return {87: 0.1 <= t < 2.0,              # w held 0.1 .. 2.0
                65: 0.5 <= t < 0.8,              # a tapped
                0x4B: 0 <= t < 3,                # k (not a movement key): ignored
                RIGHT_MOUSE_VK: 1.0 <= t < 1.1}.get(vk, False)

    def focused():
        return not 2.4 <= clock.now() < 2.6     # unfocused window: nothing recorded there
    r = record_route("Rose Field", CFG, token, is_down=is_down, focused=focused, vk_for=VK.get,
                     poll_s=0.05, clock=clock)
    acts = [(a, d) for _, a, d in r.events]
    assert acts == [("forward", True), ("left", True), ("left", False), ("forward", False)]
    assert 0.1 <= r.events[0][0] <= 0.15 and 1.95 <= r.events[-1][0] <= 2.05
    assert r.mouse_turned and r.field == "Rose Field"


def test_record_releases_keys_still_held_at_the_end():
    clock, token = FakeClock(), CancelToken()

    def is_down(vk):
        if clock.now() > 1.0:
            token.stop("stop")
        return vk == 68
    r = record_route("X", CFG, token, is_down=is_down, focused=lambda: True, vk_for=VK.get, poll_s=0.1, clock=clock)
    assert r.events[0][1:] == ("right", True) and r.events[-1][1:] == ("right", False)


def test_play_resets_then_walks_on_time():
    clock, fake = FakeClock(), FakeInput()
    ctl = InputController(CFG.input, fake, CancelToken(), clock)
    route = Route("Rose Field", ((0.0, "forward", True), (1.5, "left", True), (2.0, "left", False),
                                 (3.0, "forward", False)))
    times = []
    orig = fake.key
    fake.key = lambda n, d: (times.append((round(clock.now(), 2), n, d)), orig(n, d))
    play_route(route, ctl, CFG, lambda: True, clock)
    keys = [(n, d) for _, n, d in times]
    assert keys[:6] == [("esc", True), ("esc", False), ("r", True), ("r", False), ("enter", True), ("enter", False)]
    walk = [x for x in times if x[1] in ("w", "a")]
    start = walk[0][0]
    assert [(round(t - start, 2), n, d) for t, n, d in walk] == [
        (0.0, "w", True), (1.5, "a", True), (2.0, "a", False), (3.0, "w", False)]
    assert walk[0][0] - times[5][0] >= 5.0      # waited for the respawn
    assert not ctl.held_keys


def test_focus_lost_mid_route_releases_and_stops():
    clock, fake = FakeClock(), FakeInput()
    ctl = InputController(CFG.input, fake, CancelToken(), clock)
    route = Route("R", ((0.0, "forward", True), (5.0, "left", True), (6.0, "left", False), (8.0, "forward", False)))
    start = []

    def focused():
        start.append(clock.now())
        return clock.now() - start[0] < 9.0     # in front for the reset, lost while walking
    with pytest.raises(WindowLostError):
        play_route(route, ctl, CFG, focused, clock)
    assert ("key", "w", False) in fake.events and not ctl.held_keys
    assert ("key", "a", True) not in fake.events
