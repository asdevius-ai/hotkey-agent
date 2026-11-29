"""Rotating app log plus a separate audit log of commands and tool calls.

Never logs gathered context (clipboard / selection / window text).
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import sys
import time

from hotkey_agent import paths
from hotkey_agent.config import LoggingCfg

DEFAULT_NAME = "hotkey-agent"
AUDIT_LOG = "audit.log"
AUDIT_LOGGER = "hotkey_agent.audit"
MAX_BYTES = 2 * 1024 * 1024
BACKUPS = 5
ARGS_MAX = 300

_FMT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
_state: dict[str, bool] = {"enabled": True, "tool_calls": True}


def _rotating(name: str) -> logging.Handler:
    return logging.handlers.RotatingFileHandler(
        paths.logs_dir() / name, maxBytes=MAX_BYTES, backupCount=BACKUPS, encoding="utf-8"
    )


def _reset(logger: logging.Logger) -> None:
    for h in list(logger.handlers):
        logger.removeHandler(h)
        h.close()


def setup_logging(cfg: LoggingCfg, console: bool = False, name: str = DEFAULT_NAME) -> None:
    """Configure logging for one process.

    The app log is `<name>.log`. The audit log (`audit.log`) is written only by the default GUI
    process; other names (e.g. a helper CLI) get no audit handler. With `cfg.enabled` false no file
    handlers are created at all; only WARNING+ goes to stderr, and only if `console` is set.
    """
    _state["enabled"] = bool(cfg.enabled)
    _state["tool_calls"] = bool(cfg.log_tool_calls)

    root = logging.getLogger("hotkey_agent")
    _reset(root)
    level = logging.INFO if cfg.enabled else logging.WARNING
    root.setLevel(level)
    if cfg.enabled:
        fh = _rotating(f"{name}.log")
        fh.setFormatter(logging.Formatter(_FMT))
        root.addHandler(fh)
    if console:
        ch = logging.StreamHandler(sys.stderr)
        ch.setFormatter(logging.Formatter(_FMT))
        ch.setLevel(level)
        root.addHandler(ch)
    if not root.handlers:
        root.addHandler(logging.NullHandler())

    # The audit logger is a child of "hotkey_agent" but must not leak into the app log.
    audit = logging.getLogger(AUDIT_LOGGER)
    _reset(audit)
    audit.setLevel(logging.INFO)
    audit.propagate = False
    if cfg.enabled and name == DEFAULT_NAME:
        ah = _rotating(AUDIT_LOG)
        ah.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        audit.addHandler(ah)
    else:
        audit.addHandler(logging.NullHandler())


def log_command(task_id: str, text: str, model: str) -> None:
    """Audit-log a command. `text` is the raw typed command only, never the prompt with context."""
    if not _state["enabled"]:
        return
    logging.getLogger(AUDIT_LOGGER).info(
        "command task=%s model=%s text=%s", task_id, model, json.dumps(text, ensure_ascii=False)
    )


def log_tool_call(task_id: str, tool: str, args: dict, ok: bool | None, duration_ms: int | None) -> None:
    if not (_state["enabled"] and _state["tool_calls"]):
        return
    try:
        args_s = json.dumps(args, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        args_s = "<unserializable>"
    if len(args_s) > ARGS_MAX:
        args_s = args_s[:ARGS_MAX] + "..."
    status = "pending" if ok is None else ("ok" if ok else "error")
    dur = "-" if duration_ms is None else str(int(duration_ms))
    logging.getLogger(AUDIT_LOGGER).info(
        "tool task=%s tool=%s status=%s ms=%s args=%s", task_id, tool, status, dur, args_s
    )


def purge_old_logs(days: int) -> int:
    cutoff = time.time() - days * 86400
    removed = 0
    for p in paths.logs_dir().glob("*.log*"):
        try:
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink()
                removed += 1
        except OSError:
            continue
    return removed
