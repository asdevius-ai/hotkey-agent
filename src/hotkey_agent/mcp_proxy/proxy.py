"""MCP stdio proxy between claude (client) and Windows-MCP (upstream), ARCHITECTURE.md §9.

Transport: JSON-RPC 2.0, one UTF-8 JSON object per `\\n`-terminated line on stdin/stdout (binary mode).
Nothing but protocol messages is ever written to stdout (`sys.stdout` is pointed at stderr).

`tools/call` order (fail closed at every step, denials are normal results with `isError: true`):
  1. not in the allowed set -> deny            2. PAUSE_TOOLS -> IPC `gate`
  3. destructive -> IPC `confirm`, then `gate` again (a pause/cancel may have started meanwhile)
  4. strip STRIP_ARGS, Snapshot `use_vision=false` unless vision; Clipboard read of an excluded
     clipboard -> "hidden" result without forwarding
  5. input tools take the desktop lock; Type / MultiEdit that press Enter in a shell / terminal / the
     Run dialog (`shell_guard`) -> `confirm` (+ `gate`) first
  6. forward to upstream                       7. IPC `tool_done` (fire and forget, own thread)
`AskUser` is answered locally via IPC `ask`.
CDP tools (`tool_policy.CDP_TOOLS`, only when the app's config has `cdp.enabled`) are listed and run by the
proxy itself through `cdp.py` (127.0.0.1 only), never forwarded upstream. They follow steps 1-3 like any
other tool (BrowserClick / BrowserType are PAUSE_TOOLS; BrowserType with a line break, or into a password
field detected over CDP, needs `confirm`). Page-controlled output (tab titles, page text) is fenced and
marked as DATA, page text is truncated to `cdp.PAGE_TEXT_MAX`.

Time budget: claude gives a call MCP_TOOL_TIMEOUT (900 s). Every IPC wait of one call is limited to what
is left of `CALL_BUDGET - MIN_FORWARD_TIMEOUT`, and the call is forwarded only with at least
`MIN_FORWARD_TIMEOUT` of the budget left; otherwise it is denied (never forwarded after claude gave up).

Cancellation: `notifications/cancelled` from claude marks the call; a call still waiting in gate /
confirm / ask wakes up at once and is never forwarded, and no response is sent for it (MCP spec).

Pause DURING a forwarded call (the user touches the mouse while the agent acts):
* Watch: while a gated call is in flight upstream, the proxy probes the app every `WATCH_POLL_S` with an
  IPC `gate` that may wait only `PROBE_TIMEOUT` (RUNNING answers at once; PAUSED blocks, so no answer in
  time = paused; a deny = cancelled / killed). Then it sends `notifications/cancelled` for that request
  upstream (best effort) and waits at most `CANCEL_GRACE_S` for the answer; without one the call ends
  with "interrupted, result unknown, Snapshot first". Verified in windows-mcp 0.9.0 (desktop/service.py,
  tools/control_notifications.py): with `--no-control` its per-key checkpoints are no-ops and a sync tool
  keeps running in its worker thread after a cancellation, so the cancel only stops work that has not
  started; that is why long typing is also split (below).
* Chunked typing: windows-mcp types text with a line break, tab or brace KEY BY KEY (~0.1 s per
  character; other text of 20+ characters is pasted in one step). Such a `Type` longer than
  `TYPE_CHUNK_CHARS` is sent as several `Type` calls with a gate probe before each one; when the user
  intervened the proxy stops and tells the model how many characters were typed. windows-mcp 0.9.0 Type
  REQUIRES `loc` or `label` and always clicks there first (caret_position "idle" = where that click puts
  the caret), so a continuation cannot "type at the caret": every chunk keeps the same loc/label, later
  chunks use `caret_position="end"`, `clear` only on the first, `press_enter` only on the last. "End"
  reaches the end of the typed text only when the field was cleared or typing was at its end anyway, and
  only while the text typed so far has no line break (End stops at the end of the CLICKED line in
  multi-line fields that windows-mcp does not detect as such, e.g. web text areas). So chunk boundaries
  are placed only inside the first line and only for `clear=true` or `caret_position="end"`; anything
  else is forwarded whole and relies on the watch above.
* `MultiEdit` with several fields is sent one field per call (same order as windows-mcp: `locs`, then
  `labels`), with a gate probe before each field.

Only `tools` (and `logging`) capabilities are exposed; other MCP features of the upstream are not proxied
(nothing else goes through the gate). Upstream crash: pending calls get isError, the upstream is
restarted once (re-initialized with the client's params); after a second failure every call is isError.
Test overrides (`HK_TEST_MODE`, `HK_UPSTREAM_COMMAND`, `HK_TEST_CLIPBOARD_EXCLUDED`) are ignored in the
frozen build.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import sys
import threading
import time
import tomllib
import unicodedata
import uuid
from types import SimpleNamespace
from typing import Any, BinaryIO

from hotkey_agent import __version__, cdp, paths, tool_policy
from hotkey_agent.config import CdpCfg, LoggingCfg
from hotkey_agent.i18n import t
from hotkey_agent.ipc import (
    ENV_ADDRESS,
    ENV_KEY,
    IpcCancelled,
    IpcError,
    IpcTimeout,
    ipc_request,
    op_timeout,
)
from hotkey_agent.mcp_proxy import shell_guard
from hotkey_agent.mcp_proxy.upstream import Upstream, UpstreamError, upstream_env

log = logging.getLogger(__name__)

SERVER_NAME = tool_policy.MCP_SERVER_NAME
ASK_USER = tool_policy.ASK_USER_TOOL
DEFAULT_PROTOCOL = "2025-06-18"
UPSTREAM_PYTHON = "3.14"

ENV_TEST_MODE = "HK_TEST_MODE"
ENV_UPSTREAM_COMMAND = "HK_UPSTREAM_COMMAND"           # JSON list, honoured only with HK_TEST_MODE=1
ENV_TEST_CLIPBOARD_EXCLUDED = "HK_TEST_CLIPBOARD_EXCLUDED"  # "1"/"0", honoured only with HK_TEST_MODE=1

MAX_SPAWNS = 2               # initial start + one restart
INIT_TIMEOUT = 170.0         # first uvx run downloads Python 3.14 (claude's MCP_TIMEOUT is 180 s)
LIST_TIMEOUT = 60.0
CALL_BUDGET = 880.0          # whole tools/call incl. gate/confirm; claude's MCP_TOOL_TIMEOUT is 900 s
MIN_FORWARD_TIMEOUT = 30.0   # budget reserved for the upstream call itself
CONFIG_ATTEMPTS = 3
SUMMARY_ARGS_MAX = 300
SUMMARY_TEXT_MAX = 2000
LOCK_POLL_S = 0.1
# Tools that act on the focused window / pointer: forwarded one at a time (the shell check of a Type
# must still hold when it runs).
INPUT_TOOLS = frozenset({"Click", "Type", "Scroll", "Move", "Shortcut", "MultiSelect", "MultiEdit", "App"})
SHELL_GUARDED_TOOLS = frozenset({"Type", "MultiEdit"})
CDP_TOOL_NAMES = frozenset(tool_policy.CDP_TOOLS)
CDP_SELECTOR_MAX = 1000      # characters of a CSS selector
CDP_TEXT_MAX = 20000         # characters BrowserType may insert in one call
CDP_TABS_MAX = 50            # tabs listed by BrowserTabs
# Pause during a forwarded call (module docstring).
TYPE_CHUNK_CHARS = 40        # Type text typed key by key is sent in chunks of at most this many characters
UPSTREAM_KEYED_CHARS = ("\n", "\t", "{", "}")  # windows-mcp 0.9.0 types text with these key by key
PROBE_TIMEOUT = 0.8          # a gate probe not answered within this = the app is paused
WATCH_DELAY_S = 0.3          # short calls finish before the first probe
WATCH_POLL_S = 0.25          # probe period while a gated call is in flight upstream
CANCEL_GRACE_S = 5.0         # after an upstream cancel: wait this long for its answer, then give up
ENV_TEST_CANCEL_GRACE = "HK_TEST_CANCEL_GRACE"  # seconds, honoured only with HK_TEST_MODE=1

_VERSION_RE = re.compile(r"\d+(\.\d+){1,3}")
_FORWARD_NOTIFICATIONS = frozenset({
    "notifications/tools/list_changed", "notifications/message", "notifications/progress",
})


# ---- strings -------------------------------------------------------------------------------------

# Ukrainian fallbacks for i18n keys that may not exist yet in uk.py (t() returns the key when missing).
_FALLBACK: dict[str, str] = {
    "proxy.denied.paused": "Пауза: користувач втрутився і не відновив виконання. Дію не виконано.",
    "proxy.denied.cancelled": "Скасовано користувачем. Дію не виконано, зупинись.",
    "proxy.denied.killed": "Зупинено аварійною клавішею. Дію не виконано, зупинись.",
    "proxy.denied.no_task": "Немає активного завдання. Дію не виконано.",
    "proxy.denied.not_confirmed": "Дію не підтверджено користувачем. Не повторюй її без нового дозволу.",
    "proxy.denied.ipc": "Немає зв'язку з програмою Hotkey Agent. Дію не виконано.",
    "proxy.denied.generic": "Дію заборонено. Її не виконано.",
    "proxy.denied.timeout": "Час на цю дію вичерпано. Її не виконано.",
    "proxy.confirm.shell_target": "Введення в командний рядок ({target}), буде натиснуто Enter:",
    "proxy.invalid_args": "Неправильні аргументи для інструмента {tool}.",
    "proxy.upstream_crashed": "Windows-MCP аварійно завершився під час дії. Результат невідомий.",
    "proxy.upstream_error": "Помилка Windows-MCP: {message}",
    "proxy.clipboard_hidden": "Вміст буфера приховано (позначено як конфіденційний)",
    "proxy.ask.no_answer": "Користувач не відповів",
    "proxy.ask.description": (
        "Запитати користувача і дочекатися відповіді. Використовуй, коли бракує даних або треба "
        "вибрати один із варіантів. Повертає відповідь користувача текстом."
    ),
    "proxy.ask.question": "Коротке запитання українською",
    "proxy.ask.options": "Варіанти відповіді (кнопки), можна не вказувати",
    "proxy.ask.allow_text": "Чи можна відповісти власним текстом",
    "proxy.why.paused": "користувач втрутився (пауза)",
    "proxy.why.stopped": "завдання зупинено",
    "proxy.why.ipc": "немає зв'язку з програмою Hotkey Agent",
    "proxy.why.timeout": "час на дію вичерпано",
    "proxy.why.error": "помилка Windows-MCP",
    "proxy.interrupted": (
        "Дію перервано: {why} під час її виконання. Невідомо, чи її завершено. Після відновлення зроби "
        "Snapshot і перевір стан, перш ніж продовжувати."
    ),
    "proxy.type.partial": (
        "Введення перервано: {why}. Надруковано {typed} з {total} символів, решту НЕ надруковано "
        "(вона починається з: «{rest}»). Після відновлення зроби Snapshot, перевір поле і допиши лише решту."
    ),
    "proxy.type.partial_unknown": (
        "Ще {count} символів друкувалися в момент зупинки: невідомо, чи їх надруковано повністю."
    ),
    "proxy.multiedit.partial": (
        "Заповнення перервано: {why}. Заповнено полів: {done} з {total}, решту полів НЕ заповнено. "
        "Після відновлення зроби Snapshot і перевір форму."
    ),
    "proxy.multiedit.partial_unknown": "Поле №{n} заповнювалося в момент зупинки: невідомо, чи його заповнено.",
}


def tr(key: str, **kwargs: Any) -> str:
    text = t(key, **kwargs)
    if text != key:
        return text
    template = _FALLBACK.get(key, key)
    try:
        return template.format(**kwargs) if kwargs else template
    except (KeyError, IndexError, ValueError):
        return template


_DENY_KEYS = {
    "paused_timeout": "proxy.denied.paused",
    "cancelled": "proxy.denied.cancelled",
    "killed": "proxy.denied.killed",
    "no_task": "proxy.denied.no_task",
    "task_changed": "proxy.denied.cancelled",
}


def deny_text(tool: str, reason: str) -> str:
    if reason == "not_allowed":
        return t("error.tool_denied", tool=tool)
    if reason == "ipc":
        return tr("proxy.denied.ipc")
    if reason == "not_confirmed":
        return tr("proxy.denied.not_confirmed")
    if reason == "timeout":
        return tr("proxy.denied.timeout")
    return tr(_DENY_KEYS.get(reason, "proxy.denied.generic"))


_STEP_KEYS = {
    "Click": "step.click", "Type": "step.type", "Scroll": "step.scroll", "Move": "step.move",
    "Wait": "step.wait", "WaitFor": "step.waitfor", "Snapshot": "step.snapshot",
    "Screenshot": "step.screenshot", "PowerShell": "step.powershell", "Clipboard": "step.clipboard",
    "Process": "step.process", "MultiSelect": "step.multiselect", "MultiEdit": "step.multiedit",
    "DisplayInventory": "step.display",
    "BrowserTabs": "cdp.step.tabs", "BrowserText": "cdp.step.text", "BrowserClick": "cdp.step.click",
    "BrowserType": "cdp.step.type",
}


def describe(tool: str, args: dict) -> str:
    """Short human-readable Ukrainian description of a call (no argument values except names)."""
    if tool == "Shortcut":
        return t("step.shortcut", keys=str(args.get("shortcut") or "")[:60])
    if tool == "App":
        mode = str(args.get("mode") or "launch").lower()
        name = str(args.get("name") or args.get("executable") or "")[:80]
        if mode == "switch":
            return t("step.app_switch", name=name)
        if mode == "resize":
            return t("step.app_resize")
        return t("step.app_launch", name=name)
    key = _STEP_KEYS.get(tool)
    return t(key) if key else t("step.generic", tool=tool)


def confirm_summary(tool: str, args: dict) -> str:
    """Text for the island's confirm prompt: tool + human text, then the full command / the arguments."""
    head = describe(tool, args)
    if tool == "PowerShell":
        scripts = [str(args[k]) for k in ("command", "script", "code", "cmd") if isinstance(args.get(k), str)]
        if scripts:
            return head + "\n" + "\n".join(scripts)
    if tool == "App" and (args.get("executable") or args.get("name")):
        target = str(args.get("executable") or args.get("name"))
        extra = args.get("args")
        if isinstance(extra, list):
            extra = " ".join(str(a) for a in extra)
        return head + "\n" + target + (f" {extra}" if extra else "")
    if tool == "Process":
        return head + "\n" + str(args.get("name") or args.get("pid") or "")
    if tool == "Shortcut":
        return head
    try:
        detail = json.dumps(args, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        detail = str(args)
    if len(detail) > SUMMARY_ARGS_MAX:
        detail = detail[:SUMMARY_ARGS_MAX] + "..."
    return head + "\n" + detail


def password_confirm_summary(args: dict) -> str:
    """Confirm text for typing into a web password field: never shows the text itself."""
    text = args.get("text")
    count = len(text) if isinstance(text, str) else 0
    selector = str(args.get("css_selector") or "")[:200]
    return f"BrowserType: {describe('BrowserType', args)}\n" + t("cdp.confirm.password", selector=selector,
                                                                    count=count)


def redact_password_args(args: dict) -> dict:
    """Arguments for logs / tool_done of BrowserType: the text is replaced by its length."""
    out = dict(args)
    if isinstance(out.get("text"), str):
        out["text"] = f"<{len(out['text'])}>"
    return out


def shell_confirm_summary(tool: str, args: dict, target: str) -> str:
    """Confirm text for typing into a shell: the target and the whole text that would be entered."""
    text = shell_guard.typed_text(tool, args)
    if len(text) > SUMMARY_TEXT_MAX:
        text = text[:SUMMARY_TEXT_MAX] + "..."
    return f"{tool}: {describe(tool, args)}\n{tr('proxy.confirm.shell_target', target=target)}\n{text}"


def id_key(value: Any) -> tuple[str, Any] | None:
    """Hashable key for a JSON-RPC id (string or number); None for anything else (lists, dicts, bool)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        return ("s", value)
    if isinstance(value, (int, float)):
        return ("n", value)
    return None


class _Call:
    """State of one client tools/call (keyed by its JSON-RPC id)."""

    __slots__ = ("cancelled", "upstream_id")

    def __init__(self) -> None:
        self.cancelled = threading.Event()
        self.upstream_id: int | None = None


def ask_user_spec() -> dict:
    return {
        "name": ASK_USER,
        "description": tr("proxy.ask.description"),
        "inputSchema": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": tr("proxy.ask.question")},
                "options": {"type": "array", "items": {"type": "string"},
                            "description": tr("proxy.ask.options")},
                "allow_text": {"type": "boolean", "description": tr("proxy.ask.allow_text")},
            },
            "required": ["question"],
        },
    }


def text_result(text: str, is_error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def text_of_result(result: dict) -> str:
    content = result.get("content") if isinstance(result, dict) else None
    if not isinstance(content, list):
        return ""
    return "\n".join(str(b.get("text") or "") for b in content
                     if isinstance(b, dict) and b.get("type") == "text")


def sanitize_args(tool: str, args: dict, vision: bool) -> dict:
    out = {k: v for k, v in args.items() if k not in tool_policy.STRIP_ARGS.get(tool, ())}
    if tool == "Snapshot" and not vision:
        out["use_vision"] = False
    return out


def _one_line(value: Any, limit: int) -> str:
    s = " ".join(str(value).split())
    return s if len(s) <= limit else s[:limit] + "..."


def cdp_args_valid(tool: str, args: dict) -> bool:
    """Shape check of a CDP tool call (types and sizes; cdp.py validates the target id itself)."""
    if tool == "BrowserTabs":
        return True
    tid = args.get("target_id")
    if not isinstance(tid, str) or not 0 < len(tid) <= 128:
        return False
    if tool == "BrowserText":
        return True
    sel = args.get("css_selector")
    if not isinstance(sel, str) or not sel.strip() or len(sel) > CDP_SELECTOR_MAX:
        return False
    if tool == "BrowserType":
        text = args.get("text")
        return isinstance(text, str) and len(text) <= CDP_TEXT_MAX
    return tool == "BrowserClick"


def is_clipboard_read(tool: str, args: dict) -> bool:
    return tool == "Clipboard" and str(args.get("mode") or "get").strip().lower() != "set"


# ---- chunked Type / MultiEdit (module docstring: "Pause DURING a forwarded call") --------------------


def bool_arg(value: Any) -> bool | None:
    """windows-mcp 0.9.0 `as_bool`: a bool or the literals "true" / "false"; None for anything else."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        v = value.strip().casefold()
        if v in ("true", "false"):
            return v == "true"
    return None


def _cut_points(text: str, limit: int, size: int) -> list[int]:
    """Boundaries in (0, limit) so that every piece of text[:limit] has at most `size` characters;
    a boundary prefers to follow a space and never separates a combining mark from its base."""
    cuts: list[int] = []
    pos = 0
    while limit - pos > size:
        cut = pos + size
        space = text.rfind(" ", pos + size // 2, cut)
        if space >= 0:
            cut = space + 1
        while cut > pos + 1 and unicodedata.combining(text[cut]):
            cut -= 1
        cuts.append(cut)
        pos = cut
    return cuts


def plan_type_chunks(args: dict, size: int = TYPE_CHUNK_CHARS) -> list[dict] | None:
    """Split a Type call into consecutive Type calls, or None to forward it whole (see the docstring)."""
    text = args.get("text")
    if not isinstance(text, str) or len(text) <= size:
        return None
    if not any(c in text for c in UPSTREAM_KEYED_CHARS):
        return None  # windows-mcp pastes it in one step
    if args.get("loc") is None and args.get("label") is None:
        return None  # windows-mcp rejects it anyway
    clear = bool_arg(args.get("clear", False))
    enter = bool_arg(args.get("press_enter", False))
    if clear is None or enter is None:
        return None  # let windows-mcp report the bad value before anything is typed
    if not clear and args.get("caret_position", "idle") != "end":
        return None  # a continuation could not find the end of the inserted text
    breaks = [i for i in (text.find("\n"), text.find("\r")) if i >= 0]
    cuts = _cut_points(text, min(breaks) if breaks else len(text), size)
    if not cuts:
        return None
    pieces = [text[a:b] for a, b in zip([0, *cuts], [*cuts, len(text)], strict=True)]
    chunks: list[dict] = []
    for i, piece in enumerate(pieces):
        chunk = dict(args)
        chunk["text"] = piece
        if i > 0:
            chunk["clear"] = False
            chunk["caret_position"] = "end"
        if i < len(pieces) - 1:
            chunk["press_enter"] = False
        chunks.append(chunk)
    return chunks


def _list_arg(value: Any) -> list | None:
    """windows-mcp `_as_loc`: a list or its JSON text. None when missing; raises ValueError when bad."""
    if value is None:
        return None
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, list):
        raise ValueError("not a list")
    return value


def plan_multiedit(args: dict) -> list[dict] | None:
    """One MultiEdit call per field (locs first, then labels, as windows-mcp does), or None to forward
    the call whole (a single field, or arguments windows-mcp would reject before typing anything)."""
    try:
        locs = _list_arg(args.get("locs")) or []
        labels = _list_arg(args.get("labels")) or []
    except ValueError:
        return None
    fields: list[dict] = []
    for item in locs:
        if not (isinstance(item, list) and len(item) == 3 and isinstance(item[2], str)):
            return None
        fields.append({"locs": [item]})
    for item in labels:
        if not (isinstance(item, list) and len(item) == 2 and isinstance(item[1], str)):
            return None
        fields.append({"labels": [item]})
    if len(fields) < 2:
        return None
    rest = {k: v for k, v in args.items() if k not in ("locs", "labels")}
    return [{**rest, **f} for f in fields]


def plan_chunks(tool: str, args: dict) -> list[dict] | None:
    if tool == "Type":
        return plan_type_chunks(args)
    if tool == "MultiEdit":
        return plan_multiedit(args)
    return None


def why_text(reason: str) -> str:
    if reason == "paused":
        return tr("proxy.why.paused")
    if reason in ("ipc", "timeout", "error"):
        return tr(f"proxy.why.{reason}")
    return tr("proxy.why.stopped")


def partial_text(tool: str, chunks: list[dict], done: int, reason: str, unknown: bool) -> str:
    """Tool result after chunk `done` (0-based) could not run / finish: what was done, what was not."""
    why = why_text(reason)
    if tool == "MultiEdit":
        msg = tr("proxy.multiedit.partial", why=why, done=done, total=len(chunks))
        return msg + (" " + tr("proxy.multiedit.partial_unknown", n=done + 1) if unknown else "")
    full = "".join(str(c.get("text") or "") for c in chunks)
    typed = sum(len(str(c.get("text") or "")) for c in chunks[:done])
    msg = tr("proxy.type.partial", why=why, typed=typed, total=len(full), rest=_one_line(full[typed:], 60))
    if unknown:
        msg += " " + tr("proxy.type.partial_unknown", count=len(str(chunks[done].get("text") or "")))
    return msg


# ---- config / upstream command ---------------------------------------------------------------------


def parse_remote_config(reply: dict) -> dict | None:
    """Validate the IPC `config` reply; None if unusable."""
    wl = reply.get("whitelist")
    uvx = reply.get("uvx")
    ver = reply.get("windows_mcp_version")
    if not (isinstance(wl, list) and all(isinstance(x, str) for x in wl)):
        return None
    if not (isinstance(uvx, list) and uvx and all(isinstance(x, str) and x for x in uvx)):
        return None
    if not (isinstance(ver, str) and _VERSION_RE.fullmatch(ver)):
        return None
    return {"whitelist": wl, "vision": reply.get("vision") is True, "version": ver, "uvx": uvx,
            "cdp_port": _parse_cdp(reply.get("cdp"))}


def _parse_cdp(value: Any) -> int | None:
    """CDP port when the app enabled CDP with a valid port, else None (CDP tools off: fail closed)."""
    if not isinstance(value, dict) or value.get("enabled") is not True:
        return None
    port = value.get("port")
    if isinstance(port, bool) or not isinstance(port, int) or not 1024 <= port <= 65535:
        return None
    return port


def build_upstream_argv(uvx: list[str], version: str, tools: list[str]) -> list[str]:
    exe = shutil.which(uvx[0]) or uvx[0]
    return [exe, *uvx[1:], "--python", UPSTREAM_PYTHON, "--from", f"windows-mcp=={version}",
            "windows-mcp", "serve", "--no-control", "--tools", ",".join(tools)]


def _load_logging_cfg() -> LoggingCfg:
    """Read [logging] from config.toml read-only (the proxy must never rewrite or move the file)."""
    cfg = LoggingCfg()
    try:
        data = tomllib.loads(paths.config_path().read_text(encoding="utf-8"))
        section = data.get("logging")
        if isinstance(section, dict):
            for key in ("enabled", "log_tool_calls"):
                if isinstance(section.get(key), bool):
                    setattr(cfg, key, section[key])
    except Exception:  # missing / corrupt config: defaults
        pass
    return cfg


# ---- the proxy -------------------------------------------------------------------------------------


class Proxy:
    def __init__(self, out: BinaryIO, env: dict[str, str] | None = None, *, log_stderr: bool = False) -> None:
        self.env = dict(os.environ if env is None else env)
        self.out = out
        # Test overrides never apply to the shipped exe.
        self.test_mode = self.env.get(ENV_TEST_MODE) == "1" and not getattr(sys, "frozen", False)
        self.ipc_address = self.env.get(ENV_ADDRESS, "")
        self.ipc_key = self.env.get(ENV_KEY, "")
        self.log_stderr = log_stderr
        self._out_lock = threading.Lock()
        self._up_lock = threading.Lock()
        self._map_lock = threading.Lock()
        self._desktop_lock = threading.Lock()
        self._up: Upstream | None = None
        self._spawns = 0
        self._shutting_down = False
        self._client_init: dict | None = None
        self._calls: dict[tuple[str, Any], _Call] = {}  # in-flight client tools/call by id_key
        self._cdp_lock = threading.Lock()
        self.degraded = True
        self.allowed: set[str] = set()       # everything the agent may call (upstream + CDP), not AskUser
        self.upstream_tools: set[str] = set()
        self.cdp_cfg: SimpleNamespace | None = None  # set only when CDP is enabled (cdp.* take cfg.cdp)
        self.vision = False
        self.upstream_argv: list[str] = []

    # ---- output ------------------------------------------------------------------------------------

    def _write(self, msg: dict) -> None:
        data = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
        with self._out_lock:
            try:
                self.out.write(data)
                self.out.flush()
            except (OSError, ValueError) as e:
                log.warning("stdout write failed (%s)", type(e).__name__)

    def _respond(self, rid: Any, result: dict) -> None:
        self._write({"jsonrpc": "2.0", "id": rid, "result": result})

    def _error(self, rid: Any, code: int, message: str) -> None:
        self._write({"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}})

    # ---- IPC ---------------------------------------------------------------------------------------

    def _ipc(self, op: str, **fields: Any) -> dict | None:
        try:
            return ipc_request(self.ipc_address, self.ipc_key, {"op": op, **fields}, op_timeout(op))
        except IpcError as e:
            log.warning("IPC %s failed: %s", op, e)
            return None

    def _ipc_wait(self, op: str, deadline: float, cancel: threading.Event,
                  **fields: Any) -> tuple[dict | None, str]:
        """IPC request limited to the call's budget. (reply, "") or (None, "timeout"|"client_cancelled"|"ipc")."""
        timeout = op_timeout(op)
        limited = False
        left = deadline - time.monotonic()
        if left < timeout:
            timeout, limited = left, True
        if timeout <= 0:
            return None, "timeout"
        try:
            return ipc_request(self.ipc_address, self.ipc_key, {"op": op, **fields}, timeout,
                               cancel=cancel), ""
        except IpcCancelled:
            return None, "client_cancelled"
        except IpcTimeout:
            if limited:
                return None, "timeout"
            log.warning("IPC %s timed out", op)
            return None, "ipc"
        except IpcError as e:
            log.warning("IPC %s failed: %s", op, e)
            return None, "ipc"

    def configure(self) -> None:
        """Fetch the config over IPC. Without it the proxy runs degraded: only AskUser, no upstream."""
        reply = None
        for attempt in range(CONFIG_ATTEMPTS):
            reply = self._ipc("config")
            if reply is not None:
                break
            time.sleep(0.2 * (attempt + 1))
        parsed = parse_remote_config(reply) if reply is not None else None
        if parsed is None:
            log.error("no usable config over IPC; running without Windows-MCP")
            return
        tools = tool_policy.allowed_tools(parsed["whitelist"], parsed["vision"])
        port = parsed["cdp_port"]
        self.upstream_tools = set(tools)
        self.allowed = set(tool_policy.agent_tools(parsed["whitelist"], parsed["vision"], port is not None))
        if port is not None:
            self.cdp_cfg = SimpleNamespace(cdp=CdpCfg(enabled=True, port=port))
        self.vision = parsed["vision"]
        self.degraded = False
        override = self.env.get(ENV_UPSTREAM_COMMAND)
        if self.test_mode and override:
            try:
                cmd = json.loads(override)
                if isinstance(cmd, list) and cmd and all(isinstance(x, str) for x in cmd):
                    self.upstream_argv = cmd
            except ValueError:
                log.error("bad %s", ENV_UPSTREAM_COMMAND)
        if not self.upstream_argv and tools:
            self.upstream_argv = build_upstream_argv(parsed["uvx"], parsed["version"], tools)
        log.info("configured: %d tools, vision=%s, cdp=%s", len(tools), self.vision, port is not None)

    # ---- upstream lifecycle ------------------------------------------------------------------------

    def _spawn_locked(self) -> Upstream:
        if self._shutting_down:
            raise UpstreamError("shutting down")
        if not self.upstream_argv:
            raise UpstreamError("no upstream configured")
        if self._spawns >= MAX_SPAWNS:
            raise UpstreamError("upstream gave up")
        self._spawns += 1
        up = Upstream(self.upstream_argv, upstream_env(self.env), self._on_upstream_request,
                      self._on_upstream_notification, self._on_upstream_exit, log_stderr=self.log_stderr)
        self._up = up
        up.start()
        return up

    def _initialize_locked(self, up: Upstream) -> None:
        params = dict(self._client_init or {})
        params.setdefault("protocolVersion", DEFAULT_PROTOCOL)
        params["capabilities"] = {}  # no sampling/elicitation/roots for the upstream
        params.setdefault("clientInfo", {"name": "hk-mcp-proxy", "version": __version__})
        resp = up.request("initialize", params, INIT_TIMEOUT)
        if "result" not in resp or not isinstance(resp["result"], dict):
            raise UpstreamError("upstream initialize failed")
        up.init_result = resp["result"]
        up.notify("notifications/initialized")
        up.initialized = True

    def ensure_upstream(self) -> Upstream:
        """Running + initialized upstream, (re)starting it if allowed. Raises UpstreamError."""
        with self._up_lock:
            up = self._up
            if up is not None and up.alive and up.initialized:
                return up
            if up is None or not up.alive:
                up = self._spawn_locked()
            try:
                self._initialize_locked(up)
            except UpstreamError:
                up.close(grace=0)
                raise
            if self._shutting_down:
                up.close(grace=0)
                raise UpstreamError("shutting down")
            return up

    def start_upstream(self) -> None:
        """Spawn (not initialize) the upstream early so uvx can warm up while claude connects."""
        if self.degraded or not self.upstream_argv:
            return
        with self._up_lock:
            if self._up is None:
                try:
                    self._spawn_locked()
                except UpstreamError as e:
                    log.error("upstream start failed: %s", e)

    def _on_upstream_exit(self, up: Upstream) -> None:
        if self._shutting_down:
            return
        with self._up_lock:
            can_restart = self._up is up and self._spawns < MAX_SPAWNS
        if can_restart:
            log.warning("restarting upstream")
            threading.Thread(target=self._restart_quietly, name="upstream-restart", daemon=True).start()
        else:
            log.error("upstream died, no restarts left")

    def _restart_quietly(self) -> None:
        try:
            self.ensure_upstream()
        except UpstreamError as e:
            log.error("upstream restart failed: %s", e)

    def _on_upstream_request(self, msg: dict) -> None:
        up = self._up
        if up is None:
            return
        method = msg.get("method")
        if method == "ping":
            up.respond(msg["id"], {})
        elif method == "roots/list":
            up.respond(msg["id"], {"roots": []})
        else:
            up.respond(msg["id"], error={"code": -32601, "message": "Method not found"})

    def _on_upstream_notification(self, msg: dict) -> None:
        if msg.get("method") in _FORWARD_NOTIFICATIONS:
            self._write({"jsonrpc": "2.0", "method": msg["method"], "params": msg.get("params") or {}})

    def shutdown(self) -> None:
        self._shutting_down = True
        up = self._up
        if up is not None:
            up.close(grace=1.0)

    # ---- client messages ---------------------------------------------------------------------------

    def handle_line(self, raw: bytes) -> None:
        raw = raw.strip()
        if not raw:
            return
        try:
            msg = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._error(None, -32700, "Parse error")
            return
        if not isinstance(msg, dict):
            self._error(None, -32600, "Invalid Request")
            return
        method = msg.get("method")
        if not isinstance(method, str):
            return  # a response from the client: we never send requests to it
        if "id" not in msg or msg["id"] is None:
            self._client_notification(method, msg.get("params"))
            return
        rid = msg["id"]
        key = id_key(rid)
        if key is None:
            self._error(None, -32600, "Invalid Request")
            return
        call: _Call | None = None
        if method == "tools/call":
            # Registered before the worker starts, so a cancellation that follows is never missed.
            with self._map_lock:
                if key in self._calls:
                    call = None
                else:
                    call = self._calls[key] = _Call()
            if call is None:
                self._error(rid, -32600, "Duplicate request id")
                return
        threading.Thread(target=self._handle_request, args=(rid, method, msg.get("params"), call),
                         name=f"req-{method}", daemon=True).start()

    def _client_notification(self, method: str, params: Any) -> None:
        if method != "notifications/cancelled" or not isinstance(params, dict):
            return  # notifications/initialized was already sent to the upstream by the proxy
        key = id_key(params.get("requestId"))
        if key is None:
            log.info("notifications/cancelled with an invalid requestId ignored")
            return
        with self._map_lock:
            call = self._calls.get(key)
            if call is None:
                return
            call.cancelled.set()  # wakes a gate / confirm / ask wait; the call is never forwarded
            uid = call.upstream_id
        log.info("tools/call cancelled by the client")
        up = self._up
        if uid is not None and up is not None and up.alive:
            reason = params.get("reason")
            with contextlib.suppress(UpstreamError):
                up.notify("notifications/cancelled",
                          {"requestId": uid, "reason": reason if isinstance(reason, str) else None})

    def _handle_request(self, rid: Any, method: str, params: Any, call: _Call | None = None) -> None:
        params = params if isinstance(params, dict) else {}
        try:
            if method == "initialize":
                self._respond(rid, self._initialize(params))
            elif method == "ping":
                self._respond(rid, {})
            elif method == "tools/list":
                self._respond(rid, self._tools_list(params))
            elif method == "tools/call":
                call = call or _Call()
                result = self._tools_call(rid, params, call)
                if call.cancelled.is_set():
                    log.info("no response for a cancelled tools/call")  # MCP: do not answer
                else:
                    self._respond(rid, result)
            elif method == "logging/setLevel":
                self._forward_plain(rid, method, params)
            else:
                self._error(rid, -32601, "Method not found")
        except Exception:
            log.exception("request %s failed", method)
            self._error(rid, -32603, "Internal error")
        finally:
            if call is not None:
                key = id_key(rid)
                with self._map_lock:
                    if key is not None and self._calls.get(key) is call:
                        del self._calls[key]

    def _forward_plain(self, rid: Any, method: str, params: dict) -> None:
        try:
            resp = self.ensure_upstream().request(method, params, LIST_TIMEOUT)
        except UpstreamError:
            self._respond(rid, {})
            return
        self._write({"jsonrpc": "2.0", "id": rid, **{k: v for k, v in resp.items() if k in ("result", "error")}})

    def _initialize(self, params: dict) -> dict:
        self._client_init = params
        base: dict = {}
        if not self.degraded and self.upstream_argv:
            try:
                base = self.ensure_upstream().init_result or {}
            except UpstreamError as e:
                log.error("upstream initialize failed: %s", e)
        caps_in = base.get("capabilities") if isinstance(base.get("capabilities"), dict) else {}
        tools_cap = caps_in.get("tools") if isinstance(caps_in.get("tools"), dict) else {}
        caps: dict = {"tools": tools_cap}
        if isinstance(caps_in.get("logging"), dict):
            caps["logging"] = caps_in["logging"]
        info = base.get("serverInfo") if isinstance(base.get("serverInfo"), dict) else {}
        version = info.get("version") if isinstance(info.get("version"), str) else __version__
        protocol = base.get("protocolVersion") or params.get("protocolVersion") or DEFAULT_PROTOCOL
        return {"protocolVersion": protocol, "capabilities": caps,
                "serverInfo": {"name": SERVER_NAME, "version": version}}

    def _tools_list(self, params: dict) -> dict:
        tools: list[dict] = []
        next_cursor = None
        if not self.degraded and self.upstream_tools and self.upstream_argv:
            try:
                resp = self.ensure_upstream().request("tools/list", params, LIST_TIMEOUT)
                result = resp.get("result") if isinstance(resp.get("result"), dict) else {}
                for tool in result.get("tools") or []:
                    if isinstance(tool, dict) and tool.get("name") in self.upstream_tools:
                        tools.append(tool)
                next_cursor = result.get("nextCursor")
            except UpstreamError as e:
                log.error("tools/list from upstream failed: %s", e)
        if not params.get("cursor"):
            if not self.degraded and self.cdp_cfg is not None:
                tools.extend(dict(spec) for spec in cdp.CDP_TOOLS if spec["name"] in self.allowed)
            tools.append(ask_user_spec())
        out: dict = {"tools": tools}
        if isinstance(next_cursor, str) and next_cursor:
            out["nextCursor"] = next_cursor
        return out

    # ---- tools/call ----------------------------------------------------------------------------------

    def _gate(self, call_id: str, tool: str, args: dict, deadline: float, call: _Call) -> str:
        """'' when allowed, else a deny reason."""
        reply, err = self._ipc_wait("gate", deadline, call.cancelled, call_id=call_id, tool=tool, args=args)
        if reply is None:
            return err
        if reply.get("allow") is not True:
            reason = reply.get("reason")
            return reason if isinstance(reason, str) and reason else "denied"
        return "client_cancelled" if call.cancelled.is_set() else ""

    def _confirm(self, call_id: str, tool: str, args: dict, summary: str, deadline: float, call: _Call,
                 gated: bool) -> str:
        """IPC confirm, then the gate again (a pause/cancel may have started meanwhile). '' = go on."""
        reply, err = self._ipc_wait("confirm", deadline, call.cancelled, call_id=call_id, tool=tool, args=args,
                                    summary=summary)
        if reply is None:
            return err
        if reply.get("allow") is not True:
            return "not_confirmed"
        if call.cancelled.is_set():
            return "client_cancelled"
        if gated:
            return self._gate(call_id, tool, args, deadline, call)
        return ""

    def _acquire_desktop(self, deadline: float, call: _Call) -> str:
        return self._acquire_lock(self._desktop_lock, deadline, call)

    @staticmethod
    def _acquire_lock(lock: threading.Lock, deadline: float, call: _Call) -> str:
        while not lock.acquire(timeout=LOCK_POLL_S):
            if call.cancelled.is_set():
                return "client_cancelled"
            if time.monotonic() >= deadline:
                return "timeout"
        return ""

    def _clipboard_excluded(self) -> bool:
        if self.test_mode:
            flag = self.env.get(ENV_TEST_CLIPBOARD_EXCLUDED)
            if flag in ("0", "1"):
                return flag == "1"
        try:
            from hotkey_agent import context

            return context.clipboard_is_excluded()
        except Exception as e:
            log.warning("clipboard exclusion check failed (%s); treating as excluded", type(e).__name__)
            return True

    @staticmethod
    def _shell_target(tool: str, args: dict) -> str | None:
        if tool not in SHELL_GUARDED_TOOLS:
            return None
        try:
            return shell_guard.shell_target(tool, args)
        except Exception as e:  # fail closed
            log.info("shell guard failed (%s)", type(e).__name__)
            return "?"

    def _deny(self, name: str, reason: str, stage: str) -> dict:
        log.info("tools/call %s denied (%s): %s", name, stage, reason)
        return text_result(deny_text(name, reason), True)

    def _tools_call(self, rid: Any, params: dict, call: _Call | None = None) -> dict:
        started = time.monotonic()
        call = call or _Call()
        end = started + CALL_BUDGET           # claude gives up a little after this
        ipc_deadline = end - MIN_FORWARD_TIMEOUT  # waits must leave time for the upstream call
        name = params.get("name")
        args = params.get("arguments")
        if args is None:
            args = {}
        if not isinstance(name, str) or not name:
            return text_result(tr("proxy.invalid_args", tool="?"), True)
        if not isinstance(args, dict):
            return text_result(tr("proxy.invalid_args", tool=name), True)
        if name == ASK_USER:
            return self._ask_user(args, ipc_deadline, call)
        if name not in self.allowed:
            log.info("tools/call %s denied: not allowed", name)
            return text_result(deny_text(name, "not_allowed"), True)
        if self.degraded:
            return text_result(deny_text(name, "ipc"), True)

        call_id = uuid.uuid4().hex
        gated = name in tool_policy.PAUSE_TOOLS
        if gated:
            reason = self._gate(call_id, name, args, ipc_deadline, call)
            if reason:
                return self._deny(name, reason, "gate")
        if name in CDP_TOOL_NAMES:
            return self._cdp_tools_call(call_id, name, args, started, ipc_deadline, call, gated)
        confirmed = False
        if tool_policy.is_destructive_call(name, args):
            reason = self._confirm(call_id, name, args, confirm_summary(name, args), ipc_deadline, call, gated)
            if reason:
                return self._deny(name, reason, "confirm")
            confirmed = True

        fwd_args = sanitize_args(name, args, self.vision)
        if is_clipboard_read(name, fwd_args) and self._clipboard_excluded():
            log.info("tools/call Clipboard read blocked: clipboard excluded")
            return text_result(tr("proxy.clipboard_hidden"), False)

        locked = False
        try:
            if name in INPUT_TOOLS:
                reason = self._acquire_desktop(ipc_deadline, call)
                if reason:
                    return self._deny(name, reason, "lock")
                locked = True
                # Checked under the lock right before forwarding: no other input call can move the focus
                # in between. Typing a line into a shell == running a command -> ask first.
                target = None if confirmed else self._shell_target(name, args)
                if target is not None:
                    self._desktop_lock.release()
                    locked = False
                    log.info("tools/call %s types into a shell window; asking for confirmation", name)
                    reason = self._confirm(call_id, name, args, shell_confirm_summary(name, args, target),
                                           ipc_deadline, call, gated)
                    if reason:
                        return self._deny(name, reason, "shell confirm")
                    reason = self._acquire_desktop(ipc_deadline, call)
                    if reason:
                        return self._deny(name, reason, "lock")
                    locked = True
            if call.cancelled.is_set():
                return self._deny(name, "client_cancelled", "before forward")
            left = end - time.monotonic()
            if left < MIN_FORWARD_TIMEOUT:
                return self._deny(name, "timeout", "budget")  # never forward after claude gave up

            chunks = plan_chunks(name, fwd_args) if gated else None
            if chunks:
                result, ok = self._forward_chunks(name, params, chunks, end, call, call_id)
            else:
                fwd_params = dict(params)
                fwd_params["arguments"] = fwd_args
                result, ok, _why = self._forward_call(name, fwd_params, left, call, call_id if gated else None)
        finally:
            if locked:
                self._desktop_lock.release()
        self._report_done(call_id, name, fwd_args, ok, started)
        return result

    def _report_done(self, call_id: str, name: str, args: dict, ok: bool, started: float) -> None:
        duration_ms = int((time.monotonic() - started) * 1000)
        log.info("tools/call %s ok=%s ms=%d", name, ok, duration_ms)
        done = {"call_id": call_id, "tool": name, "args": args, "ok": ok, "duration_ms": duration_ms,
                "summary": describe(name, args)}
        threading.Thread(target=self._ipc, args=("tool_done",), kwargs=done, name="tool-done",
                         daemon=True).start()

    # ---- CDP tools (served locally, never forwarded) --------------------------------------------------

    def _cdp_tools_call(self, call_id: str, name: str, args: dict, started: float, deadline: float,
                        call: _Call, gated: bool) -> dict:
        """Steps 3-7 for a CDP tool (the allowed check and the gate already passed)."""
        cfg = self.cdp_cfg
        if cfg is None:  # cannot happen: CDP tools are only allowed with a CDP config
            return text_result(deny_text(name, "not_allowed"), True)
        if not cdp_args_valid(name, args):
            return text_result(tr("proxy.invalid_args", tool=name), True)
        password = False
        if name == "BrowserType":
            # Best effort (None = unknown); type_into_selector re-checks atomically with the focus.
            password = cdp.is_password_field(cfg, args["target_id"], args["css_selector"]) is True
        if password or tool_policy.is_destructive_call(name, args):
            summary = password_confirm_summary(args) if password else confirm_summary(name, args)
            reason = self._confirm(call_id, name, args, summary, deadline, call, gated)
            if reason:
                return self._deny(name, reason, "confirm")
        locked = False
        try:
            if gated:  # page-changing calls run one at a time (focus + insert must not interleave)
                reason = self._acquire_lock(self._cdp_lock, deadline, call)
                if reason:
                    return self._deny(name, reason, "lock")
                locked = True
            if call.cancelled.is_set():
                return self._deny(name, "client_cancelled", "before cdp")
            result, ok = self._cdp_execute(cfg, name, args, password)
        finally:
            if locked:
                self._cdp_lock.release()
        # BrowserType: the typed text never reaches tool_done / the audit log (only its length), whether or
        # not the pre-check knew it was a password field (the in-step check may refuse one it missed).
        self._report_done(call_id, name, redact_password_args(args) if name == "BrowserType" else args, ok,
                          started)
        return result

    @staticmethod
    def _cdp_execute(cfg: SimpleNamespace, name: str, args: dict, allow_password: bool) -> tuple[dict, bool]:
        if name == "BrowserTabs":
            tabs = cdp.list_targets(cfg)
            if not tabs:
                return text_result(t("cdp.result.no_tabs", port=cfg.cdp.port), True), False
            lines = [f"{tab['id']} | {_one_line(tab['title'], 200)} | {_one_line(tab['url'], 500)}"
                     for tab in tabs[:CDP_TABS_MAX]]
            body = cdp.format_as_data(t("cdp.data.tabs"), "\n".join(lines), len(tabs) > CDP_TABS_MAX)
            return text_result(body), True
        if name == "BrowserText":
            limit = args.get("max_chars")
            if isinstance(limit, bool) or not isinstance(limit, int):
                limit = cdp.PAGE_TEXT_DEFAULT
            limit = max(1, min(cdp.PAGE_TEXT_MAX, limit))
            text = cdp.get_page_text(cfg, args["target_id"], limit + 1)
            if not text:
                return text_result(t("cdp.result.text_failed"), True), False
            body = cdp.format_as_data(t("cdp.data.page_text"), text[:limit], len(text) > limit)
            return text_result(body), True
        selector = str(args["css_selector"])
        shown = _one_line(selector, 200)
        if name == "BrowserClick":
            ok = cdp.click_selector(cfg, args["target_id"], selector)
            key = "cdp.result.click_ok" if ok else "cdp.result.click_failed"
        else:
            ok = cdp.type_into_selector(cfg, args["target_id"], selector, str(args["text"]),
                                        allow_password=allow_password)
            key = "cdp.result.type_ok" if ok else "cdp.result.type_failed"
        return text_result(t(key, selector=shown), not ok), ok

    # ---- pause during a forwarded call ------------------------------------------------------------

    def _cancel_grace(self) -> float:
        if self.test_mode:
            with contextlib.suppress(TypeError, ValueError):
                return max(0.0, float(self.env.get(ENV_TEST_CANCEL_GRACE, "")))
        return CANCEL_GRACE_S

    def _probe(self, call_id: str, tool: str, call: _Call, cancel: threading.Event | None = None) -> str:
        """Non-blocking gate: '' while the task runs; 'paused' when the app's gate does not answer within
        PROBE_TIMEOUT (it blocks while paused); otherwise the deny reason (cancelled, killed, ipc...)."""
        if call.cancelled.is_set():
            return "client_cancelled"
        try:
            reply = ipc_request(self.ipc_address, self.ipc_key,
                                {"op": "gate", "call_id": call_id, "tool": tool, "args": {}},
                                PROBE_TIMEOUT, cancel=cancel)
        except IpcCancelled:
            return "client_cancelled" if call.cancelled.is_set() else ""
        except IpcTimeout:
            return "paused"
        except IpcError as e:
            log.warning("IPC gate probe failed: %s", e)
            return "ipc"
        if reply.get("allow") is True:
            return "client_cancelled" if call.cancelled.is_set() else ""
        reason = reply.get("reason")
        return reason if isinstance(reason, str) and reason else "denied"

    def _watch(self, call_id: str, tool: str, call: _Call, done: threading.Event) -> str:
        """Probe the app while `done` is not set; the first reason to stop, or '' when the call ended."""
        if done.wait(WATCH_DELAY_S):
            return ""
        while True:
            reason = self._probe(call_id, tool, call, cancel=done)
            if done.is_set():
                return ""
            if reason:
                return reason
            if done.wait(WATCH_POLL_S):
                return ""

    def _cancel_upstream(self, up: Upstream, call: _Call, reason: str) -> None:
        """Best effort: MCP `notifications/cancelled` for this call's in-flight upstream request."""
        with self._map_lock:
            uid = call.upstream_id
        if uid is None or not up.alive:
            return
        log.info("tools/call interrupted (%s); cancelling it upstream", reason)
        with contextlib.suppress(UpstreamError):
            up.notify("notifications/cancelled", {"requestId": uid, "reason": f"hotkey-agent: {reason}"})

    def _forward_chunks(self, name: str, params: dict, chunks: list[dict], end: float, call: _Call,
                        call_id: str) -> tuple[dict, bool]:
        """Forward a split Type / MultiEdit one chunk at a time with a gate probe before every chunk after
        the first (the first already passed the real gate). Stops at the first problem and says what was
        done. Runs under the desktop lock."""
        texts: list[str] = []
        for i, chunk in enumerate(chunks):
            reason = self._probe(call_id, name, call, cancel=call.cancelled) if i > 0 else ""
            if not reason and call.cancelled.is_set():
                reason = "client_cancelled"
            left = end - time.monotonic()
            if not reason and left < MIN_FORWARD_TIMEOUT:
                reason = "timeout"
            if reason:
                log.info("tools/call %s stopped before part %d/%d (%s)", name, i + 1, len(chunks), reason)
                return text_result(partial_text(name, chunks, i, reason, False), True), False
            fwd_params = dict(params)
            fwd_params["arguments"] = chunk
            result, ok, why = self._forward_call(name, fwd_params, left, call, call_id)
            if why:
                log.info("tools/call %s interrupted in part %d/%d (%s)", name, i + 1, len(chunks), why)
                return text_result(partial_text(name, chunks, i, why, True), True), False
            if not ok:
                if i == 0:
                    return result, False
                msg = partial_text(name, chunks, i, "error", False) + "\n" + text_of_result(result)
                return text_result(msg, True), False
            texts.append(text_of_result(result))
        return text_result("\n".join(x for x in texts if x)), True

    def _forward_call(self, name: str, params: dict, timeout: float, call: _Call,
                      watch_id: str | None = None) -> tuple[dict, bool, str]:
        """Forward one tools/call. With `watch_id` (gated calls) the app is probed while it runs and the
        request is cancelled upstream when the user intervenes. Returns (result, ok, interrupted_reason)."""
        try:
            up = self.ensure_upstream()
        except UpstreamError as e:
            log.error("upstream unavailable for %s: %s", name, e)
            return text_result(t("error.windows_mcp_failed"), True), False, ""

        def remember(uid: int) -> None:
            with self._map_lock:
                call.upstream_id = uid

        box: dict[str, Any] = {}
        done = threading.Event()

        def work() -> None:
            try:
                box["resp"] = up.request("tools/call", params, timeout, on_id=remember)
            except UpstreamError as e:
                box["error"] = e
            finally:
                with self._map_lock:
                    call.upstream_id = None
                done.set()

        why = ""
        if watch_id is None:
            work()
        else:
            threading.Thread(target=work, name="tool-forward", daemon=True).start()
            why = self._watch(watch_id, name, call, done)
            if why:
                if why != "client_cancelled":  # claude's own cancellation was already passed on
                    self._cancel_upstream(up, call, why)
                done.wait(self._cancel_grace())
                if not done.is_set():
                    log.info("tools/call %s: no answer after the upstream cancel; giving up", name)
                    return text_result(tr("proxy.interrupted", why=why_text(why)), True), False, why
        if "error" in box:
            log.error("tools/call %s failed upstream: %s", name, box["error"])
            return text_result(tr("proxy.upstream_crashed"), True), False, why
        result, ok = self._upstream_result(box["resp"])
        if why and not ok:
            return text_result(tr("proxy.interrupted", why=why_text(why)), True), False, why
        return result, ok, ""  # finished despite the intervention: its real result

    @staticmethod
    def _upstream_result(resp: dict) -> tuple[dict, bool]:
        if "error" in resp:
            err = resp.get("error") if isinstance(resp.get("error"), dict) else {}
            message = str(err.get("message") or "")[:500]
            return text_result(tr("proxy.upstream_error", message=message), True), False
        result = resp.get("result")
        if not isinstance(result, dict):
            return text_result(tr("proxy.upstream_error", message="invalid result"), True), False
        return result, result.get("isError") is not True

    def _ask_user(self, args: dict, deadline: float, call: _Call) -> dict:
        question = args.get("question")
        if not isinstance(question, str) or not question.strip():
            return text_result(tr("proxy.invalid_args", tool=ASK_USER), True)
        raw = args.get("options")
        options = [o for o in raw if isinstance(o, str)] if isinstance(raw, list) else []
        allow_text = args.get("allow_text")
        allow_text = allow_text if isinstance(allow_text, bool) else not options
        reply, _err = self._ipc_wait("ask", deadline, call.cancelled, call_id=uuid.uuid4().hex,
                                     question=question, options=options, allow_text=allow_text or not options)
        answer = reply.get("answer") if reply is not None else None
        if not isinstance(answer, str):
            return text_result(tr("proxy.ask.no_answer"), True)
        return text_result(answer, False)

    # ---- main loop -----------------------------------------------------------------------------------

    def serve(self, inp: BinaryIO) -> int:
        try:
            while True:
                line = inp.readline()
                if not line:
                    break
                try:
                    self.handle_line(line)
                except Exception as e:  # one bad message must never stop the proxy
                    log.error("client message dropped (%s)", type(e).__name__)
        except (OSError, ValueError) as e:
            log.warning("stdin failed (%s)", type(e).__name__)
        finally:
            log.info("stdin closed, shutting down")
            self.shutdown()
        return 0


def run(argv: list[str]) -> int:
    del argv  # no options yet; claude passes none
    out = sys.stdout.buffer
    inp = sys.stdin.buffer
    sys.stdout = sys.stderr  # stray prints must never corrupt the protocol stream
    log_cfg = _load_logging_cfg()
    try:
        from hotkey_agent.logging_setup import setup_logging

        setup_logging(log_cfg, console=False, name=f"mcp-proxy-{os.getpid()}")
    except Exception as e:
        print(f"hk-mcp-proxy: logging setup failed ({type(e).__name__})", file=sys.stderr)
    # windows-mcp stderr may echo what the agent typed / read: logged (DEBUG) only with tool-call logging.
    proxy = Proxy(out, log_stderr=log_cfg.enabled and log_cfg.log_tool_calls)
    proxy.configure()
    proxy.start_upstream()
    return proxy.serve(inp)
