"""Auto-context gathering: active window, selected text, clipboard (ARCHITECTURE.md §12).

Windows only. Every low-level Win32/COM call is a module-level function (`_open_clipboard_session`,
`_list_formats`, `_read_format`, `_write_formats`, `_uia_selected_text`, ...) so tests can monkeypatch
them; tests must never touch the real clipboard or send keys.

Privacy: gathered content is never logged (only field names and exception types).
Clipboard inspection fails closed: if the clipboard cannot be inspected it counts as excluded.
"""

from __future__ import annotations

import contextlib
import ctypes
import functools
import logging
import os
import threading
import time
from collections.abc import Iterator
from ctypes import wintypes
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from hotkey_agent import actions
from hotkey_agent.config import ContextCfg
from hotkey_agent.i18n import t

log = logging.getLogger(__name__)

# ---- constants -----------------------------------------------------------------------------------

CF_TEXT = 1
CF_BITMAP = 2
CF_METAFILEPICT = 3
CF_PALETTE = 9
CF_UNICODETEXT = 13
CF_ENHMETAFILE = 14
CF_OWNERDISPLAY = 0x80
CF_DIB = 8
CF_DIBV5 = 17
_DSP_FORMATS = {0x81, 0x82, 0x83, 0x8E}
_GDIOBJ_RANGE = range(0x300, 0x400)

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
GMEM_MOVEABLE = 0x0002
UIA_TEXT_PATTERN_ID = 10014

EXCLUDE_MONITOR_FORMAT = "ExcludeClipboardContentFromMonitorProcessing"
HISTORY_FORMAT = "CanIncludeInClipboardHistory"
CLOUD_FORMAT = "CanUploadToCloudClipboard"
VIEWER_IGNORE_FORMAT = "Clipboard Viewer Ignore"

TERMINAL_CLASSES = frozenset(
    {"ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS", "mintty", "PuTTY", "VirtualConsoleClass"}
)

# Windows whose process is a terminal, IDE with an embedded terminal or a remote/VM client: Ctrl+C there
# would interrupt a program or go to another machine, so the Ctrl+C selection fallback is never used.
TERMINAL_PROCESSES = frozenset(
    name.casefold()
    for name in (
        "WindowsTerminal.exe", "OpenConsole.exe", "Code.exe", "idea64.exe", "pycharm64.exe", "mstsc.exe",
        "vmware.exe", "vmconnect.exe", "VirtualBoxVM.exe", "wezterm-gui.exe", "alacritty.exe",
        "mintty.exe", "Tabby.exe", "putty.exe",
    )
)
HWND_MESSAGE = -3

OPEN_RETRIES = 10
OPEN_RETRY_DELAY_S = 0.02
UIA_BUDGET_S = 0.3
COPY_WAIT_S = 0.4
COPY_POLL_S = 0.01
MAX_SNAPSHOT_BYTES = 64 * 1024 * 1024


class ClipboardError(Exception):
    """The clipboard could not be opened or inspected."""


# ---- data ----------------------------------------------------------------------------------------


@dataclass
class ContextBundle:
    window_title: str | None = None
    process_name: str | None = None
    selected_text: str | None = None
    clipboard: str | None = None
    truncated: list[str] = field(default_factory=list)
    excluded: list[str] = field(default_factory=list)


# ---- Win32 binding (lazy, so importing never fails off Windows) ----------------------------------


