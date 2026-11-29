"""Real-user-input detection with WH_KEYBOARD_LL + WH_MOUSE_LL on a dedicated thread.

Design (see ARCHITECTURE.md §1/§15):

* The hooks are installed by an OWN thread (``SetWindowsHookExW(..., GetModuleHandleW(None), 0)``) that
  runs its own ``GetMessageW`` loop: low-level hooks are called "by sending a message to the thread that
  installed the hook", so a busy Qt GUI thread can never delay them.
* The hook procedures only read the struct, filter injected events and push a tiny tuple into a
  ``queue.SimpleQueue``; they ALWAYS return ``CallNextHookEx`` and never call user code, never block.
  A separate dispatcher thread applies the ignore rules and calls ``on_real_input(kind)`` at most once
  per ``throttle_s``. ``on_real_input``, ``ignore_point`` and ``ignore_keyboard`` all run on the
  dispatcher thread: they must be thread-safe and must not touch Qt widgets (the app keeps a lock-protected
  snapshot of ``Island.interactive_rects()`` in PHYSICAL pixels and a "island has focus" flag).
* Injected events (SendInput / mouse_event / keybd_event, i.e. Windows-MCP and our own actions) carry
  LLKHF_INJECTED / LLKHF_LOWER_IL_INJECTED (keyboard) or LLMHF_INJECTED / LLMHF_LOWER_IL_INJECTED (mouse)
  and never count as real input.

LowLevelHooksTimeout: per the LowLevelMouseProc docs, a hook procedure must return within
``HKCU\\Control Panel\\Desktop\\LowLevelHooksTimeout`` ms (capped at 1000 ms since Windows 10 1709);
on Windows 7+ a hook that times out is SILENTLY REMOVED and the application is not told. In Python the
callback first has to acquire the GIL, so a thread that holds the GIL for a long time (a long-running C
call that does not release it) can delay the callback. Mitigations here: the hook thread does nothing
else, the callback is a few attribute reads and one ``SimpleQueue.put``, user callbacks never run inside
it. Because removal is undetectable, the app may cheaply ``stop()`` + ``start()`` the hooks at the
beginning of each agent task to re-arm them.
"""

from __future__ import annotations

import ctypes
import logging
import queue
import threading
import time
from collections.abc import Callable

from hotkey_agent.win32 import api

log = logging.getLogger(__name__)

_START_TIMEOUT_S = 5.0

_KB_INJECTED_MASK = api.LLKHF_INJECTED | api.LLKHF_LOWER_IL_INJECTED
_MS_INJECTED_MASK = api.LLMHF_INJECTED | api.LLMHF_LOWER_IL_INJECTED
_KEY_DOWN_MSGS = frozenset((api.WM_KEYDOWN, api.WM_SYSKEYDOWN))
_MOUSE_MSGS = frozenset((
    api.WM_MOUSEMOVE,
    api.WM_LBUTTONDOWN, api.WM_LBUTTONUP, api.WM_RBUTTONDOWN, api.WM_RBUTTONUP,
    api.WM_MBUTTONDOWN, api.WM_MBUTTONUP, api.WM_XBUTTONDOWN, api.WM_XBUTTONUP,
    api.WM_MOUSEWHEEL, api.WM_MOUSEHWHEEL,
))

Event = tuple[str, int, int]  # (kind, x, y); kind is "keyboard" or "mouse"


def is_injected_keyboard(flags: int) -> bool:
    """KBDLLHOOKSTRUCT.flags has LLKHF_INJECTED (0x10) or LLKHF_LOWER_IL_INJECTED (0x02)."""
    return bool(flags & _KB_INJECTED_MASK)


def is_injected_mouse(flags: int) -> bool:
    """MSLLHOOKSTRUCT.flags has LLMHF_INJECTED (0x01) or LLMHF_LOWER_IL_INJECTED (0x02)."""
    return bool(flags & _MS_INJECTED_MASK)


def is_real_keyboard_event(w_param: int, flags: int) -> bool:
    """A physical key-down (WM_KEYDOWN / WM_SYSKEYDOWN, not injected)."""
    return w_param in _KEY_DOWN_MSGS and not is_injected_keyboard(flags)


def is_real_mouse_event(w_param: int, flags: int) -> bool:
    """A physical move, button or wheel event (not injected)."""
    return w_param in _MOUSE_MSGS and not is_injected_mouse(flags)


