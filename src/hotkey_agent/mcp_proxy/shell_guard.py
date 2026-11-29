"""Typing into a shell == running a command: detect when Type / MultiEdit would press Enter in a terminal.

windows-mcp 0.9.0 (verified in src/windows_mcp/desktop/service.py): `Type` clicks `loc` (or the label's
centre), then types; a real `\\n` in the text becomes `{Enter}`, `\\r` is dropped, braces are escaped (a
literal "{Enter}" is typed as characters), and `press_enter` sends `{Enter}` at the end. `MultiEdit`
calls `type(loc, text, clear=True)` per `[x, y, text]` / `[label, text]` entry, never with press_enter.

The proxy asks the user to confirm such a call when its target window is a shell / terminal or the Run
dialog. Target = root of `WindowFromPoint(loc)` when a point is given, else the foreground window (for a
label we do not know the point: the label comes from a Snapshot of the foreground window).

Win32 (user32, verified against the MS docs signatures): `HWND WindowFromPoint(POINT)`,
`HWND GetAncestor(HWND, UINT GA_ROOT=2)`, `HWND GetForegroundWindow()`, `HWND GetWindow(HWND, GW_OWNER=4)`,
`DWORD GetWindowThreadProcessId(HWND, LPDWORD)`, `int GetClassNameW(HWND, LPWSTR, int)`,
`int GetWindowTextW(HWND, LPWSTR, int)` (does not send WM_GETTEXT across processes, so it cannot hang on
a frozen app), `DPI_AWARENESS_CONTEXT SetThreadDpiAwarenessContext(DPI_AWARENESS_CONTEXT)` with
PER_MONITOR_AWARE_V2 = -4 (windows-mcp uses physical pixels; Windows 10 1607+, ignored when missing).

Everything fails closed: any error -> "needs confirmation". `target_kind` is the seam tests monkeypatch.
"""

from __future__ import annotations

import json
import logging
import sys
from typing import Any

log = logging.getLogger(__name__)

SHELL_PROCESSES = frozenset({
    "cmd.exe", "powershell.exe", "pwsh.exe", "windowsterminal.exe", "openconsole.exe", "conhost.exe",
    "wt.exe", "bash.exe", "wsl.exe", "mintty.exe", "alacritty.exe", "wezterm-gui.exe",
})
SHELL_CLASSES = frozenset({
    "ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS", "PseudoConsoleWindow", "mintty",
    "VirtualConsoleClass",
})
RUN_DIALOG_CLASS = "#32770"
RUN_DIALOG_PROCESS = "explorer.exe"
RUN_DIALOG_TITLES = frozenset({"run", "виконати", "запуск програми"})

GA_ROOT = 2
GW_OWNER = 4
DPI_PER_MONITOR_AWARE_V2 = -4
_FALSE_STRINGS = frozenset({"", "0", "false", "no", "off", "none", "null"})


class GuardError(Exception):
    """The target window could not be determined."""


# ---- argument analysis (pure) -----------------------------------------------------------------------


def _truthy(value: Any) -> bool:
    """press_enter as windows-mcp may read it (bool | str); unknown shapes count as true (fail closed)."""
    if value is None or value is False:
        return False
    if isinstance(value, str):
        return value.strip().lower() not in _FALSE_STRINGS
    if isinstance(value, (int, float)):
        return value != 0
    return True


def _has_newline(text: Any) -> bool:
    return "\n" in str(text) or "\r" in str(text)


def parse_point(loc: Any) -> tuple[int, int] | None:
    """`[x, y]` (list / tuple / JSON string) -> (x, y); None when no point. Raises GuardError if malformed."""
    if loc is None or loc == "":
        return None
    if isinstance(loc, str):
        try:
            loc = json.loads(loc)
        except ValueError as e:
            raise GuardError("bad loc") from e
    if not isinstance(loc, (list, tuple)) or len(loc) < 2:
        raise GuardError("bad loc")
    try:
        return int(loc[0]), int(loc[1])
    except (TypeError, ValueError) as e:
        raise GuardError("bad loc") from e


def _as_list(value: Any) -> list:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError as e:
            raise GuardError("bad list") from e
    if not isinstance(value, list):
        raise GuardError("bad list")
    return value


def enter_targets(tool: str, args: dict) -> list[tuple[int, int] | None] | None:
    """Points whose windows must be checked because the call presses Enter there.

    None: the call presses no Enter (nothing to check). A `None` point means "foreground window".
    Raises GuardError when the arguments cannot be understood (caller fails closed).
    """
    if tool == "Type":
        if not (_truthy(args.get("press_enter")) or _has_newline(args.get("text", ""))):
            return None
        point = parse_point(args.get("loc"))
        return [point]
    if tool == "MultiEdit":
        points: list[tuple[int, int] | None] = []
        for entry in _as_list(args.get("locs")):
            if not isinstance(entry, (list, tuple)) or len(entry) < 3:
                raise GuardError("bad locs entry")
            if _has_newline(entry[2]):
                points.append(parse_point(entry[:2]))
        for entry in _as_list(args.get("labels")):
            if not isinstance(entry, (list, tuple)) or len(entry) < 2:
                raise GuardError("bad labels entry")
            if _has_newline(entry[1]):
                points.append(None)
        return points or None
    return None


