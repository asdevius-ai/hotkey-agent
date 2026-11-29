"""Global hotkeys via RegisterHotKey on a dedicated message-loop thread.

``RegisterHotKey(NULL, id, ...)`` binds the hotkey to the CALLING thread: WM_HOTKEY is posted to that
thread's queue and ``UnregisterHotKey`` must be called from the same thread. ``HotkeyManager`` therefore
owns one thread with a plain ``GetMessageW`` loop and marshals every (un)register call onto it
(``PostThreadMessageW`` of a private WM_APP message + wait for the result).

Threading contract: ``on_trigger(name)`` is called FROM THE HOTKEY THREAD. It must return quickly and
must not touch Qt widgets; the app re-emits it as a Qt signal (queued connection) to the GUI thread.
All public methods are thread-safe and may also be called from inside ``on_trigger``.

``MOD_NOREPEAT`` is always added so holding the combination does not fire repeatedly.
"""

from __future__ import annotations

import ctypes
import logging
import queue
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from hotkey_agent.i18n import t
from hotkey_agent.win32 import api

log = logging.getLogger(__name__)

_WM_CALL = api.WM_APP + 0x41
_CALL_TIMEOUT_S = 5.0
_MAX_ID = 0xBFFF  # application hotkey ids must be in 0x0000..0xBFFF

_MODIFIERS: dict[str, int] = {
    "ctrl": api.MOD_CONTROL, "control": api.MOD_CONTROL, "ctl": api.MOD_CONTROL, "strg": api.MOD_CONTROL,
    "alt": api.MOD_ALT,
    "shift": api.MOD_SHIFT,
    "win": api.MOD_WIN, "windows": api.MOD_WIN, "super": api.MOD_WIN, "meta": api.MOD_WIN,
    "cmd": api.MOD_WIN,
}
# display order: Win, Ctrl, Alt, Shift  ("Win+Shift+K", "Ctrl+Alt+Space")
_MOD_ORDER: tuple[tuple[int, str], ...] = (
    (api.MOD_WIN, "Win"), (api.MOD_CONTROL, "Ctrl"), (api.MOD_ALT, "Alt"), (api.MOD_SHIFT, "Shift"),
)

# (canonical display name, vk, extra aliases); verified against WinUser.h VK_* values
_NAMED_KEYS: tuple[tuple[str, int, tuple[str, ...]], ...] = (
    ("Space", 0x20, ("spacebar",)),
    ("Esc", 0x1B, ("escape",)),
    ("Enter", 0x0D, ("return",)),
    ("Tab", 0x09, ()),
    ("Backspace", 0x08, ("back", "bksp")),
    ("Delete", 0x2E, ("del",)),
    ("Insert", 0x2D, ("ins",)),
    ("Home", 0x24, ()),
    ("End", 0x23, ()),
    ("PageUp", 0x21, ("pgup", "prior")),
    ("PageDown", 0x22, ("pgdn", "next")),
    ("Left", 0x25, ()),
    ("Up", 0x26, ()),
    ("Right", 0x27, ()),
    ("Down", 0x28, ()),
    ("PrintScreen", 0x2C, ("prtsc", "prtscr", "print", "snapshot")),
    ("Pause", 0x13, ("break",)),
    ("CapsLock", 0x14, ()),
    ("ScrollLock", 0x91, ()),
    ("NumLock", 0x90, ()),
    ("Apps", 0x5D, ("contextmenu",)),
    ("NumMultiply", 0x6A, ("num*",)),
    ("NumAdd", 0x6B, ("num+",)),
    ("NumSubtract", 0x6D, ("num-",)),
    ("NumDecimal", 0x6E, ("num.",)),
    ("NumDivide", 0x6F, ("num/",)),
    ("`", 0xC0, ("backtick", "grave", "tilde")),
    ("-", 0xBD, ("minus",)),
    ("=", 0xBB, ("plus", "+", "equals")),
    ("[", 0xDB, ()),
    ("]", 0xDD, ()),
    ("\\", 0xDC, ("backslash",)),
    (";", 0xBA, ("semicolon",)),
    ("'", 0xDE, ("quote", "apostrophe")),
    (",", 0xBC, ("comma",)),
    (".", 0xBE, ("period", "dot")),
    ("/", 0xBF, ("slash",)),
)


