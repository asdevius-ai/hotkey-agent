"""Manual desktop check (``uv run pytest -m desktop tests/desktop/test_input_hooks_desktop.py``).

Injects a 1-px relative mouse move and back via SendInput and checks that the low-level hook sees it
as INJECTED (so it never counts as real user input). Do not touch the mouse/keyboard while it runs.
"""

import ctypes
import time
from ctypes import wintypes

import pytest

from hotkey_agent.win32.input_hooks import InputHookThread

pytestmark = pytest.mark.desktop

INPUT_MOUSE = 0
MOUSEEVENTF_MOVE = 0x0001


class MOUSEINPUT(ctypes.Structure):
    _fields_ = (("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t))


class KEYBDINPUT(ctypes.Structure):
    _fields_ = (("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t))


class _U(ctypes.Union):
    _fields_ = (("mi", MOUSEINPUT), ("ki", KEYBDINPUT))


class INPUT(ctypes.Structure):
    _fields_ = (("type", wintypes.DWORD), ("u", _U))


def _move(dx: int, dy: int) -> None:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
    user32.SendInput.restype = wintypes.UINT
    inp = INPUT(type=INPUT_MOUSE)
    inp.u.mi = MOUSEINPUT(dx, dy, 0, MOUSEEVENTF_MOVE, 0, 0)
    assert user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT)) == 1, ctypes.get_last_error()


def test_sendinput_mouse_move_is_classified_as_injected():
    real: list[str] = []
    h = InputHookThread(real.append, throttle_s=0.0)
    assert h.start()
    try:
        time.sleep(0.2)
        before = h.injected_seen
        _move(1, 0)
        _move(-1, 0)
        deadline = time.monotonic() + 2.0
        while h.injected_seen < before + 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert h.injected_seen >= before + 2
        time.sleep(0.2)
        assert real == []  # nobody touched the real mouse/keyboard during the test
    finally:
        h.stop()