@functools.cache
def _api() -> SimpleNamespace:
    u = ctypes.WinDLL("user32", use_last_error=True)
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    H = ctypes.c_void_p

    def sig(fn: Any, res: Any, *args: Any) -> None:
        fn.restype = res
        fn.argtypes = list(args)

    sig(u.CreateWindowExW, H, wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, H, H, H, H)
    sig(u.DestroyWindow, wintypes.BOOL, H)
    sig(u.OpenClipboard, wintypes.BOOL, H)
    sig(u.CloseClipboard, wintypes.BOOL)
    sig(u.EmptyClipboard, wintypes.BOOL)
    sig(u.EnumClipboardFormats, wintypes.UINT, wintypes.UINT)
    sig(u.GetClipboardFormatNameW, ctypes.c_int, wintypes.UINT, wintypes.LPWSTR, ctypes.c_int)
    sig(u.GetClipboardData, H, wintypes.UINT)
    sig(u.SetClipboardData, H, wintypes.UINT, H)
    sig(u.GetClipboardSequenceNumber, wintypes.DWORD)
    sig(u.GetForegroundWindow, H)
    sig(u.SetForegroundWindow, wintypes.BOOL, H)
    sig(u.GetWindowTextW, ctypes.c_int, H, wintypes.LPWSTR, ctypes.c_int)
    sig(u.GetWindowTextLengthW, ctypes.c_int, H)
    sig(u.GetClassNameW, ctypes.c_int, H, wintypes.LPWSTR, ctypes.c_int)
    sig(u.GetWindowThreadProcessId, wintypes.DWORD, H, ctypes.POINTER(wintypes.DWORD))
    sig(k.GlobalAlloc, H, wintypes.UINT, ctypes.c_size_t)
    sig(k.GlobalFree, H, H)
    sig(k.GlobalLock, H, H)
    sig(k.GlobalUnlock, wintypes.BOOL, H)
    sig(k.GlobalSize, ctypes.c_size_t, H)
    sig(k.OpenProcess, H, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    sig(k.CloseHandle, wintypes.BOOL, H)
    sig(k.QueryFullProcessImageNameW, wintypes.BOOL, H, wintypes.DWORD, wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD))
    return SimpleNamespace(u=u, k=k)


# ---- window helpers ------------------------------------------------------------------------------


def _foreground_window() -> int | None:
    h = _api().u.GetForegroundWindow()
    return int(h) if h else None