def _build_tables() -> tuple[dict[str, int], dict[int, str]]:
    keys: dict[str, int] = {}
    names: dict[int, str] = {}

    def add(canonical: str, vk: int, *aliases: str) -> None:
        names[vk] = canonical
        for alias in (canonical, *aliases):
            keys[alias.lower()] = vk

    for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789":
        add(c, ord(c))
    for i in range(1, 25):
        add(f"F{i}", 0x70 + i - 1)
    for i in range(10):
        add(f"Num{i}", 0x60 + i, f"numpad{i}")
    for canonical, vk, aliases in _NAMED_KEYS:
        add(canonical, vk, *aliases)
    return keys, names


_KEYS, _KEY_NAMES = _build_tables()


def _msg(msg_key: str, fallback: str, /, **kwargs: object) -> str:
    """t(msg_key) or, while that key is not in uk.py yet, the generic fallback key.

    Format fields must not be called ``key`` (t()'s own parameter name).
    """
    text = t(msg_key, **kwargs)
    return t(fallback, **kwargs) if text == msg_key else text


def _split(spec: str) -> list[str]:
    s = spec.strip()
    # "Ctrl+Shift++" -> the last key is "+" itself
    if s.endswith("+") and s[:-1].rstrip().endswith("+"):
        head = s[:-1].rstrip()[:-1]
        return [p.strip() for p in head.split("+")] + ["+"]
    return [p.strip() for p in s.split("+")]


def parse_hotkey(spec: str) -> tuple[int, int]:
    """'Ctrl+Alt+Space' -> (MOD_CONTROL|MOD_ALT|MOD_NOREPEAT, VK_SPACE). Case-insensitive.

    Exactly one non-modifier key and at least one modifier are required (a bare key would swallow
    normal typing system-wide). Raises ValueError with a Ukrainian message.
    """
    if not isinstance(spec, str) or not spec.strip():
        raise ValueError(_msg("settings.hotkeys.invalid_empty", "settings.hotkeys.invalid"))
    mods = 0
    vk: int | None = None
    for token in _split(spec):
        low = token.lower()
        if low in _MODIFIERS:
            mods |= _MODIFIERS[low]
            continue
        code = _KEYS.get(low)
        if code is None and low.startswith("0x"):
            try:
                code = int(low, 16)
            except ValueError:
                code = None
            if code is not None and not 0 < code < 0xFF:
                code = None
        if code is None:
            raise ValueError(_msg("settings.hotkeys.invalid_key", "settings.hotkeys.invalid", name=token))
        if vk is not None:
            raise ValueError(_msg("settings.hotkeys.invalid_multiple_keys", "settings.hotkeys.invalid"))
        vk = code
    if vk is None:
        raise ValueError(_msg("settings.hotkeys.invalid_no_key", "settings.hotkeys.invalid"))
    if not mods:
        raise ValueError(_msg("settings.hotkeys.invalid_no_modifier", "settings.hotkeys.invalid"))
    return mods | api.MOD_NOREPEAT, vk


def format_hotkey(mods: int, vk: int) -> str:
    """(mods, vk) -> canonical 'Ctrl+Alt+Space' (MOD_NOREPEAT is not shown). Round-trips parse_hotkey."""
    parts = [name for flag, name in _MOD_ORDER if mods & flag]
    parts.append(_KEY_NAMES.get(vk, f"0x{vk:02X}"))
    return "+".join(parts)


# --------------------------------------------------------------------------------------------------
@dataclass
class _Binding:
    id: int
    mods: int
    vk: int
    spec: str


class _NotRunning(Exception):
    pass


class _Call:
    __slots__ = ("fn", "done", "result", "exc", "cancelled")

    def __init__(self, fn: Callable[[], Any]) -> None:
        self.fn = fn
        self.cancelled = False  # caller gave up (post failed / timeout): do not run it later
        self.done = threading.Event()
        self.result: Any = None
        self.exc: BaseException | None = None


