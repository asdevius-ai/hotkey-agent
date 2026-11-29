"""Shared ctypes declarations for the win32 package.

Every function used by ``hotkeys``, ``input_hooks``, ``monitors`` and ``window_style`` is declared here
with explicit ``argtypes``/``restype``. The DLLs are private ``WinDLL(..., use_last_error=True)``
instances, so these prototypes never clash with bindings made elsewhere (``actions.py`` and
``context.py`` keep their own). Read errors with ``ctypes.get_last_error()``.

Constants and struct layouts were checked against the Windows SDK 10.0.26100 headers
(``WinUser.h``, ``winerror.h``, ``ShellScalingApi.h``).

Pointer-sized types (64-bit safe): WPARAM = ``c_size_t``, LPARAM / LRESULT / LONG_PTR = ``c_ssize_t``,
handles (HWND, HHOOK, HMONITOR, HINSTANCE, HDC) = ``c_void_p`` (returned as ``int`` or ``None``).
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

# --- pointer-sized scalar types ---------------------------------------------------------------------
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
LRESULT = ctypes.c_ssize_t
LONG_PTR = ctypes.c_ssize_t
ULONG_PTR = ctypes.c_size_t
HRESULT = ctypes.c_long

HANDLE = ctypes.c_void_p
HWND = ctypes.c_void_p
HHOOK = ctypes.c_void_p
HMONITOR = ctypes.c_void_p
HINSTANCE = ctypes.c_void_p
HDC = ctypes.c_void_p

BOOL = wintypes.BOOL
DWORD = wintypes.DWORD
UINT = wintypes.UINT

# --- constants (WinUser.h / winerror.h / ShellScalingApi.h) ----------------------------------------
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

WM_NULL = 0x0000
WM_QUIT = 0x0012
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MBUTTONDOWN = 0x0207
WM_MBUTTONUP = 0x0208
WM_MOUSEWHEEL = 0x020A
WM_XBUTTONDOWN = 0x020B
WM_XBUTTONUP = 0x020C
WM_MOUSEHWHEEL = 0x020E
WM_HOTKEY = 0x0312
WM_USER = 0x0400
WM_APP = 0x8000

PM_NOREMOVE = 0x0000

WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
HC_ACTION = 0

LLKHF_EXTENDED = 0x01
LLKHF_LOWER_IL_INJECTED = 0x02
LLKHF_INJECTED = 0x10
LLKHF_ALTDOWN = 0x20
LLKHF_UP = 0x80
LLMHF_INJECTED = 0x01
LLMHF_LOWER_IL_INJECTED = 0x02

MONITOR_DEFAULTTONULL = 0
MONITOR_DEFAULTTOPRIMARY = 1
MONITOR_DEFAULTTONEAREST = 2
MONITORINFOF_PRIMARY = 0x1
MDT_EFFECTIVE_DPI = 0
USER_DEFAULT_SCREEN_DPI = 96

GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000
LWA_ALPHA = 0x00000002

SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040
HWND_TOPMOST = -1
HWND_MESSAGE = -3

SW_RESTORE = 9
SPI_GETCLIENTAREAANIMATION = 0x1042
ASFW_ANY = 0xFFFFFFFF  # (DWORD)-1

ERROR_HOTKEY_ALREADY_REGISTERED = 1409
ERROR_HOTKEY_NOT_REGISTERED = 1419
ERROR_INVALID_THREAD_ID = 1444


# --- structures ---------------------------------------------------------------------------------------
class POINT(ctypes.Structure):
    _fields_ = (("x", wintypes.LONG), ("y", wintypes.LONG))


class RECT(ctypes.Structure):
    _fields_ = (("left", wintypes.LONG), ("top", wintypes.LONG),
                ("right", wintypes.LONG), ("bottom", wintypes.LONG))

    def as_tuple(self) -> tuple[int, int, int, int]:
        return (self.left, self.top, self.right, self.bottom)


class MSG(ctypes.Structure):
    _fields_ = (("hwnd", HWND), ("message", UINT), ("wParam", WPARAM), ("lParam", LPARAM),
                ("time", DWORD), ("pt", POINT))  # lPrivate exists only under _MAC


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = (("vkCode", DWORD), ("scanCode", DWORD), ("flags", DWORD), ("time", DWORD),
                ("dwExtraInfo", ULONG_PTR))


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = (("pt", POINT), ("mouseData", DWORD), ("flags", DWORD), ("time", DWORD),
                ("dwExtraInfo", ULONG_PTR))


class MONITORINFO(ctypes.Structure):
    _fields_ = (("cbSize", DWORD), ("rcMonitor", RECT), ("rcWork", RECT), ("dwFlags", DWORD))


# LRESULT CALLBACK HookProc(int nCode, WPARAM wParam, LPARAM lParam)
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, WPARAM, LPARAM)
# BOOL CALLBACK MonitorEnumProc(HMONITOR, HDC, LPRECT, LPARAM)
MONITORENUMPROC = ctypes.WINFUNCTYPE(BOOL, HMONITOR, HDC, ctypes.POINTER(RECT), LPARAM)


def _sig(fn, restype, *argtypes):  # noqa: ANN001, ANN202
    fn.restype = restype
    fn.argtypes = argtypes
    return fn


IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    # hotkeys / message loops
    RegisterHotKey = _sig(user32.RegisterHotKey, BOOL, HWND, ctypes.c_int, UINT, UINT)
    UnregisterHotKey = _sig(user32.UnregisterHotKey, BOOL, HWND, ctypes.c_int)
    GetMessageW = _sig(user32.GetMessageW, BOOL, ctypes.POINTER(MSG), HWND, UINT, UINT)
    PeekMessageW = _sig(user32.PeekMessageW, BOOL, ctypes.POINTER(MSG), HWND, UINT, UINT, UINT)
    PostThreadMessageW = _sig(user32.PostThreadMessageW, BOOL, DWORD, UINT, WPARAM, LPARAM)
    PostQuitMessage = _sig(user32.PostQuitMessage, None, ctypes.c_int)

    # low-level hooks
    SetWindowsHookExW = _sig(user32.SetWindowsHookExW, HHOOK, ctypes.c_int, HOOKPROC, HINSTANCE, DWORD)
    UnhookWindowsHookEx = _sig(user32.UnhookWindowsHookEx, BOOL, HHOOK)
    CallNextHookEx = _sig(user32.CallNextHookEx, LRESULT, HHOOK, ctypes.c_int, WPARAM, LPARAM)

    # monitors
    GetForegroundWindow = _sig(user32.GetForegroundWindow, HWND)
    MonitorFromWindow = _sig(user32.MonitorFromWindow, HMONITOR, HWND, DWORD)
    MonitorFromPoint = _sig(user32.MonitorFromPoint, HMONITOR, POINT, DWORD)
    GetMonitorInfoW = _sig(user32.GetMonitorInfoW, BOOL, HMONITOR, ctypes.POINTER(MONITORINFO))
    EnumDisplayMonitors = _sig(user32.EnumDisplayMonitors, BOOL, HDC, ctypes.POINTER(RECT),
                               MONITORENUMPROC, LPARAM)

    # window styles / activation
    # GetWindowLongPtrW / SetWindowLongPtrW are real exports only in 64-bit user32 (macros on 32-bit).
    _get_long = getattr(user32, "GetWindowLongPtrW", None) or user32.GetWindowLongW
    _set_long = getattr(user32, "SetWindowLongPtrW", None) or user32.SetWindowLongW
    GetWindowLongPtrW = _sig(_get_long, LONG_PTR, HWND, ctypes.c_int)
    SetWindowLongPtrW = _sig(_set_long, LONG_PTR, HWND, ctypes.c_int, LONG_PTR)
    SetWindowPos = _sig(user32.SetWindowPos, BOOL, HWND, HWND, ctypes.c_int, ctypes.c_int,
                        ctypes.c_int, ctypes.c_int, UINT)
    SetLayeredWindowAttributes = _sig(user32.SetLayeredWindowAttributes, BOOL, HWND, DWORD,
                                      wintypes.BYTE, DWORD)
    SystemParametersInfoW = _sig(user32.SystemParametersInfoW, BOOL, UINT, UINT, ctypes.c_void_p, UINT)
    GetWindowThreadProcessId = _sig(user32.GetWindowThreadProcessId, DWORD, HWND,
                                    ctypes.POINTER(DWORD))
    IsWindow = _sig(user32.IsWindow, BOOL, HWND)
    IsIconic = _sig(user32.IsIconic, BOOL, HWND)
    ShowWindow = _sig(user32.ShowWindow, BOOL, HWND, ctypes.c_int)
    BringWindowToTop = _sig(user32.BringWindowToTop, BOOL, HWND)
    SetForegroundWindow = _sig(user32.SetForegroundWindow, BOOL, HWND)
    AllowSetForegroundWindow = _sig(user32.AllowSetForegroundWindow, BOOL, DWORD)
    AttachThreadInput = _sig(user32.AttachThreadInput, BOOL, DWORD, DWORD, BOOL)
    SetFocus = _sig(user32.SetFocus, HWND, HWND)
    SetActiveWindow = _sig(user32.SetActiveWindow, HWND, HWND)

    # kernel32
    GetModuleHandleW = _sig(kernel32.GetModuleHandleW, HINSTANCE, wintypes.LPCWSTR)
    GetCurrentThreadId = _sig(kernel32.GetCurrentThreadId, DWORD)
    GetCurrentProcessId = _sig(kernel32.GetCurrentProcessId, DWORD)


_shcore_get_dpi = None
_shcore_loaded = False


def get_dpi_for_monitor(hmonitor: int) -> int | None:
    """Effective DPI of a monitor via shcore!GetDpiForMonitor (Windows 8.1+), or None if unavailable.

    The value depends on the process DPI awareness: 96 for DPI-unaware, the system DPI for
    system-aware, the real per-monitor DPI for per-monitor aware processes (Qt 6 is per-monitor v2).
    """
    global _shcore_get_dpi, _shcore_loaded
    if not _shcore_loaded:
        try:
            shcore = ctypes.WinDLL("shcore", use_last_error=True)
            _shcore_get_dpi = _sig(shcore.GetDpiForMonitor, HRESULT, HMONITOR, ctypes.c_int,
                                   ctypes.POINTER(UINT), ctypes.POINTER(UINT))
        except (OSError, AttributeError):
            _shcore_get_dpi = None
        _shcore_loaded = True  # set last: a concurrent first call just loads it again (harmless)
    if _shcore_get_dpi is None or not hmonitor:
        return None
    dx, dy = UINT(0), UINT(0)
    hr = _shcore_get_dpi(hmonitor, MDT_EFFECTIVE_DPI, ctypes.byref(dx), ctypes.byref(dy))
    if hr != 0 or dx.value == 0:
        return None
    return int(dx.value)


def last_error() -> int:
    return ctypes.get_last_error()
