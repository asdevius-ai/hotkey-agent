"""Window style helpers (pure ctypes, take a raw HWND, e.g. ``int(widget.winId())``).

Call these from the thread that owns the window (the Qt GUI thread). None of them shows a window.
"""

from __future__ import annotations

import ctypes
import logging
import threading

from hotkey_agent.win32 import api

log = logging.getLogger(__name__)

_FRAME_FLAGS = (api.SWP_NOMOVE | api.SWP_NOSIZE | api.SWP_NOZORDER | api.SWP_FRAMECHANGED
                | api.SWP_NOACTIVATE)

# windows that got WS_EX_LAYERED from set_click_through (not from Qt itself)
_layered_by_us: set[int] = set()
_layered_lock = threading.Lock()


def get_ex_style(hwnd: int) -> int:
    return int(api.GetWindowLongPtrW(hwnd, api.GWL_EXSTYLE))


def _set_ex_style(hwnd: int, value: int) -> bool:
    ctypes.set_last_error(0)
    prev = api.SetWindowLongPtrW(hwnd, api.GWL_EXSTYLE, value)
    if prev == 0 and api.last_error() != 0:
        log.warning("window_style: SetWindowLongPtrW failed (%d)", api.last_error())
        return False
    # style bits are cached: SWP_FRAMECHANGED makes the change take effect
    return bool(api.SetWindowPos(hwnd, None, 0, 0, 0, 0, _FRAME_FLAGS))


def _update_ex_style(hwnd: int, bits: int, on: bool) -> bool:
    if not hwnd or not api.IsWindow(hwnd):
        return False
    cur = get_ex_style(hwnd)
    new = (cur | bits) if on else (cur & ~bits)
    if new == cur:
        return True
    return _set_ex_style(hwnd, new)


def set_noactivate(hwnd: int, on: bool = True) -> bool:
    """WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW: clicks do not steal focus, no taskbar / Alt+Tab entry."""
    return _update_ex_style(hwnd, api.WS_EX_NOACTIVATE | api.WS_EX_TOOLWINDOW, on)


def set_click_through(hwnd: int, on: bool) -> bool:
    """WS_EX_TRANSPARENT | WS_EX_LAYERED: mouse input passes through the window.

    Adding WS_EX_LAYERED to a window hides it until SetLayeredWindowAttributes / UpdateLayeredWindow is
    called, so when WE add it we also set full opacity. Turning click-through off removes
    WS_EX_LAYERED only if we added it (Qt translucent windows are layered on their own).
    """
    if not hwnd or not api.IsWindow(hwnd):
        return False
    cur = get_ex_style(hwnd)
    key = int(hwnd)
    if on:
        new = cur | api.WS_EX_TRANSPARENT | api.WS_EX_LAYERED
        added_layered = not cur & api.WS_EX_LAYERED
        if new != cur and not _set_ex_style(hwnd, new):
            return False
        if added_layered:
            with _layered_lock:
                _layered_by_us.add(key)
            if not api.SetLayeredWindowAttributes(hwnd, 0, 255, api.LWA_ALPHA):
                log.warning("window_style: SetLayeredWindowAttributes failed (%d)", api.last_error())
        return True
    bits = api.WS_EX_TRANSPARENT
    with _layered_lock:
        if key in _layered_by_us:
            _layered_by_us.discard(key)
            bits |= api.WS_EX_LAYERED
    new = cur & ~bits
    return True if new == cur else _set_ex_style(hwnd, new)


def set_topmost(hwnd: int) -> bool:
    """Place the window in the topmost band without activating, moving or resizing it.

    Per the SetWindowPos docs the owning process needs SetForegroundWindow permission to bring a window
    to the top; without it Windows may succeed silently but leave the window non-topmost. Call it when
    we have that right (right after WM_HOTKEY / while showing our window) or create the window topmost
    (Qt.WindowStaysOnTopHint). Returns True only if WS_EX_TOPMOST is set afterwards.
    """
    if not hwnd or not api.IsWindow(hwnd):
        return False
    ok = api.SetWindowPos(hwnd, api.HWND_TOPMOST, 0, 0, 0, 0,
                          api.SWP_NOMOVE | api.SWP_NOSIZE | api.SWP_NOACTIVATE)
    return bool(ok) and bool(get_ex_style(hwnd) & api.WS_EX_TOPMOST)


def reduce_motion_enabled() -> bool:
    """True when Windows "Show animations in Windows" is off (SPI_GETCLIENTAREAANIMATION == FALSE)."""
    value = api.BOOL(1)
    if not api.SystemParametersInfoW(api.SPI_GETCLIENTAREAANIMATION, 0, ctypes.byref(value), 0):
        return False
    return not value.value


def window_process_id(hwnd: int) -> int:
    if not hwnd:
        return 0
    pid = api.DWORD(0)
    if not api.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)):
        return 0
    return int(pid.value)


def is_own_process_window(hwnd: int) -> bool:
    pid = window_process_id(hwnd)
    return pid != 0 and pid == api.GetCurrentProcessId()


def force_foreground(hwnd: int) -> bool:
    """Bring our window to the foreground with keyboard focus (e.g. the input box after a hotkey).

    Uses only documented means: after WM_HOTKEY our process "received the last input event", so a plain
    SetForegroundWindow normally succeeds. Otherwise the calling thread temporarily attaches its input
    queue to the foreground window's thread (AttachThreadInput), which shares the activation state, then
    BringWindowToTop / SetForegroundWindow / SetFocus, and detaches again. Never synthesizes keystrokes
    (no Alt-press trick). Call it from the thread that owns ``hwnd``. Returns True if ``hwnd`` is now the
    foreground window.
    """
    if not hwnd or not api.IsWindow(hwnd):
        return False
    hwnd = int(hwnd)
    if int(api.GetForegroundWindow() or 0) == hwnd:
        return True
    if api.IsIconic(hwnd):
        api.ShowWindow(hwnd, api.SW_RESTORE)
    # if the window belongs to another process, pass our foreground right to exactly that process
    # (never ASFW_ANY: that would let every process steal focus until the next user input)
    pid = window_process_id(hwnd)
    if pid and pid != api.GetCurrentProcessId():
        api.AllowSetForegroundWindow(pid)
    if api.SetForegroundWindow(hwnd) and int(api.GetForegroundWindow() or 0) == hwnd:
        return True

    fg = int(api.GetForegroundWindow() or 0)
    cur_tid = api.GetCurrentThreadId()
    fg_tid = api.GetWindowThreadProcessId(fg, None) if fg else 0
    attached = False
    if fg_tid and fg_tid != cur_tid:
        attached = bool(api.AttachThreadInput(cur_tid, fg_tid, True))
    try:
        api.BringWindowToTop(hwnd)
        api.SetForegroundWindow(hwnd)
        api.SetActiveWindow(hwnd)
        api.SetFocus(hwnd)
    finally:
        if attached:
            api.AttachThreadInput(cur_tid, fg_tid, False)
    ok = int(api.GetForegroundWindow() or 0) == hwnd
    if not ok:
        log.info("window_style: could not bring the window to the foreground")
    return ok
