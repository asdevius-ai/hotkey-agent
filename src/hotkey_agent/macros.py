"""Macros: classify a recorded tool-call sequence, store macros in TOML, replay them without the LLM.

Contract: ARCHITECTURE.md §11. A macro is either "replay" (a list of local `Action`s that can be run
by `actions.execute` without Claude) or "prompt" (the original command is simply sent to Claude again).
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import threading
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import tomli_w

from hotkey_agent import actions, paths
from hotkey_agent.actions import Action
from hotkey_agent.i18n import t

log = logging.getLogger(__name__)

MacroKind = Literal["replay", "prompt"]
MAX_NAME_LEN = 60
MAX_REMEMBER_NAME_LEN = 40
MAX_REMEMBER_NAME_WORDS = 5
MAX_WAIT_S = 30.0
LAUNCH_SETTLE_S = 0.5

# Tools that only observe state: they are dropped from the recording without making it unreliable.
# But a later action may depend on what was observed, so an observation followed by an action makes the
# macro a "prompt" macro (see classify). Observed data (clipboard, snapshots) is never stored.
_OBSERVATION_TOOLS = frozenset({"Snapshot", "WaitFor", "DisplayInventory"})


@dataclass
class Macro:
    name: str
    kind: MacroKind
    command: str
    actions: list[Action] = field(default_factory=list)
    created: str = ""
    uses: int = 0


# ----------------------------------------------------------------------------------------------
# Name / phrase helpers
# ----------------------------------------------------------------------------------------------

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_APOS = "'’ʼ`"


def validate_name(name: str) -> str:
    """Strip and validate a macro name (1..60 chars, no control characters)."""
    if not isinstance(name, str):
        raise ValueError("name must be a string")
    cleaned = name.strip()
    if not cleaned:
        raise ValueError("empty macro name")
    if len(cleaned) > MAX_NAME_LEN:
        raise ValueError(f"macro name longer than {MAX_NAME_LEN} characters")
    if _CONTROL_RE.search(cleaned):
        raise ValueError("macro name contains control characters")
    return cleaned


def _norm(text: str) -> str:
    return " ".join(text.casefold().split())


_REMEMBER_RE = re.compile(
    rf"^\s*(?:запам[{_APOS}]?ятай\s+як|збережи\s+як\s+макрос)\s+(.+?)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_QUOTE_CHARS = "\"'«»“”„"


def parse_remember_command(text: str) -> str | None:
    """"запам'ятай як <ім'я>" / "збережи як макрос <ім'я>" -> name, else None."""
    if not isinstance(text, str):
        return None
    m = _REMEMBER_RE.match(text)
    if not m:
        return None
    raw = m.group(1).strip().rstrip(".!").strip().strip(_QUOTE_CHARS).strip()
    # A macro name is short: a long sentence or one with ':' is a normal request ("запам'ятай як звати
    # мого кота: Мурчик") that must go to Claude.
    if len(raw) > MAX_REMEMBER_NAME_LEN or ":" in raw or len(raw.split()) > MAX_REMEMBER_NAME_WORDS:
        return None
    try:
        return validate_name(raw)
    except ValueError:
        return None


_INVOCATION_PREFIXES = ("запусти макрос ", "виконай макрос ", "макрос ")


# ----------------------------------------------------------------------------------------------
# classify
# ----------------------------------------------------------------------------------------------

def _normalize_shortcut(shortcut: Any) -> str | None:
    """windows-mcp shortcut syntax ("Ctrl + Shift+Esc", "win-d") -> actions.parse_hotkey syntax, or None."""
    if not isinstance(shortcut, str) or not shortcut.strip():
        return None
    s = shortcut.strip().casefold()
    candidates = [s]
    if "+" not in s:
        candidates.append("+".join(s.split("-")))
        candidates.append("+".join(s.split()))
    for cand in candidates:
        parts = [p.strip() for p in cand.split("+")]
        if not parts or any(not p for p in parts):
            continue
        spec = "+".join(parts)
        try:
            actions.parse_hotkey(spec)
        except ValueError:
            continue
        return spec
    return None


_START_RE = re.compile(
    r"^\s*(?:start-process|start|saps)\s+(?:-filepath\s+)?(?P<q>['\"]?)(?P<target>[^'\"]+?)(?P=q)\s*$",
    re.IGNORECASE,
)
_UNSAFE_CHARS = set(";|&<>$`(){}\r\n")


def _classify_powershell(command: Any) -> Action | None:
    if not isinstance(command, str) or not command.strip():
        return None
    m = _START_RE.match(command)
    if m and not (_UNSAFE_CHARS & set(command)):
        target = m.group("target").strip()
        quoted = bool(m.group("q"))
        if target and not target.startswith("-"):
            if re.match(r"^https?://\S+$", target, re.IGNORECASE):
                return Action("url", target)
            if quoted or not any(c.isspace() for c in target):
                return Action("launch", target)
    return Action("powershell", command.strip())


def _wait_action(args: dict[str, Any]) -> Action | None:
    raw = args.get("duration", args.get("seconds"))
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        return None
    if seconds <= 0:
        return None
    return Action("wait", min(seconds, MAX_WAIT_S))


_UNRELIABLE = object()


def _classify_call(tool: str, args: dict[str, Any]) -> Action | None | object:
    """Action for a reliable call, None for an ignorable observation, _UNRELIABLE otherwise."""
    if tool in _OBSERVATION_TOOLS:
        return None
    if tool == "Wait":
        return _wait_action(args)
    if tool == "Clipboard":
        return None if str(args.get("mode", "")).casefold() == "get" else _UNRELIABLE
    if tool == "Process":
        return None if str(args.get("mode", "")).casefold() == "list" else _UNRELIABLE
    if tool == "Shortcut":
        spec = _normalize_shortcut(args.get("shortcut"))
        return Action("hotkey", spec) if spec else _UNRELIABLE
    if tool == "PowerShell":
        return _classify_powershell(args.get("command")) or _UNRELIABLE
    if tool == "App":
        name = args.get("name")
        if str(args.get("mode", "")).casefold() == "launch" and isinstance(name, str) and name.strip():
            return Action("launch", name.strip())
        return _UNRELIABLE
    return _UNRELIABLE


def _is_observation(tool: str, args: dict[str, Any]) -> bool:
    mode = str(args.get("mode", "")).casefold()
    return tool in _OBSERVATION_TOOLS or (tool == "Clipboard" and mode == "get") or (
        tool == "Process" and mode == "list"
    )


def classify(tool_calls: list[dict]) -> tuple[MacroKind, list[Action]]:
    """Recorded MCP calls -> ("replay", actions) when every effective step is reliable, else ("prompt", []).

    An observation (Snapshot, WaitFor, Clipboard get, Process list) followed by a later action means that
    action depends on observed data: the macro is "prompt".
    """
    result: list[Action] = []
    observed = False
    for call in tool_calls or []:
        if not isinstance(call, dict) or call.get("ok") is False:
            continue
        tool = str(call.get("tool") or "")
        args = call.get("args")
        args = args if isinstance(args, dict) else {}
        verdict = _classify_call(tool, args)
        if verdict is _UNRELIABLE:
            return "prompt", []
        if isinstance(verdict, Action):
            if observed and verdict.kind != "wait":
                return "prompt", []
            result.append(verdict)
        elif _is_observation(tool, args):
            observed = True
    if not any(a.kind != "wait" for a in result):
        return "prompt", []
    # Apps need time to open: give a launch a short pause before a hotkey that follows immediately.
    spaced: list[Action] = []
    for act in result:
        if act.kind == "hotkey" and spaced and spaced[-1].kind == "launch":
            spaced.append(Action("wait", LAUNCH_SETTLE_S))
        spaced.append(act)
    return "replay", spaced


# ----------------------------------------------------------------------------------------------
# describe
# ----------------------------------------------------------------------------------------------

def _fmt_seconds(value: Any) -> str:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return str(value)
    return str(int(f)) if f == int(f) else f"{f:g}"


def _describe_one(a: Action) -> str:
    v = a.value
    if a.kind == "hotkey":
        return t("macro.step.hotkey", keys=str(v))
    if a.kind == "launch":
        target = v.get("target", "") if isinstance(v, dict) else v
        return t("macro.step.launch", target=str(target))
    if a.kind == "url":
        return t("macro.step.url", url=str(v))
    if a.kind == "powershell":
        return t("macro.step.powershell", script=str(v))
    if a.kind == "wait":
        return t("macro.step.wait", seconds=_fmt_seconds(v))
    if a.kind == "volume":
        detail = ", ".join(f"{k}={x}" for k, x in v.items()) if isinstance(v, dict) else str(v)
        return t("macro.step.volume", detail=detail)
    if a.kind == "media":
        return t("macro.step.media", value=str(v))
    if a.kind == "window":
        return t("macro.step.window", value=str(v))
    return str(a.kind)


def describe_actions(acts: list[Action]) -> list[str]:
    """Human Ukrainian lines for the confirmation dialog (PowerShell shows the full script)."""
    return [_describe_one(a) for a in acts]


# ----------------------------------------------------------------------------------------------
# Store
# ----------------------------------------------------------------------------------------------

def _macro_to_dict(m: Macro) -> dict[str, Any]:
    return {
        "name": m.name,
        "kind": m.kind,
        "command": m.command,
        "created": m.created,
        "uses": int(m.uses),
        "actions": [{"kind": a.kind, "value": a.value} for a in m.actions],
    }


def _macro_from_dict(d: dict[str, Any]) -> Macro:
    kind = d.get("kind")
    if kind not in ("replay", "prompt"):
        raise ValueError(f"bad macro kind: {kind!r}")
    acts = [Action.from_dict(x) for x in d.get("actions") or []]
    return Macro(
        name=validate_name(str(d.get("name", ""))),
        kind=kind,
        command=str(d.get("command", "")),
        actions=acts,
        created=str(d.get("created", "")),
        uses=int(d.get("uses", 0) or 0),
    )


class MacroStore:
    """macros.toml with `[[macro]]` entries. Every call re-reads the file (small, user-edited data)."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path is not None else paths.macros_path()
        self._lock = threading.RLock()

    # -- persistence -------------------------------------------------------------------------
    def _load(self, *, strict: bool = False) -> list[Macro]:
        """Read all macros. A missing file is []; an unreadable one (locked, IO error) is [] with a
        warning, or OSError when `strict` (mutators must never overwrite what they could not read)."""
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return []
        except OSError as exc:
            log.warning("macros: cannot read %s: %s", self.path.name, type(exc).__name__)
            if strict:
                raise
            return []
        try:
            data = tomllib.loads(raw.decode("utf-8"))
            entries = data.get("macro", [])
            if not isinstance(entries, list):
                raise ValueError("'macro' must be an array of tables")
            return [_macro_from_dict(e) for e in entries]
        except (ValueError, TypeError, UnicodeDecodeError) as exc:
            self._quarantine(exc)
            return []

    def _quarantine(self, exc: Exception) -> None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        bad = self.path.with_name(f"{self.path.name}.bad-{stamp}")
        log.warning("macros: %s is corrupt (%s); moved to %s", self.path.name, type(exc).__name__, bad.name)
        with contextlib.suppress(OSError):
            os.replace(self.path, bad)

    def _write(self, items: list[Macro]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = tomli_w.dumps({"macro": [_macro_to_dict(m) for m in items]})
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, self.path)
        finally:
            with contextlib.suppress(OSError):
                tmp.unlink()

    # -- API ---------------------------------------------------------------------------------
    def list(self) -> list[Macro]:
        with self._lock:
            return sorted(self._load(), key=lambda m: m.name.casefold())

    def get(self, name: str) -> Macro | None:
        key = _norm(name or "")
        with self._lock:
            for m in self._load():
                if _norm(m.name) == key:
                    return m
        return None

    def save(self, m: Macro) -> None:
        """Add or overwrite (same name, case-insensitive)."""
        m.name = validate_name(m.name)
        with self._lock:
            items = [x for x in self._load(strict=True) if _norm(x.name) != _norm(m.name)]
            items.append(m)
            self._write(items)

    def rename(self, old: str, new: str) -> None:
        new_name = validate_name(new)
        with self._lock:
            items = self._load(strict=True)
            target = next((x for x in items if _norm(x.name) == _norm(old)), None)
            if target is None:
                raise ValueError(f"macro not found: {old!r}")
            if any(x is not target and _norm(x.name) == _norm(new_name) for x in items):
                raise ValueError(f"macro already exists: {new_name!r}")
            target.name = new_name
            self._write(items)

    def delete(self, name: str) -> bool:
        key = _norm(name or "")
        with self._lock:
            items = self._load(strict=True)
            kept = [x for x in items if _norm(x.name) != key]
            if len(kept) == len(items):
                return False
            self._write(kept)
            return True

    def record_use(self, name: str) -> None:
        key = _norm(name or "")
        with self._lock:
            items = self._load(strict=True)
            for x in items:
                if _norm(x.name) == key:
                    x.uses += 1
                    self._write(items)
                    return

    def find_by_invocation(self, text: str) -> Macro | None:
        """Exact name, or "макрос <name>" / "запусти макрос <name>" / "виконай макрос <name>"."""
        phrase = _norm(text or "").strip(" .!?,;:")
        if not phrase:
            return None
        candidates = [phrase]
        for prefix in _INVOCATION_PREFIXES:
            if phrase.startswith(prefix):
                candidates.append(phrase[len(prefix):].strip())
        with self._lock:
            by_name = {_norm(m.name): m for m in self._load()}
        for cand in candidates:
            if cand in by_name:
                return by_name[cand]
        return None


