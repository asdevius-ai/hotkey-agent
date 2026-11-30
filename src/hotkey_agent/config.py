"""Dataclass config with TOML load/save, validation and defaults (ARCHITECTURE section 4)."""

from __future__ import annotations

import contextlib
import copy
import logging
import math
import os
import re
import tempfile
import time
import tomllib
import typing
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any

import tomli_w

from hotkey_agent import paths, tool_policy

log = logging.getLogger(__name__)


@dataclass
class GeneralCfg:
    default_model: str = "haiku"
    autostart: bool = False
    admin_mode: bool = False
    check_updates: bool = True
    claude_command: list[str] = field(default_factory=lambda: ["claude"])
    uvx_command: list[str] = field(default_factory=lambda: ["uvx"])
    language: str = "uk"
    first_run_done: bool = False


@dataclass
class HotkeysCfg:
    show_input: str = "Ctrl+Alt+Space"
    kill_switch: str = "Ctrl+Alt+Esc"


@dataclass
class IslandCfg:
    answer_seconds: float = 5.0
    max_width: int = 420
    max_height: int = 120


@dataclass
class PauseCfg:
    enabled: bool = True
    auto_resume_seconds: float = 4.0


@dataclass
class EdgeFrameCfg:
    enabled: bool = True


@dataclass
class ContextCfg:
    active_window: bool = True
    selected_text: bool = True
    clipboard: bool = True
    max_chars: int = 4000
    selection_copy_fallback: bool = True


@dataclass
class ToolsCfg:
    windows_mcp_version: str = "0.9.0"
    vision_fallback: bool = False
    confirm_destructive: bool = True   # island "Так/Ні" before destructive tool calls (user can turn it off)
    whitelist: list[str] = field(default_factory=lambda: list(tool_policy.DEFAULT_WHITELIST))


@dataclass
class CdpCfg:
    enabled: bool = False
    port: int = 9222


@dataclass
class SessionCfg:
    idle_rotate_minutes: int = 0          # 0 = never rotate an idle process (a warm process answers fastest)
    max_turns_per_process: int = 30
    restart_backoff_max_s: int = 30
    max_context_tokens: int = 150_000     # rotate once the process context grew past this; 0 = never
    warmup: bool = True                   # one hidden warm-up turn after every (re)start


@dataclass
class UsageCfg:
    budget_usd_5h: float = 5.0
    budget_usd_week: float = 50.0


@dataclass
class HistoryCfg:
    enabled: bool = True
    retention_days: int = 90


@dataclass
class LoggingCfg:
    enabled: bool = True
    log_tool_calls: bool = True
    retention_days: int = 14


@dataclass
class Config:
    general: GeneralCfg = field(default_factory=GeneralCfg)
    hotkeys: HotkeysCfg = field(default_factory=HotkeysCfg)
    island: IslandCfg = field(default_factory=IslandCfg)
    pause: PauseCfg = field(default_factory=PauseCfg)
    edge_frame: EdgeFrameCfg = field(default_factory=EdgeFrameCfg)
    context: ContextCfg = field(default_factory=ContextCfg)
    tools: ToolsCfg = field(default_factory=ToolsCfg)
    cdp: CdpCfg = field(default_factory=CdpCfg)
    session: SessionCfg = field(default_factory=SessionCfg)
    usage: UsageCfg = field(default_factory=UsageCfg)
    history: HistoryCfg = field(default_factory=HistoryCfg)
    logging: LoggingCfg = field(default_factory=LoggingCfg)


# (section, key) -> (min, max); None = unbounded. Out-of-range numbers are clamped with a warning.
_RANGES: dict[tuple[str, str], tuple[float | None, float | None]] = {
    ("pause", "auto_resume_seconds"): (1, 30),
    ("island", "answer_seconds"): (1, 60),
    ("island", "max_width"): (240, 1200),
    ("island", "max_height"): (80, 600),
    ("context", "max_chars"): (100, 100000),
    ("cdp", "port"): (1024, 65535),
    ("session", "idle_rotate_minutes"): (0, 1440),
    ("session", "max_context_tokens"): (0, 10_000_000),
    ("session", "max_turns_per_process"): (1, 10000),
    ("session", "restart_backoff_max_s"): (1, 600),
    ("usage", "budget_usd_5h"): (0, None),
    ("usage", "budget_usd_week"): (0, None),
    ("history", "retention_days"): (1, None),
    ("logging", "retention_days"): (1, None),
}

