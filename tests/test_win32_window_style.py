"""Window style helpers on a hidden top-level window (WS_POPUP without WS_VISIBLE, never shown)."""

import ctypes
from ctypes import wintypes

import pytest

from hotkey_agent.win32 import api, window_style

WS_POPUP = 0x80000000

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.CreateWindowExW.restype = ctypes.c_void_p
_user32.CreateWindowExW.argtypes = (
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
)
_user32.DestroyWindow.restype = wintypes.BOOL
_user32.DestroyWindow.argtypes = (ctypes.c_void_p,)
_user32.IsWindowVisible.restype = wintypes.BOOL
_user32.IsWindowVisible.argtypes = (ctypes.c_void_p,)
_user32.GetDesktopWindow.restype = ctypes.c_void_p
_user32.GetDesktopWindow.argtypes = ()


@pytest.fixture
def hwnd():
    # predefined "STATIC" class: no class registration needed; no WS_VISIBLE -> never shown
    h = _user32.CreateWindowExW(0, "STATIC", "hk-test", WS_POPUP, 0, 0, 10, 10, None, None,
                                api.GetModuleHandleW(None), None)
    assert h, ctypes.get_last_error()
    yield int(h)
    assert not _user32.IsWindowVisible(h)
    _user32.DestroyWindow(h)


def test_reduce_motion_returns_bool():
    assert isinstance(window_style.reduce_motion_enabled(), bool)


def test_noactivate_on_off(hwnd):
    bits = api.WS_EX_NOACTIVATE | api.WS_EX_TOOLWINDOW
    assert window_style.set_noactivate(hwnd)
    assert window_style.get_ex_style(hwnd) & bits == bits
    assert window_style.set_noactivate(hwnd)  # idempotent
    assert window_style.set_noactivate(hwnd, on=False)
    assert window_style.get_ex_style(hwnd) & bits == 0


def test_click_through_adds_and_removes_layered_only_if_added(hwnd):
    assert window_style.get_ex_style(hwnd) & api.WS_EX_LAYERED == 0
    assert window_style.set_click_through(hwnd, True)
    style = window_style.get_ex_style(hwnd)
    assert style & api.WS_EX_TRANSPARENT and style & api.WS_EX_LAYERED
    assert window_style.set_click_through(hwnd, False)
    style = window_style.get_ex_style(hwnd)
    assert not style & api.WS_EX_TRANSPARENT and not style & api.WS_EX_LAYERED


def test_click_through_keeps_preexisting_layered(hwnd):
    assert window_style._set_ex_style(hwnd, window_style.get_ex_style(hwnd) | api.WS_EX_LAYERED)
    assert window_style.set_click_through(hwnd, True)
    assert window_style.set_click_through(hwnd, False)
    style = window_style.get_ex_style(hwnd)
    assert style & api.WS_EX_LAYERED and not style & api.WS_EX_TRANSPARENT


def test_topmost(hwnd):
    ok = window_style.set_topmost(hwnd)
    is_topmost = bool(window_style.get_ex_style(hwnd) & api.WS_EX_TOPMOST)
    assert ok == is_topmost  # the return value reports the real outcome
    if not ok:
        # Windows refuses z-order "bring to top" when this process lacks SetForegroundWindow permission
        # (someone else got input recently); that is an environment condition, not a bug.
        pytest.skip("no foreground permission in this session; topmost was refused by Windows")


def test_own_process_window(hwnd):
    assert window_style.is_own_process_window(hwnd)
    assert not window_style.is_own_process_window(int(_user32.GetDesktopWindow()))
    assert not window_style.is_own_process_window(0)


def test_invalid_handles_are_rejected():
    assert window_style.set_noactivate(0) is False
    assert window_style.set_click_through(0, True) is False
    assert window_style.set_topmost(0) is False
    assert window_style.force_foreground(0) is False