# ----------------------------------------------------------------------------------------------
# replay
# ----------------------------------------------------------------------------------------------

@dataclass
class ReplayResult:
    ok: bool
    message: str
    steps_done: int  # steps that ran (a step that raised counts: its effect is unknown)
    stopped: bool = False  # should_stop() fired; the caller must NOT fall back to the LLM


def replay(
    m: Macro,
    execute: Callable[[Action], tuple[bool, str]] = actions.execute,
    should_stop: Callable[[], bool] | None = None,
) -> ReplayResult:
    """Run a "replay" macro step by step; stop at the first failure.

    The fallback to the LLM is the caller's decision: it is safe only when `steps_done == 0`; otherwise
    the caller must tell the model which steps were already done. When `stopped` is True (emergency stop)
    the caller must not fall back at all.
    """
    if m.kind != "replay" or not m.actions:
        return ReplayResult(False, t("macro.replay_failed"), 0)
    done = 0
    for act in m.actions:
        if should_stop is not None and should_stop():
            return ReplayResult(False, t("error.killed"), done, stopped=True)
        try:
            ok, msg = execute(act)
        except Exception as exc:  # execute() should never raise, but a macro must not crash the caller
            log.warning("macros: action %s raised %s", act.kind, type(exc).__name__)
            return ReplayResult(False, t("macro.replay_failed"), done + 1)
        if not ok:
            return ReplayResult(False, msg or t("macro.replay_failed"), done)
        done += 1
    return ReplayResult(True, t("macro.replay_done", name=m.name), done)