def _window_title(hwnd: int) -> str:
    u = _api().u
    n = u.GetWindowTextLengthW(hwnd)
    if n <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 1)
    u.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def _window_class(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    _api().u.GetClassNameW(hwnd, buf, 256)
    return buf.value


def _window_pid(hwnd: int) -> int:
    pid = wintypes.DWORD(0)
    _api().u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def _process_image_name(pid: int) -> str | None:
    k = _api().k
    h = k.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return None
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(1024)
        if not k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return None
        return buf.value.replace("/", "\\").rsplit("\\", 1)[-1] or None
    finally:
        k.CloseHandle(h)


def _bring_to_foreground(hwnd: int) -> bool:
    if _foreground_window() == hwnd:
        return True
    with contextlib.suppress(Exception):
        _api().u.SetForegroundWindow(hwnd)
        time.sleep(0.05)
    return _foreground_window() == hwnd


# ---- clipboard backend ---------------------------------------------------------------------------


def _create_owner_window() -> int | None:
    """A hidden message-only window used as clipboard owner (a NULL owner cannot SetClipboardData
    reliably after EmptyClipboard). Created and destroyed on the calling thread."""
    h = _api().u.CreateWindowExW(
        0, "STATIC", None, 0, 0, 0, 0, 0, ctypes.c_void_p(HWND_MESSAGE), None, None, None
    )
    return int(h) if h else None


def _destroy_window(hwnd: int) -> None:
    _api().u.DestroyWindow(hwnd)


@contextlib.contextmanager
def _open_clipboard_session() -> Iterator[None]:
    """Open the clipboard (with retries) and always close it. Raises ClipboardError."""
    u = _api().u
    owner: int | None = None
    try:
        owner = _create_owner_window()
    except Exception as e:
        log.debug("clipboard owner window failed (%s)", type(e).__name__)
    try:
        for _ in range(OPEN_RETRIES):
            if u.OpenClipboard(owner):
                break
            time.sleep(OPEN_RETRY_DELAY_S)
        else:
            raise ClipboardError("OpenClipboard failed")
        try:
            yield
        finally:
            with contextlib.suppress(Exception):
                u.CloseClipboard()
    finally:
        if owner:
            with contextlib.suppress(Exception):
                _destroy_window(owner)


def _clipboard_sequence() -> int:
    return int(_api().u.GetClipboardSequenceNumber())


def _list_formats() -> list[int]:
    """Formats on the open clipboard, in enumeration order."""
    u = _api().u
    out: list[int] = []
    fmt = 0
    while True:
        fmt = int(u.EnumClipboardFormats(fmt))
        if not fmt:
            break
        out.append(fmt)
    return out


def _format_name(fmt: int) -> str | None:
    """Registered format name (None for predefined formats)."""
    if fmt < 0xC000:
        return None
    buf = ctypes.create_unicode_buffer(256)
    n = _api().u.GetClipboardFormatNameW(fmt, buf, 256)
    return buf.value if n > 0 else None


def _read_format(fmt: int) -> bytes | None:
    """Raw bytes of an HGLOBAL-based format on the open clipboard; None if unreadable."""
    api = _api()
    h = api.u.GetClipboardData(fmt)
    if not h:
        return None
    size = api.k.GlobalSize(h)
    ptr = api.k.GlobalLock(h)
    if not ptr:
        return None
    try:
        return ctypes.string_at(ptr, size) if size else b""
    finally:
        api.k.GlobalUnlock(h)


def _write_formats(items: list[tuple[int, bytes]]) -> None:
    """Replace the clipboard content (EmptyClipboard + SetClipboardData with fresh GMEM_MOVEABLE
    copies). Raises ClipboardError if the clipboard cannot be opened or any format fails."""
    api = _api()
    failed = 0
    with _open_clipboard_session():
        if not api.u.EmptyClipboard():
            raise ClipboardError("EmptyClipboard failed")
        for fmt, data in items:
            h = api.k.GlobalAlloc(GMEM_MOVEABLE, max(len(data), 1))
            if not h:
                failed += 1
                continue
            ptr = api.k.GlobalLock(h)
            if not ptr:
                api.k.GlobalFree(h)
                failed += 1
                continue
            ctypes.memmove(ptr, data, len(data))
            api.k.GlobalUnlock(h)
            if not api.u.SetClipboardData(fmt, h):
                api.k.GlobalFree(h)
                failed += 1
    if failed:
        raise ClipboardError(f"{failed} format(s) not restored")


# ---- exclusion / text reading --------------------------------------------------------------------


def _dword_is_zero(data: bytes | None) -> bool:
    return data is not None and len(data) >= 4 and int.from_bytes(data[:4], "little") == 0


def _inspect_open_clipboard(want_text: bool) -> tuple[bool, str | None]:
    """Must run inside an open session. Returns (excluded, text)."""
    formats = _list_formats()
    for fmt in formats:
        name = _format_name(fmt)
        if name is None:
            continue
        if name in (EXCLUDE_MONITOR_FORMAT, VIEWER_IGNORE_FORMAT):
            return True, None
        if name in (HISTORY_FORMAT, CLOUD_FORMAT) and _dword_is_zero(_read_format(fmt)):
            return True, None
    if not want_text or CF_UNICODETEXT not in formats:
        return False, None
    raw = _read_format(CF_UNICODETEXT)
    if raw is None:
        return False, None
    text = raw.decode("utf-16-le", errors="replace").split("\x00", 1)[0]
    return False, text


def _inspect(want_text: bool) -> tuple[bool, str | None]:
    try:
        with _open_clipboard_session():
            return _inspect_open_clipboard(want_text)
    except Exception as e:
        log.debug("clipboard inspection failed (%s); treating as excluded", type(e).__name__)
        return True, None


def clipboard_is_excluded() -> bool:
    """True when the clipboard must not be read (exclusion formats) or cannot be inspected."""
    return _inspect(False)[0]


def read_clipboard_text() -> str | None:
    """CF_UNICODETEXT of the clipboard; None if excluded, not text, or unreadable."""
    excluded, text = _inspect(True)
    return None if excluded else text


# ---- selected text -------------------------------------------------------------------------------


def _is_own_element(el: Any) -> bool:
    """True when the UIA element belongs to this process (our own windows are never read)."""
    try:
        return int(el.CurrentProcessId) == os.getpid()
    except Exception:
        return True  # cannot tell: do not read


def _uia_selected_blocking(max_chars: int) -> str | None:
    import comtypes
    import comtypes.client

    comtypes.CoInitialize()
    try:
        comtypes.client.GetModule("UIAutomationCore.dll")
        from comtypes.gen import UIAutomationClient as uia

        auto = comtypes.CoCreateInstance(
            uia.CUIAutomation._reg_clsid_, interface=uia.IUIAutomation,
            clsctx=comtypes.CLSCTX_INPROC_SERVER,
        )
        el = auto.GetFocusedElement()
        if el is None or el.CurrentIsPassword or _is_own_element(el):
            return None
        pattern = el.GetCurrentPattern(UIA_TEXT_PATTERN_ID)
        if not pattern:
            return None
        tp = pattern.QueryInterface(uia.IUIAutomationTextPattern)
        ranges = tp.GetSelection()
        parts: list[str] = []
        for i in range(ranges.Length):
            parts.append(ranges.GetElement(i).GetText(max_chars + 1))
        text = "\n".join(p for p in parts if p)
        return text or None
    finally:
        with contextlib.suppress(Exception):
            comtypes.CoUninitialize()


def _uia_selected_text(max_chars: int, budget_s: float = UIA_BUDGET_S) -> str | None:
    """Selection via UI Automation TextPattern within a time budget; None on any problem."""
    result: list[str | None] = []

    def work() -> None:
        try:
            result.append(_uia_selected_blocking(max_chars))
        except Exception as e:
            log.debug("UIA selection failed (%s)", type(e).__name__)

    th = threading.Thread(target=work, name="uia-selection", daemon=True)
    th.start()
    th.join(budget_s)
    if th.is_alive() or not result:
        return None
    return result[0]


def _snapshot_clipboard() -> list[tuple[int, bytes]] | None:
    """All clipboard formats as (id, bytes); None if they cannot all be restored faithfully."""
    try:
        with _open_clipboard_session():
            formats = _list_formats()
            has_dib = CF_DIB in formats or CF_DIBV5 in formats
            items: list[tuple[int, bytes]] = []
            total = 0
            for fmt in formats:
                if fmt in (CF_BITMAP, CF_PALETTE) and has_dib:
                    continue  # synthesized from the DIB, regenerated automatically
                if (fmt in (CF_BITMAP, CF_PALETTE, CF_METAFILEPICT, CF_ENHMETAFILE, CF_OWNERDISPLAY)
                        or fmt in _DSP_FORMATS or fmt in _GDIOBJ_RANGE):
                    return None
                data = _read_format(fmt)
                if data is None:
                    return None
                total += len(data)
                if total > MAX_SNAPSHOT_BYTES:
                    return None
                items.append((fmt, data))
            return items
    except Exception as e:
        log.debug("clipboard snapshot failed (%s)", type(e).__name__)
        return None


def _is_terminal(hwnd: int) -> bool:
    """Terminal / IDE / remote-desktop / VM window, by class or by process name; unknown counts as yes."""
    try:
        if _window_class(hwnd) in TERMINAL_CLASSES:
            return True
        name = _process_image_name(_window_pid(hwnd))
        return name is None or name.casefold() in TERMINAL_PROCESSES
    except Exception:
        return True  # unknown window: do not risk sending Ctrl+C


def _copy_selection(hwnd: int) -> tuple[str | None, bool]:
    """Safe copy fallback. Returns (text, excluded)."""
    if _is_terminal(hwnd):
        return None, False
    snapshot = _snapshot_clipboard()
    if snapshot is None:
        log.debug("copy fallback skipped: clipboard cannot be saved")
        return None, False
    if not _bring_to_foreground(hwnd):
        return None, False
    seq = _clipboard_sequence()
    try:
        ok, _msg = actions.execute(actions.Action("hotkey", "ctrl+c"))
        if not ok:
            return None, False
        deadline = time.monotonic() + COPY_WAIT_S
        changed = False
        while time.monotonic() < deadline:
            if _clipboard_sequence() != seq:
                changed = True
                break
            time.sleep(COPY_POLL_S)
        if not changed:
            return None, False
        excluded, text = _inspect(True)
        if excluded:
            return None, True
        return (text or None), False
    finally:
        try:
            if _clipboard_sequence() != seq:
                _restore_clipboard(snapshot)
        except Exception as e:
            log.warning("could not restore the clipboard (%s)", type(e).__name__)


def _restore_clipboard(snapshot: list[tuple[int, bytes]]) -> None:
    last: Exception | None = None
    for _ in range(3):
        try:
            _write_formats(snapshot)
            return
        except Exception as e:  # retry, another app may hold the clipboard
            last = e
            time.sleep(0.05)
    log.warning("could not restore the clipboard (%s)", type(last).__name__ if last else "unknown")


# ---- gather --------------------------------------------------------------------------------------


def _clip(value: str | None, limit: int, name: str, truncated: list[str]) -> str | None:
    if value is None:
        return None
    if len(value) > limit:
        truncated.append(name)
        return value[:limit]
    return value


def gather(cfg: ContextCfg, hwnd: int | None = None) -> ContextBundle:
    """Collect the enabled context fields. Never raises."""
    b = ContextBundle()
    limit = max(1, int(cfg.max_chars))
    target: int | None = hwnd
    own = False
    try:
        if target is None:
            target = _foreground_window()
        if target is not None:
            own = _window_pid(target) == os.getpid()
    except Exception as e:
        log.debug("window lookup failed (%s)", type(e).__name__)
        target = None

    if cfg.active_window and target is not None and not own:
        try:
            b.window_title = _clip(_window_title(target) or None, limit, "window_title", b.truncated)
        except Exception as e:
            log.debug("window title failed (%s)", type(e).__name__)
        try:
            b.process_name = _clip(
                _process_image_name(_window_pid(target)), limit, "process_name", b.truncated
            )
        except Exception as e:
            log.debug("process name failed (%s)", type(e).__name__)

    if cfg.selected_text and target is not None and not own:
        text: str | None = None
        try:
            text = _uia_selected_text(limit)
        except Exception as e:
            log.debug("UIA selection failed (%s)", type(e).__name__)
        if not text and cfg.selection_copy_fallback:
            try:
                text, was_excluded = _copy_selection(target)
                if was_excluded:
                    b.excluded.append("selected_text")
            except Exception as e:
                log.debug("copy fallback failed (%s)", type(e).__name__)
                text = None
        b.selected_text = _clip(text or None, limit, "selected_text", b.truncated)

    if cfg.clipboard:
        try:
            excluded, text = _inspect(True)
            if excluded:
                b.excluded.append("clipboard")
            else:
                b.clipboard = _clip(text or None, limit, "clipboard", b.truncated)
        except Exception as e:
            log.debug("clipboard failed (%s)", type(e).__name__)
    return b


# ---- prompt formatting ---------------------------------------------------------------------------

_OPEN = "<<<"
_CLOSE = ">>>"


def _escape(text: str) -> str:
    """Make sure the content cannot contain the fence markers."""
    return text.replace(_OPEN, "<<​<").replace(_CLOSE, ">>​>")


def _field(label: str, value: str, truncated: bool, multiline: bool) -> str:
    mark = f" {t('context.truncated')}" if truncated else ""
    body = _escape(value)
    if multiline:
        return f"{label}{mark}:\n{_OPEN}\n{body}\n{_CLOSE}"
    one_line = " ".join(body.split())
    return f"{label}{mark}: {_OPEN} {one_line} {_CLOSE}"


def format_for_prompt(b: ContextBundle) -> str:
    """Prompt block with the gathered context, or "" when there is nothing."""
    parts: list[str] = []
    if b.window_title:
        parts.append(_field(t("context.active_window"), b.window_title,
                            "window_title" in b.truncated, False))
    if b.process_name:
        parts.append(_field(t("context.process"), b.process_name,
                            "process_name" in b.truncated, False))
    if b.selected_text:
        parts.append(_field(t("context.selected_text"), b.selected_text,
                            "selected_text" in b.truncated, True))
    if b.clipboard:
        parts.append(_field(t("context.clipboard"), b.clipboard,
                            "clipboard" in b.truncated, True))
    if not parts:
        return ""
    return t("context.data_notice") + "\n\n" + "\n\n".join(parts)
