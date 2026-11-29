"""Stage 6: mouse clicks and key presses, plus the emergency-stop key.

``SendInputBackend`` talks to Windows (SendInput, the same path a real mouse and
keyboard use); ``FakeInput`` records events for tests. ``InputController``
adds timing from ``InputConfig`` and remembers what is held down, so
``release_all()`` can let go of everything when the agent stops, even if the
stop lands between "down" and "up".

Create the backend in the thread that clicks: it makes that thread DPI aware,
so click coordinates are physical pixels, the same as the screenshots.
"""

from __future__ import annotations

import sys
import threading
from typing import Callable, Protocol

from ..core.config import InputConfig
from ..core.timing import DEFAULT_CLOCK, CancelToken, Clock, interruptible_sleep, jittered

# Virtual-key codes for the keys allowed as hotkeys (see HotkeysConfig).
HOTKEY_VK = {**{f"F{i}": 0x6F + i for i in range(1, 13)},
             "PAUSE": 0x13, "SCROLL_LOCK": 0x91, "INSERT": 0x2D, "HOME": 0x24, "END": 0x23}


class InputBackend(Protocol):
    def move(self, x: int, y: int) -> None: ...
    def button(self, down: bool) -> None: ...
    def key(self, name: str, down: bool) -> None: ...


class FakeInput:
    """Records ("move", x, y) / ("button", down) / ("key", name, down) for tests."""

    def __init__(self) -> None:
        self.events: list[tuple] = []

    def move(self, x: int, y: int) -> None:
        self.events.append(("move", x, y))

    def button(self, down: bool) -> None:
        self.events.append(("button", down))

    def key(self, name: str, down: bool) -> None:
        self.events.append(("key", name, down))


class SendInputBackend:
    """Windows only. Physical-pixel screen coordinates."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError("clicking needs Windows")
        import ctypes
        from ctypes import wintypes
        self._ct = ctypes
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        try:   # per-monitor DPI awareness for this thread: physical pixels, like mss
            self._user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
        except (AttributeError, OSError):
            pass

        ulong_ptr = ctypes.c_size_t

        class MOUSEINPUT(ctypes.Structure):
            _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                        ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ulong_ptr)]

        class KEYBDINPUT(ctypes.Structure):
            _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                        ("time", wintypes.DWORD), ("dwExtraInfo", ulong_ptr)]

        class HARDWAREINPUT(ctypes.Structure):
            _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]

        class _U(ctypes.Union):
            _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

        class INPUT(ctypes.Structure):
            _fields_ = [("type", wintypes.DWORD), ("u", _U)]

        self._INPUT, self._MOUSEINPUT, self._KEYBDINPUT, self._U = INPUT, MOUSEINPUT, KEYBDINPUT, _U
        self._user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
        self._user32.SendInput.restype = wintypes.UINT
        self._user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]

    def _send(self, inp) -> None:
        if self._user32.SendInput(1, self._ct.byref(inp), self._ct.sizeof(inp)) != 1:
            raise OSError(f"SendInput failed (error {self._ct.get_last_error()})")

    def _mouse(self, flags: int, dx: int = 0, dy: int = 0) -> None:
        self._send(self._INPUT(0, self._U(mi=self._MOUSEINPUT(dx, dy, 0, flags, 0, 0))))

    def move(self, x: int, y: int) -> None:
        if not self._user32.SetCursorPos(int(x), int(y)):
            raise OSError("SetCursorPos failed")
        # A real 1-pixel wiggle, so the game sees mouse movement and highlights the button.
        self._mouse(0x0001, 1, 0)
        self._mouse(0x0001, -1, 0)

    def button(self, down: bool) -> None:
        self._mouse(0x0002 if down else 0x0004)            # LEFTDOWN / LEFTUP

    def key(self, name: str, down: bool) -> None:
        vk = 0x20 if name == "space" else self._user32.VkKeyScanW(ord(name)) & 0xFF
        scan = self._user32.MapVirtualKeyW(vk, 0)
        flags = 0x0008 | (0 if down else 0x0002)           # SCANCODE (+ KEYUP)
        self._send(self._INPUT(1, self._U(ki=self._KEYBDINPUT(0, scan, flags, 0, 0))))


class InputController:
    def __init__(self, cfg: InputConfig, backend: InputBackend, token: CancelToken,
                 clock: Clock = DEFAULT_CLOCK):
        self.cfg, self.backend, self.token, self._clock = cfg, backend, token, clock
        self.held_keys: set[str] = set()
        self.mouse_down = False

    def _pause(self, ms: int) -> None:
        interruptible_sleep(jittered(ms / 1000.0, self.cfg.timing_jitter_ms), token=self.token, clock=self._clock)

    def click(self, x: int, y: int) -> None:
        self.token.check()
        self.backend.move(x, y)
        self._pause(self.cfg.mouse_move_duration_ms)
        self.backend.button(True)
        self.mouse_down = True
        try:
            self._pause(self.cfg.click_hold_ms)
        finally:                                            # a stop mid-click still releases the button
            self.backend.button(False)
            self.mouse_down = False

    def tap(self, key: str) -> None:
        self.token.check()
        self.backend.key(key, True)
        self.held_keys.add(key)
        try:
            self._pause(self.cfg.key_tap_ms)
        finally:
            self.backend.key(key, False)
            self.held_keys.discard(key)

    def release_all(self) -> None:
        """Let go of every key and the mouse button. Safe to call any time."""
        if self.mouse_down:
            self.backend.button(False)
            self.mouse_down = False
        for k in list(self.held_keys):
            self.backend.key(k, False)
            self.held_keys.discard(k)


def watch_stop_key(key: str, token: CancelToken, *, poll_s: float = 0.05,
                   is_down: Callable[[int], bool] | None = None, clock: Clock = DEFAULT_CLOCK) -> threading.Thread:
    """Stop ``token`` when ``key`` (e.g. "F10") is pressed anywhere. Ends when the token stops."""
    vk = HOTKEY_VK[key.upper()]
    if is_down is None:
        import ctypes
        get = ctypes.windll.user32.GetAsyncKeyState
        is_down = lambda code: bool(get(code) & 0x8000)  # noqa: E731

    def loop() -> None:
        # Plain clock.sleep, not interruptible_sleep: that one blocks while paused,
        # and the stop key must work during a pause too.
        while not token.stopped:
            if is_down(vk):
                token.stop(f"{key} pressed")
                return
            clock.sleep(poll_s)

    t = threading.Thread(target=loop, name="stop-key", daemon=True)
    t.start()
    return t
