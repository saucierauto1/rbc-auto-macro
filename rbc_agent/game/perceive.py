"""One screen read: grab the Roblox client area, OCR the RBC panels, parse the text.

The single place that chains capture -> ScreenReader -> parse_screen. Used by
the Read screen and Watch buttons, and by the Stage 5 state machine.

Create a ``Perceiver`` in the thread that uses it and close it there (use it as
a ``with`` block): the screen-capture handles belong to that thread.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from ..core.config import AppConfig
from ..core.errors import WindowLostError
from ..perception.capture import ScreenCapture
from ..perception.ocr import Tesseract
from ..perception.screen_reader import RawScreen, Reader, ScreenReader
from .hive import BeeInfo, load_catalog
from .rules import RBCRules
from .screens import ScreenState, parse_screen


@dataclass(frozen=True)
class Reading:
    state: ScreenState        # what the text means
    raw: RawScreen            # the text and where each piece was read (for debug pictures)
    image: np.ndarray         # the client-area frame it came from (BGR)


class Perceiver:
    def __init__(self, cfg: AppConfig, rules: RBCRules, catalog: dict[str, BeeInfo] | None = None, *,
                 capture: ScreenCapture | None = None, ocr: Reader | None = None):
        self.rules = rules
        self.catalog = catalog if catalog is not None else load_catalog()
        # OCR first: if Tesseract is missing this raises before any screen handle exists.
        self.reader = ScreenReader(ocr or Tesseract(cfg.ocr), cfg.ocr)
        self.capture = capture if capture is not None else ScreenCapture(cfg)
        self.last: Reading | None = None

    def read(self) -> Reading:
        """Read the screen once. Raises WindowLostError if Roblox isn't found or is minimised."""
        image = self.capture.grab_client(fresh=True).image
        raw = self.reader.read(image)
        self.last = Reading(parse_screen(raw.kind, raw.texts, raw.shop_rows, self.rules, self.catalog), raw, image)
        return self.last

    def read_state(self) -> ScreenState:
        """For loops: no Roblox window counts as an unknown screen instead of an error."""
        try:
            return self.read().state
        except WindowLostError:
            return ScreenState("unknown")

    def game_focused(self) -> bool:
        """Fresh check (not cached) that Roblox is the window in front."""
        try:
            return self.capture.locate(force=True).focused
        except WindowLostError:
            return False

    def click_target(self, kind: str, name: str, index: int = 0) -> tuple[tuple[int, int] | None, str]:
        """Screen pixels to click on the ``kind`` dialog, or (None, why not).

        Only from the last read, only if it showed that dialog, and only while the game window
        is in front with the same size as in that read (so the point can't land elsewhere).
        """
        r = self.last
        if r is None or r.raw.kind != kind or r.raw.anchor is None:
            return None, f"last read was not the {kind.replace('_', ' ')} screen"
        local = self.reader.click_point(kind, name, r.raw.anchor, index)
        if local is None:
            return None, f"no click point '{name}' for {kind}"
        try:
            win = self.capture.locate(force=True)
        except WindowLostError as exc:
            return None, str(exc)
        c = win.client
        if not win.focused:
            return None, "Roblox is not the window in front"
        if (c.height, c.width) != r.image.shape[:2]:
            return None, "the game window changed size since the last read"
        if not (0 <= local[0] < c.width and 0 <= local[1] < c.height):
            return None, "click point is outside the game window"
        return (c.left + local[0], c.top + local[1]), ""

    def click_points(self, r: Reading) -> list[tuple[int, int]]:
        """Every place the bot could click on this reading's dialog, in frame pixels (for pictures)."""
        if r.raw.anchor is None:
            return []
        st = r.state
        counts = {"card": len(st.quests), "row": max(len(st.bees), len(st.shop)), "lock": len(st.shop)}
        names = self.reader.layout["dialog"]["clicks"].get(r.raw.kind, {})
        out = []
        for name in names:
            if name.startswith("_") or "pitch" in name:
                continue
            for i in range(counts.get(name, 1)):
                p = self.reader.click_point(r.raw.kind, name, r.raw.anchor, i)
                if p is not None:
                    out.append(p)
        return out

    def close(self) -> None:
        self.capture.close()

    def __enter__(self) -> "Perceiver":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
