"""Input-hook logic via the test seam; the real hooks are only installed/removed (no input generated)."""

import ctypes
import threading
import time

import pytest

from hotkey_agent.win32 import api
from hotkey_agent.win32.input_hooks import (
    InputHookThread,
    is_injected_keyboard,
    is_injected_mouse,
    is_real_keyboard_event,
    is_real_mouse_event,
)


def test_keyboard_flag_helpers():
    assert not is_injected_keyboard(0)
    assert is_injected_keyboard(0x10)
    assert is_injected_keyboard(0x02)
    assert is_injected_keyboard(0x12)
    assert not is_injected_keyboard(0x01 | 0x20 | 0x80)  # extended, alt-down, up: physical


def test_mouse_flag_helpers():
    assert not is_injected_mouse(0)
    assert is_injected_mouse(0x01)
    assert is_injected_mouse(0x02)
    assert not is_injected_mouse(0x04)


def test_event_classification():
    assert is_real_keyboard_event(api.WM_KEYDOWN, 0)
    assert is_real_keyboard_event(api.WM_SYSKEYDOWN, 0)
    assert not is_real_keyboard_event(api.WM_KEYUP, 0)
    assert not is_real_keyboard_event(api.WM_KEYDOWN, 0x10)
    for msg in (api.WM_MOUSEMOVE, api.WM_LBUTTONDOWN, api.WM_RBUTTONUP, api.WM_MOUSEWHEEL,
                api.WM_MOUSEHWHEEL, api.WM_XBUTTONDOWN):
        assert is_real_mouse_event(msg, 0)
        assert not is_real_mouse_event(msg, 0x01)
    assert not is_real_mouse_event(api.WM_KEYDOWN, 0)


def test_struct_layouts_match_sdk():
    assert ctypes.sizeof(api.KBDLLHOOKSTRUCT) == (24 if ctypes.sizeof(ctypes.c_void_p) == 8 else 20)
    assert ctypes.sizeof(api.MSLLHOOKSTRUCT) == (32 if ctypes.sizeof(ctypes.c_void_p) == 8 else 24)
    assert ctypes.sizeof(api.MSG) == (48 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28)
    assert ctypes.sizeof(api.WPARAM) == ctypes.sizeof(api.LPARAM) == ctypes.sizeof(ctypes.c_void_p)


class Recorder:
    def __init__(self):
        self.kinds: list[str] = []
        self.threads: list[str] = []
        self.event = threading.Event()

    def __call__(self, kind: str) -> None:
        self.kinds.append(kind)
        self.threads.append(threading.current_thread().name)
        self.event.set()


def test_throttle_at_most_once_per_window():
    rec = Recorder()
    h = InputHookThread(rec, throttle_s=0.15)
    assert h._handle_event("mouse", 1, 1, now=10.0)
    assert not h._handle_event("mouse", 2, 2, now=10.05)
    assert not h._handle_event("keyboard", 0, 0, now=10.149)
    assert h._handle_event("keyboard", 0, 0, now=10.16)
    assert rec.kinds == ["mouse", "keyboard"]


def test_ignore_point_and_keyboard():
    rec = Recorder()
    island = (100, 0, 300, 50)
    focused = {"value": True}

    def inside(x: int, y: int) -> bool:
        return island[0] <= x < island[2] and island[1] <= y < island[3]

    h = InputHookThread(rec, ignore_point=inside, ignore_keyboard=lambda: focused["value"], throttle_s=0.1)
    assert not h._handle_event("mouse", 150, 10, now=1.0)    # island button
    assert not h._handle_event("keyboard", 0, 0, now=1.01)   # island has focus
    assert h._handle_event("mouse", 500, 500, now=1.02)      # ignored events do not start the window
    focused["value"] = False
    assert h._handle_event("keyboard", 0, 0, now=1.2)
    assert rec.kinds == ["mouse", "keyboard"]


def test_ignore_callback_error_counts_as_real_input():
    rec = Recorder()

    def boom(x: int, y: int) -> bool:
        raise RuntimeError("x")

    h = InputHookThread(rec, ignore_point=boom)
    assert h._handle_event("mouse", 1, 1, now=5.0)
    assert rec.kinds == ["mouse"]


def test_callback_exception_is_contained():
    def bad(kind: str) -> None:
        raise RuntimeError("x")

    h = InputHookThread(bad)
    assert h._handle_event("keyboard", 0, 0, now=1.0)


def test_dispatcher_thread_consumes_fed_events():
    rec = Recorder()
    h = InputHookThread(rec, throttle_s=10.0)
    h._start_dispatcher()
    try:
        for i in range(50):
            h.feed_event("mouse", i, i)
        assert rec.event.wait(5)
        time.sleep(0.2)
        assert rec.kinds == ["mouse"]  # throttled to one call
        assert rec.threads == ["hk-input-dispatch"]
    finally:
        h.stop()
    assert h._dispatch_thread is None


def test_real_hooks_install_and_remove():
    """Installs WH_KEYBOARD_LL + WH_MOUSE_LL and removes them; generates no input."""
    rec = Recorder()
    h = InputHookThread(rec)
    if not h.start():
        pytest.skip("low-level hooks unavailable in this session")
    try:
        assert h.active
        assert h._kb_hook and h._ms_hook
        assert h.start()  # idempotent
    finally:
        h.stop()
    assert not h.active
    assert h._hook_thread is None
    # can be re-armed
    assert h.start()
    h.stop()
    assert not h.active
    h.stop()  # idempotent
