"""All filesystem locations of the app (ARCHITECTURE section 3)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

ENV_HOME = "HOTKEY_AGENT_HOME"
APP_DIR_NAME = "hotkey-agent"


def _ensure(p: Path) -> Path:
    p.mkdir(parents=True, exist_ok=True)
    return p


def app_dir() -> Path:
    override = os.environ.get(ENV_HOME)
    if override:
        base = Path(override)
    else:
        appdata = os.environ.get("APPDATA")
        root = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
        base = root / APP_DIR_NAME
    return _ensure(base)


def config_path() -> Path:
    return app_dir() / "config.toml"


def fast_path_rules_path() -> Path:
    return app_dir() / "fast_path.toml"


def macros_path() -> Path:
    return app_dir() / "macros.toml"


def history_db_path() -> Path:
    return app_dir() / "history.sqlite3"


def usage_path() -> Path:
    return app_dir() / "usage.json"


def logs_dir() -> Path:
    return _ensure(app_dir() / "logs")


def workspace_dir() -> Path:
    return _ensure(app_dir() / "workspace")


def runtime_dir() -> Path:
    return _ensure(app_dir() / "run")


def resource_path(name: str) -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if getattr(sys, "frozen", False) and meipass:
        return Path(meipass) / "hotkey_agent" / "resources" / name
    return Path(__file__).resolve().parent / "resources" / name
