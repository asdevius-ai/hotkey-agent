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


def test_first_event_after_silence_is_reported_quickly_repeats_are_throttled():
    rec = Recorder()
    h = InputHookThread(rec, throttle_s=0.15, first_throttle_s=0.05)
    assert h._handle_event("mouse", 1, 1, now=10.0)
    assert not h._handle_event("mouse", 1, 1, now=10.02)       # part of the same stream
    # a new click 60 ms after the last report, after 120 ms of silence: reported at once (not 150 ms)
    assert h._handle_event("mouse", 1, 1, now=10.14)
    rec.kinds.clear()
    # a continuous stream (an event every 10 ms) is still reported at most once per 150 ms
    emitted = [h._handle_event("mouse", 0, 0, now=20.0 + i * 0.01) for i in range(50)]
    assert sum(emitted) == 4 and emitted[0]
    # never more often than first_throttle_s, even for "first" events
    h2 = InputHookThread(rec, throttle_s=0.15, first_throttle_s=0.05)
    assert h2._handle_event("keyboard", 0, 0, now=1.0)
    h2._last_event = 0.0                                        # pretend the stream went silent
    assert not h2._handle_event("keyboard", 0, 0, now=1.04)


class FakeLastInput:
    def __init__(self) -> None:
        self.tick = 1000

    def __call__(self) -> int:
        return self.tick


def test_watchdog_detects_hooks_that_stopped_seeing_input():
    li = FakeLastInput()
    h = InputHookThread(Recorder(), last_input=li)
    h._wd_period_s = 20.0
    h._wd_reset(0.0, 0, li())
    assert h._health_check(1.0, 0, li()) is None                # no input at all: nothing to judge
    li.tick += 50
    assert h._health_check(2.0, 7, li()) is None                # input, and the hooks saw it
    li.tick += 50
    assert h._health_check(3.0, 7, li()) is None                # one unseen input: may be a race
    li.tick += 50
    assert h._health_check(4.0, 8, li()) is None                # the hook was just late: reset
    for t in (5.0, 6.0):
        li.tick += 50
        reason = h._health_check(t, 8, li())
    assert reason == "stale"                                    # twice in a row: the hooks are gone
    h._wd_reset(6.0, 8, li())
    li.tick += 50
    h._health_check(7.0, 8, li())
    li.tick += 50
    assert h._health_check(8.0, 8, li()) is None                # stale again, but rate-limited (5 s)
    li.tick += 50
    assert h._health_check(11.0, 8, li()) == "stale"


def test_watchdog_periodic_rearm_and_unknown_last_input():
    h = InputHookThread(Recorder(), last_input=lambda: None)
    h._wd_period_s = 20.0
    h._wd_reset(100.0, 0, None)
    assert h._health_check(110.0, 0, None) is None
    assert h._health_check(119.9, 0, None) is None
    assert h._health_check(120.0, 0, None) == "periodic"


def test_watchdog_thread_rearms_and_stops_with_the_hooks(monkeypatch):
    from hotkey_agent.win32 import input_hooks

    monkeypatch.setattr(input_hooks, "MIN_STALE_REARM_S", 0.0)
    li = FakeLastInput()

    def moving() -> int:
        li.tick += 10              # new input on every check, never seen by the (fake) hooks
        return li.tick

    h = InputHookThread(Recorder(), last_input=moving)
    calls: list[float] = []
    monkeypatch.setattr(h, "rearm", lambda: calls.append(time.monotonic()) or True)
    h.start_watchdog(period_s=60.0, check_s=0.02)
    try:
        assert _wait(lambda: len(calls) >= 2, 3.0)            # stale -> re-armed, again and again
        h.start_watchdog()                                      # idempotent
    finally:
        h.stop()
    assert h._wd_thread is None
    n = len(calls)
    time.sleep(0.1)
    assert len(calls) == n                                      # stopped together with the hooks

    h2 = InputHookThread(Recorder(), last_input=lambda: 5)
    calls2: list[float] = []
    monkeypatch.setattr(h2, "rearm", lambda: calls2.append(1) or True)
    h2.start_watchdog(period_s=0.1, check_s=0.02)              # periodic re-arm
    try:
        assert _wait(lambda: len(calls2) >= 2, 3.0)
    finally:
        h2.stop()


def _wait(pred, timeout: float) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


def test_real_hooks_rearm_in_place():
    """Re-arms real hooks on the hook thread (new handles, same thread); generates no input."""
    h = InputHookThread(Recorder())
    if not h.start():
        pytest.skip("low-level hooks unavailable in this session")
    try:
        thread, kb, ms = h._hook_thread, h._kb_hook, h._ms_hook
        assert h.rearm()
        assert _wait(lambda: h.rearms == 1, 5.0)
        assert h.active and h._hook_thread is thread
        assert (h._kb_hook, h._ms_hook) != (kb, ms)
    finally:
        h.stop()
    assert not h.active
    # with the hook thread gone, rearm() restarts everything
    assert h.rearm()
    assert h.active
    h.stop()