def typed_text(tool: str, args: dict) -> str:
    """The text a Type / MultiEdit call would enter (for the confirm prompt)."""
    if tool == "Type":
        return str(args.get("text", ""))
    parts: list[str] = []
    for key, idx in (("locs", 2), ("labels", 1)):
        try:
            entries = _as_list(args.get(key))
        except GuardError:
            continue
        parts += [str(e[idx]) for e in entries if isinstance(e, (list, tuple)) and len(e) > idx]
    return "\n".join(parts)


def classify(process: str, class_name: str, title: str, owner_process: str | None = None) -> str | None:
    """Kind of a top-level window: the shell's process name, "Run" for the Run dialog, or None."""
    proc = process.lower()
    if proc in SHELL_PROCESSES or class_name in SHELL_CLASSES:
        return proc or class_name
    if class_name == RUN_DIALOG_CLASS and RUN_DIALOG_PROCESS in (proc, (owner_process or "").lower()) \
            and title.strip().casefold() in RUN_DIALOG_TITLES:
        return "Run"
    return None


# ---- Win32 -------------------------------------------------------------------------------------------


_user32: Any = None


def _api() -> Any:
    global _user32
    if _user32 is not None:
        return _user32
    if sys.platform != "win32":
        raise GuardError("not Windows")
    import ctypes
    from ctypes import wintypes

    u = ctypes.WinDLL("user32", use_last_error=True)
    u.WindowFromPoint.argtypes = [wintypes.POINT]
    u.WindowFromPoint.restype = wintypes.HWND
    u.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    u.GetAncestor.restype = wintypes.HWND
    u.GetForegroundWindow.argtypes = []
    u.GetForegroundWindow.restype = wintypes.HWND
    u.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    u.GetWindow.restype = wintypes.HWND
    u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    u.GetWindowThreadProcessId.restype = wintypes.DWORD
    u.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    u.GetClassNameW.restype = ctypes.c_int
    u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    u.GetWindowTextW.restype = ctypes.c_int
    try:
        u.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        u.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
    except AttributeError:  # older than Windows 10 1607
        pass
    _user32 = u
    return u


def _process_name(u: Any, hwnd: int) -> str:
    import ctypes
    from ctypes import wintypes

    import psutil

    pid = wintypes.DWORD(0)
    if not u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)) or not pid.value:
        raise GuardError("no process for window")
    try:
        return psutil.Process(pid.value).name()
    except psutil.Error as e:
        raise GuardError("process name unavailable") from e


def _text(fn: Any, hwnd: int) -> str:
    import ctypes

    buf = ctypes.create_unicode_buffer(512)
    fn(hwnd, buf, len(buf))
    return buf.value


def _root_window(u: Any, point: tuple[int, int] | None) -> int:
    from ctypes import wintypes

    if point is None:
        hwnd = u.GetForegroundWindow()
    else:
        old = None
        setter = getattr(u, "SetThreadDpiAwarenessContext", None)
        if setter is not None:
            old = setter(DPI_PER_MONITOR_AWARE_V2)
        try:
            hwnd = u.WindowFromPoint(wintypes.POINT(point[0], point[1]))
        finally:
            if setter is not None and old:
                setter(old)
        if hwnd:
            hwnd = u.GetAncestor(hwnd, GA_ROOT) or hwnd
    if not hwnd:
        raise GuardError("no target window")
    return hwnd


def target_kind(point: tuple[int, int] | None) -> str | None:
    """Kind of the window at `point` (None = foreground), see `classify`. Raises GuardError."""
    u = _api()
    hwnd = _root_window(u, point)
    process = _process_name(u, hwnd)
    class_name = _text(u.GetClassNameW, hwnd)
    title = _text(u.GetWindowTextW, hwnd) if class_name == RUN_DIALOG_CLASS else ""
    owner_process = None
    if class_name == RUN_DIALOG_CLASS:
        owner = u.GetWindow(hwnd, GW_OWNER)
        if owner:
            try:
                owner_process = _process_name(u, owner)
            except GuardError:
                owner_process = None
    return classify(process, class_name, title, owner_process)


def shell_target(tool: str, args: dict) -> str | None:
    """None when the call is safe to forward without asking; else a short target description
    (process name, "Run", or "?" when it could not be determined). Never raises (fails closed)."""
    try:
        points = enter_targets(tool, args)
    except GuardError:
        return "?"
    if points is None:
        return None
    for point in dict.fromkeys(points):
        try:
            kind = target_kind(point)
        except Exception as e:  # noqa: BLE001 - fail closed on anything
            log.info("typing target unknown (%s); asking for confirmation", type(e).__name__)
            return "?"
        if kind:
            return kind
    return None
