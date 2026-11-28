"""Stage 6: input controller (fake backend only: no test ever sends real input),
stop key, and where clicks land on real screenshots."""

from pathlib import Path

import numpy as np
import pytest

from rbc_agent.core.config import InputConfig, OcrConfig
from rbc_agent.core.errors import AutomationCancelled
from rbc_agent.core.timing import CancelToken, FakeClock
from rbc_agent.input.controller import FakeInput, InputController, watch_stop_key
from rbc_agent.perception.screen_reader import ScreenReader, find_anchor, load_layout

PIL = pytest.importorskip("PIL.Image")
CFG = InputConfig(timing_jitter_ms=0)


def test_click_order_and_tap():
    fake, token = FakeInput(), CancelToken()
    ctl = InputController(CFG, fake, token, FakeClock())
    ctl.click(10, 20)
    ctl.tap("2")
    assert fake.events == [("move", 10, 20), ("button", True), ("button", False), ("key", "2", True), ("key", "2", False)]
    assert not ctl.mouse_down and not ctl.held_keys


def test_stop_in_the_middle_of_a_click_still_releases_the_button():
    token = CancelToken()

    class StopOnDown(FakeInput):
        def button(self, down):
            super().button(down)
            if down:
                token.stop("F10 pressed")
    fake = StopOnDown()
    ctl = InputController(CFG, fake, token, FakeClock())
    with pytest.raises(AutomationCancelled):
        ctl.click(5, 5)
    assert fake.events[-1] == ("button", False) and not ctl.mouse_down
    with pytest.raises(AutomationCancelled):          # stopped: nothing more is sent
        ctl.tap("1")
    assert fake.events[-1] == ("button", False)


def test_release_all_lets_go_of_everything():
    fake = FakeInput()
    ctl = InputController(CFG, fake, CancelToken(), FakeClock())
    ctl.mouse_down, ctl.held_keys = True, {"w", "a"}
    ctl.release_all()
    assert ("button", False) in fake.events and {e[1] for e in fake.events if e[0] == "key"} == {"w", "a"}
    assert not ctl.mouse_down and not ctl.held_keys


def test_stop_key_stops_the_token_even_while_paused():
    token, presses = CancelToken(), iter([False, False, True])
    token.pause()
    t = watch_stop_key("f10", token, is_down=lambda vk: vk == 0x79 and next(presses), clock=FakeClock())
    t.join(timeout=2)
    assert token.stopped and "f10" in token.stop_reason


# ------------------------------------------------------------------ click points on real screenshots
LAYOUT = load_layout()
READER = ScreenReader(None, OcrConfig(), LAYOUT)


def _panel_green(px) -> bool:
    return all(abs(int(v) - c) <= 10 for v, c in zip(px, (45, 103, 56)))   # lock icon (63,114,72) is close


CHECKS = {   # point -> what the pixel under it must look like
    ("quest_choice", "card"): lambda p: p[1] > 170 and p[0] < 160,          # light green card
    ("bee_pick", "row"): lambda p: p[2] > 200,                              # purple / cyan bee row
    ("upgrade_shop", "row"): lambda p: max(p) > 140,                        # orange / white / grey row
    ("upgrade_shop", "lock"): lambda p: abs(int(p[1]) - 121) < 15,           # grey-green lock icon
    ("upgrade_shop", "start_round"): lambda p: (p[1] > 100 and not _panel_green(p)) or max(p) < 50,  # or its label
}


@pytest.mark.parametrize("size", [None, (1280, 720)])
@pytest.mark.parametrize("name,kind,points", [
    ("quest_choice", "quest_choice", [("card", 0), ("card", 1), ("reroll", 0)]),
    ("bee_pick", "bee_pick", [("row", 0), ("row", 1), ("row", 2), ("reroll", 0)]),
    ("upgrade_shop", "upgrade_shop", [("row", 0), ("row", 1), ("row", 2), ("lock", 0), ("lock", 2),
                                      ("start_round", 0), ("reroll", 0)]),
])
def test_click_points_land_on_buttons(name, kind, points, size):
    im = PIL.open(Path(__file__).parent / "fixtures" / "screens" / f"{name}.png").convert("RGB")
    if size:
        im = im.resize(size, PIL.LANCZOS)
    rgb = np.asarray(im)
    d = LAYOUT["dialog"]
    anchor = find_anchor(rgb[..., ::-1].copy(), d["search"], d["aspect"], OcrConfig())
    for pname, i in points:
        x, y = READER.click_point(kind, pname, anchor, i)
        px = rgb[y, x]
        assert not _panel_green(px), f"{pname}{i} at {x},{y} hits the empty panel {tuple(px)}"
        check = CHECKS.get((kind, pname))
        assert check is None or check(px), f"{pname}{i} at {x},{y} is {tuple(px)}"