class HotkeyManager:
    """Owns the hotkey thread. ``on_trigger(name)`` runs on that thread (see module docstring)."""

    def __init__(self, on_trigger: Callable[[str], None]) -> None:
        self._on_trigger = on_trigger
        self._lock = threading.Lock()
        self._requests: queue.SimpleQueue[_Call] = queue.SimpleQueue()
        self._running = False
        self._tid = 0
        self._ready = threading.Event()
        # touched only on the hotkey thread:
        self._bindings: dict[str, _Binding] = {}
        self._by_id: dict[int, str] = {}
        self._next_id = 1
        self._thread = threading.Thread(target=self._run, name="hk-hotkeys", daemon=True)
        self._thread.start()
        if not self._ready.wait(_CALL_TIMEOUT_S):
            log.error("hotkeys: thread did not start")

    # ---- public API (any thread) ---------------------------------------------------------------
    @property
    def running(self) -> bool:
        return self._running

    def register(self, name: str, spec: str) -> tuple[bool, str]:
        """Bind ``name`` to ``spec``. Re-registering a name replaces its old binding only on success."""
        try:
            mods, vk = parse_hotkey(spec)
        except ValueError as e:
            return False, str(e)
        try:
            return self._call(lambda: self._register_now(name, mods, vk, spec))
        except (_NotRunning, TimeoutError):
            return False, self._service_error()

    def unregister(self, name: str) -> bool:
        try:
            return self._call(lambda: self._unregister_now(name))
        except (_NotRunning, TimeoutError):
            return False

    def reregister_all(self, mapping: dict[str, str]) -> dict[str, tuple[bool, str]]:
        """Make the bindings equal to ``mapping`` (names not in it are unregistered).

        Per name: on failure (invalid spec, conflict) the OLD binding of that name stays active.
        Swaps between our own names (A<->B) are handled.
        """
        results: dict[str, tuple[bool, str]] = {}
        parsed: dict[str, tuple[int, int, str]] = {}
        for name, spec in mapping.items():
            try:
                mods, vk = parse_hotkey(spec)
            except ValueError as e:
                results[name] = (False, str(e))
                continue
            parsed[name] = (mods, vk, spec)
        keep = set(mapping)
        try:
            results.update(self._call(lambda: self._reregister_now(parsed, keep)))
        except (_NotRunning, TimeoutError):
            err = self._service_error()
            for name in parsed:
                results[name] = (False, err)
        return results

    def bindings(self) -> dict[str, str]:
        """name -> canonical hotkey string of the currently active bindings."""
        try:
            return self._call(lambda: {n: format_hotkey(b.mods, b.vk) for n, b in self._bindings.items()})
        except (_NotRunning, TimeoutError):
            return {}

    def stop(self, timeout: float = _CALL_TIMEOUT_S) -> None:
        """Unregister everything, quit the loop and join the thread. Idempotent."""
        try:
            self._call(self._shutdown_now, timeout)
        except (_NotRunning, TimeoutError):
            if self._thread.is_alive() and self._tid:
                api.PostThreadMessageW(self._tid, api.WM_QUIT, 0, 0)
        if threading.current_thread() is not self._thread:
            self._thread.join(timeout)
            if self._thread.is_alive():
                log.error("hotkeys: thread did not stop")

    # ---- marshalling ------------------------------------------------------------------------------
    def _call(self, fn: Callable[[], Any], timeout: float = _CALL_TIMEOUT_S) -> Any:
        if threading.current_thread() is self._thread:
            return fn()
        call = _Call(fn)
        with self._lock:
            if not self._running:
                raise _NotRunning
            self._requests.put(call)
            if not api.PostThreadMessageW(self._tid, _WM_CALL, 0, 0):
                log.error("hotkeys: PostThreadMessageW failed (%d)", api.last_error())
                call.cancelled = True
                raise _NotRunning
        if not call.done.wait(timeout):
            call.cancelled = True
            log.error("hotkeys: call timed out")
            raise TimeoutError
        if call.exc is not None:
            raise call.exc
        return call.result

    def _drain(self, fail: bool = False) -> None:
        while True:
            try:
                call = self._requests.get_nowait()
            except queue.Empty:
                return
            if call.cancelled:
                continue
            if fail:
                call.exc = _NotRunning()
            else:
                try:
                    call.result = call.fn()
                except BaseException as e:  # delivered to the caller
                    call.exc = e
            call.done.set()

    # ---- hotkey thread ----------------------------------------------------------------------------
    def _run(self) -> None:
        msg = api.MSG()
        # create this thread's message queue before anyone posts to it
        api.PeekMessageW(ctypes.byref(msg), None, api.WM_USER, api.WM_USER, api.PM_NOREMOVE)
        self._tid = api.GetCurrentThreadId()
        with self._lock:
            self._running = True
        self._ready.set()
        try:
            while True:
                r = api.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if r == 0:
                    break
                if r == -1:
                    log.error("hotkeys: GetMessageW failed (%d)", api.last_error())
                    break
                if msg.message == api.WM_HOTKEY and not msg.hwnd:
                    name = self._by_id.get(int(msg.wParam))
                    if name is not None:
                        try:
                            self._on_trigger(name)
                        except Exception:
                            log.exception("hotkeys: on_trigger(%s) failed", name)
                elif msg.message == _WM_CALL:
                    self._drain()
        finally:
            self._unregister_all_now()
            with self._lock:
                self._running = False
            self._drain(fail=True)

    def _shutdown_now(self) -> None:
        self._unregister_all_now()
        api.PostQuitMessage(0)

    def _alloc_id(self) -> int:
        for _ in range(_MAX_ID):
            hid = self._next_id
            self._next_id = 1 if hid >= _MAX_ID else hid + 1
            if hid not in self._by_id:
                return hid
        raise RuntimeError("no free hotkey ids")

    def _raw_register(self, mods: int, vk: int) -> tuple[int | None, int]:
        hid = self._alloc_id()
        if api.RegisterHotKey(None, hid, mods, vk):
            return hid, 0
        return None, api.last_error()

    def _raw_unregister(self, hid: int) -> None:
        if not api.UnregisterHotKey(None, hid):
            log.warning("hotkeys: UnregisterHotKey(%d) failed (%d)", hid, api.last_error())

    def _add(self, name: str, hid: int, mods: int, vk: int, spec: str) -> None:
        self._bindings[name] = _Binding(hid, mods, vk, spec)
        self._by_id[hid] = name

    def _drop(self, name: str) -> _Binding | None:
        b = self._bindings.pop(name, None)
        if b is not None:
            self._by_id.pop(b.id, None)
            self._raw_unregister(b.id)
        return b

    def _error_text(self, err: int, spec: str) -> str:
        if err == api.ERROR_HOTKEY_ALREADY_REGISTERED:
            return t("error.hotkey_conflict", hotkey=spec)
        return _msg("error.hotkey_register_failed", "error.generic", hotkey=spec, code=err,
                    message=f"RegisterHotKey {spec}: {err}")

    @staticmethod
    def _service_error() -> str:
        return _msg("error.hotkey_service", "error.generic", message="hotkey thread is not running")

    def _register_now(self, name: str, mods: int, vk: int, spec: str) -> tuple[bool, str]:
        cur = self._bindings.get(name)
        if cur is not None and (cur.mods, cur.vk) == (mods, vk):
            cur.spec = spec
            return True, ""
        hid, err = self._raw_register(mods, vk)  # new first: the old binding survives a failure
        if hid is None:
            log.info("hotkeys: %s=%s not registered (%d)", name, spec, err)
            return False, self._error_text(err, spec)
        if cur is not None:
            self._drop(name)
        self._add(name, hid, mods, vk, spec)
        log.info("hotkeys: %s=%s registered", name, format_hotkey(mods, vk))
        return True, ""

    def _unregister_now(self, name: str) -> bool:
        return self._drop(name) is not None

    def _unregister_all_now(self) -> None:
        for name in list(self._bindings):
            self._drop(name)

    def _holder(self, mods: int, vk: int) -> str | None:
        for name, b in self._bindings.items():
            if (b.mods, b.vk) == (mods, vk):
                return name
        return None

    def _reregister_now(self, parsed: dict[str, tuple[int, int, str]],
                        keep: set[str]) -> dict[str, tuple[bool, str]]:
        results: dict[str, tuple[bool, str]] = {}
        for name in list(self._bindings):
            if name not in keep:
                self._drop(name)
        pending = dict(parsed)
        while pending:
            # 1) everything whose target is not held by another of our names: new-first, strict
            progress = True
            while progress:
                progress = False
                for name, (mods, vk, spec) in list(pending.items()):
                    holder = self._holder(mods, vk)
                    if holder is not None and holder != name:
                        continue
                    results[name] = self._register_now(name, mods, vk, spec)
                    del pending[name]
                    progress = True
            if not pending:
                break
            # 2) target held by one of ours that is not going to move -> conflict
            blocked = [n for n in pending if self._holder(*pending[n][:2]) not in pending]
            if blocked:
                for name in blocked:
                    spec = pending.pop(name)[2]
                    results[name] = (False, t("error.hotkey_conflict", hotkey=spec))
                continue
            # 3) only cycles left (A<->B): release all old ones, bind new ones, restore on failure
            old = {n: self._drop(n) for n in pending}
            for name, (mods, vk, spec) in pending.items():
                hid, err = self._raw_register(mods, vk)
                if hid is not None:
                    self._add(name, hid, mods, vk, spec)
                    results[name] = (True, "")
                    continue
                results[name] = (False, self._error_text(err, spec))
                prev = old.get(name)
                if prev is not None:
                    rid, _ = self._raw_register(prev.mods, prev.vk)
                    if rid is not None:
                        self._add(name, rid, prev.mods, prev.vk, prev.spec)
                    else:
                        log.warning("hotkeys: could not restore %s=%s", name, prev.spec)
            pending.clear()
        return results