class InputHookThread:
    def __init__(self, on_real_input: Callable[[str], None],
                 ignore_point: Callable[[int, int], bool] | None = None,
                 ignore_keyboard: Callable[[], bool] | None = None,
                 throttle_s: float = 0.15) -> None:
        self._on_real_input = on_real_input
        self._ignore_point = ignore_point
        self._ignore_keyboard = ignore_keyboard
        self._throttle_s = max(0.0, float(throttle_s))
        self._events: queue.SimpleQueue[Event | None] = queue.SimpleQueue()
        self._last_emit = float("-inf")
        self._lock = threading.Lock()
        self._hook_thread: threading.Thread | None = None
        self._dispatch_thread: threading.Thread | None = None
        self._tid = 0
        self._kb_hook: int | None = None
        self._ms_hook: int | None = None
        # The C callback objects must outlive the hooks: keep them for the lifetime of this object.
        self._kb_proc = api.HOOKPROC(self._keyboard_proc)
        self._ms_proc = api.HOOKPROC(self._mouse_proc)
        # diagnostics (written only by the hook thread)
        self.injected_seen = 0
        self.hook_errors = 0

    # ---- public API -------------------------------------------------------------------------------
    @property
    def active(self) -> bool:
        th = self._hook_thread
        return bool(th is not None and th.is_alive() and self._kb_hook and self._ms_hook)

    def start(self) -> bool:
        """Install both hooks on the hook thread. Returns True when both are active."""
        with self._lock:
            if self.active:
                return True
            self._start_dispatcher()
            ready = threading.Event()
            box: dict[str, bool] = {}
            th = threading.Thread(target=self._hook_main, args=(ready, box), name="hk-input-hooks",
                                  daemon=True)
            self._hook_thread = th
            th.start()
            if not ready.wait(_START_TIMEOUT_S) or not box.get("ok"):
                log.error("input hooks: could not be installed")
                self._stop_locked(_START_TIMEOUT_S)
                return False
            log.info("input hooks: installed")
            return True

    def stop(self, timeout: float = _START_TIMEOUT_S) -> None:
        """Quit the hook loop (hooks are unhooked on that thread), stop the dispatcher. Idempotent."""
        with self._lock:
            self._stop_locked(timeout)

    def feed_event(self, kind: str, x: int = 0, y: int = 0) -> None:
        """Test seam: enqueue an event exactly as the hook procedures do."""
        self._events.put((kind, int(x), int(y)))

    # ---- internals --------------------------------------------------------------------------------
    def _stop_locked(self, timeout: float) -> None:
        th = self._hook_thread
        if th is not None:
            if (th.is_alive() and self._tid
                    and not api.PostThreadMessageW(self._tid, api.WM_QUIT, 0, 0)):
                log.warning("input hooks: PostThreadMessageW failed (%d)", api.last_error())
            if th is not threading.current_thread():
                th.join(timeout)
                if th.is_alive():
                    log.error("input hooks: thread did not stop")
            self._hook_thread = None
        dt = self._dispatch_thread
        if dt is not None:
            self._events.put(None)
            if dt is not threading.current_thread():
                dt.join(timeout)
            self._dispatch_thread = None

    def _start_dispatcher(self) -> None:
        if self._dispatch_thread is not None and self._dispatch_thread.is_alive():
            return
        self._dispatch_thread = threading.Thread(target=self._dispatch_main, name="hk-input-dispatch",
                                                 daemon=True)
        self._dispatch_thread.start()

    def _hook_main(self, ready: threading.Event, box: dict[str, bool]) -> None:
        msg = api.MSG()
        api.PeekMessageW(ctypes.byref(msg), None, api.WM_USER, api.WM_USER, api.PM_NOREMOVE)
        self._tid = api.GetCurrentThreadId()
        hmod = api.GetModuleHandleW(None)
        kb = api.SetWindowsHookExW(api.WH_KEYBOARD_LL, self._kb_proc, hmod, 0)
        kb_err = api.last_error()
        ms = api.SetWindowsHookExW(api.WH_MOUSE_LL, self._ms_proc, hmod, 0)
        ms_err = api.last_error()
        if not kb or not ms:
            log.error("input hooks: SetWindowsHookExW failed (kb=%d, mouse=%d)",
                      0 if kb else kb_err, 0 if ms else ms_err)
            for h in (kb, ms):
                if h:
                    api.UnhookWindowsHookEx(h)
            box["ok"] = False
            ready.set()
            return
        self._kb_hook, self._ms_hook = kb, ms
        box["ok"] = True
        ready.set()
        try:
            while True:
                r = api.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if r == 0:
                    break
                if r == -1:
                    log.error("input hooks: GetMessageW failed (%d)", api.last_error())
                    break
        finally:
            for h in (self._kb_hook, self._ms_hook):
                if h and not api.UnhookWindowsHookEx(h):
                    log.warning("input hooks: UnhookWindowsHookEx failed (%d)", api.last_error())
            self._kb_hook = self._ms_hook = None
            log.info("input hooks: removed")

    # Hook procedures: run on the hook thread inside GetMessageW. Keep them minimal.
    def _keyboard_proc(self, n_code: int, w_param: int, l_param: int) -> int:
        try:
            if n_code == api.HC_ACTION:
                flags = api.KBDLLHOOKSTRUCT.from_address(l_param).flags
                if flags & _KB_INJECTED_MASK:
                    self.injected_seen += 1
                elif w_param in _KEY_DOWN_MSGS:
                    self._events.put(("keyboard", 0, 0))
        except Exception:
            self.hook_errors += 1
        return api.CallNextHookEx(None, n_code, w_param, l_param)

    def _mouse_proc(self, n_code: int, w_param: int, l_param: int) -> int:
        try:
            if n_code == api.HC_ACTION and w_param in _MOUSE_MSGS:
                info = api.MSLLHOOKSTRUCT.from_address(l_param)
                if info.flags & _MS_INJECTED_MASK:
                    self.injected_seen += 1
                else:
                    self._events.put(("mouse", info.pt.x, info.pt.y))
        except Exception:
            self.hook_errors += 1
        return api.CallNextHookEx(None, n_code, w_param, l_param)

    def _dispatch_main(self) -> None:
        while True:
            ev = self._events.get()
            if ev is None:
                return
            self._handle_event(ev[0], ev[1], ev[2], time.monotonic())

    def _handle_event(self, kind: str, x: int, y: int, now: float) -> bool:
        """Apply throttle + ignore rules; returns True when on_real_input was called."""
        if now - self._last_emit < self._throttle_s:
            return False  # an emit happened very recently; nothing new to report
        try:
            if kind == "mouse" and self._ignore_point is not None and self._ignore_point(x, y):
                return False
            if kind == "keyboard" and self._ignore_keyboard is not None and self._ignore_keyboard():
                return False
        except Exception:
            # fail safe: when in doubt it is real input (pausing the agent is the safe side)
            log.exception("input hooks: ignore callback failed")
        self._last_emit = now
        try:
            self._on_real_input(kind)
        except Exception:
            log.exception("input hooks: on_real_input failed")
        return True