_VERSION_RE = re.compile(r"\d+(\.\d+){1,3}")


def _check(value: Any, default: Any, section: str, key: str) -> Any:
    """Return value if it has the right type for `default`, else the default (with a warning)."""
    where = f"{section}.{key}"
    if isinstance(default, bool):
        ok = isinstance(value, bool)
    elif isinstance(default, int):
        ok = isinstance(value, int) and not isinstance(value, bool)
    elif isinstance(default, float):
        ok = isinstance(value, (int, float)) and not isinstance(value, bool)
        if ok:
            value = float(value)
            ok = math.isfinite(value)
    elif isinstance(default, str):
        ok = isinstance(value, str) and value != ""
        if ok and (section, key) == ("tools", "windows_mcp_version"):
            ok = _VERSION_RE.fullmatch(value) is not None
    elif isinstance(default, list):
        ok = isinstance(value, list) and all(isinstance(x, str) and x for x in value)
        if ok and not value and key.endswith("_command"):
            ok = False
    else:
        ok = False
    if not ok:
        log.warning("config: invalid value for %s, using default", where)
        return copy.deepcopy(default)
    rng = _RANGES.get((section, key))
    if rng is not None:
        lo, hi = rng
        clamped = value
        if lo is not None and clamped < lo:
            clamped = lo
        if hi is not None and clamped > hi:
            clamped = hi
        if clamped != value:
            log.warning("config: %s=%r out of range, clamped to %r", where, value, clamped)
            value = type(default)(clamped)
    return value


def _build_section(cls: type, data: Any, section: str) -> Any:
    obj = cls()
    if not isinstance(data, dict):
        if data is not None:
            log.warning("config: section [%s] is not a table, using defaults", section)
        return obj
    for f in fields(cls):
        if f.name in data:
            setattr(obj, f.name, _check(data[f.name], getattr(obj, f.name), section, f.name))
    return obj


def _from_dict(data: dict[str, Any]) -> Config:
    cfg = Config()
    hints = typing.get_type_hints(Config)
    for f in fields(Config):
        setattr(cfg, f.name, _build_section(hints[f.name], data.get(f.name), f.name))
    return cfg


def _to_dict(cfg: Config) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for f in fields(cfg):
        section = getattr(cfg, f.name)
        out[f.name] = {sf.name: getattr(section, sf.name) for sf in fields(section)}
    return out


def load_config(path: Path | None = None) -> Config:
    p = path or paths.config_path()
    try:
        raw = p.read_bytes()
    except FileNotFoundError:
        return Config()
    except OSError:
        log.warning("config: cannot read %s, using defaults", p.name)
        return Config()
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        bad = p.with_name(f"{p.name}.bad-{time.strftime('%Y%m%d-%H%M%S')}")
        try:
            os.replace(p, bad)
            log.warning("config: corrupt file moved to %s, using defaults", bad.name)
        except OSError:
            log.warning("config: corrupt file could not be moved, using defaults")
        return Config()
    return _from_dict(data)


def save_config(cfg: Config, path: Path | None = None) -> None:
    p = path or paths.config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = tomli_w.dumps(_to_dict(cfg))
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=p.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, p)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def update_config(cfg: Config, section: str, **values: Any) -> Config:
    """Return a copy of cfg with `values` set in `section` (unknown section/key raises KeyError)."""
    if section not in {f.name for f in fields(cfg)}:
        raise KeyError(f"unknown config section: {section}")
    current = getattr(cfg, section)
    unknown = set(values) - {f.name for f in fields(current)}
    if unknown:
        raise KeyError(f"unknown keys for [{section}]: {', '.join(sorted(unknown))}")
    new_cfg = copy.deepcopy(cfg)
    setattr(new_cfg, section, replace(copy.deepcopy(current), **copy.deepcopy(values)))
    return new_cfg
