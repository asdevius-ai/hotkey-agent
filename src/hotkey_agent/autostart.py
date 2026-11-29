"""Start with Windows: the per-user ``HKCU\\...\\Run`` value, or the elevated scheduled task.

Exactly one mechanism is active at a time (see :func:`sync`):

* autostart on, admin mode off -> Run value ``hotkey-agent`` = ``"<app>" --autostart``;
* autostart on, admin mode on  -> the ``hotkey-agent-admin`` task has a logon trigger, no Run value;
* autostart off                -> no Run value; with admin mode on the task still exists (it is used to
  restart the app elevated without a UAC prompt) but has no logon trigger.

Writing HKCU needs no elevation. Anything that touches the task may show a UAC prompt and block for up to
two minutes, so call :func:`sync` from a worker thread, never from the Qt GUI thread.
"""

from __future__ import annotations

import logging
import subprocess
import sys
import winreg
from pathlib import Path

log = logging.getLogger(__name__)

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "hotkey-agent"
AUTOSTART_FLAG = "--autostart"


def app_command() -> list[str]:
    """argv that starts the GUI: the frozen exe, or ``pythonw -m hotkey_agent`` from source."""
    if getattr(sys, "frozen", False):
        return [sys.executable]
    exe = Path(sys.executable)
    if exe.name.lower() == "python.exe":
        windowed = exe.with_name("pythonw.exe")
        if windowed.is_file():
            exe = windowed
    return [str(exe), "-m", "hotkey_agent"]


def command_line() -> str:
    """The Run value data: properly quoted command line plus ``--autostart``."""
    return subprocess.list2cmdline([*app_command(), AUTOSTART_FLAG])


def read_value() -> str | None:
    """Current Run value data, or None when it does not exist."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_QUERY_VALUE) as key:
            value, _kind = winreg.QueryValueEx(key, VALUE_NAME)
    except FileNotFoundError:
        return None
    return value if isinstance(value, str) else None


def is_enabled() -> bool:
    """True when the Run value exists."""
    try:
        return read_value() is not None
    except OSError as exc:
        log.warning("autostart: cannot read Run key: %s", exc)
        return False


def enable() -> None:
    """Create or refresh the Run value (refreshing keeps it valid after the app moved)."""
    data = command_line()
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, data)
    log.info("autostart: Run value set")


def disable() -> None:
    """Remove the Run value; no error when it is already gone."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, VALUE_NAME)
    except FileNotFoundError:
        return
    log.info("autostart: Run value removed")


def sync(autostart: bool, admin_mode: bool) -> None:
    """Make the system match the two settings, leaving exactly one autostart mechanism active.

    Raises nothing (failures are logged). If the elevated task cannot be created (UAC cancelled),
    autostart falls back to the Run value, so the setting still works: the non-elevated instance can then
    relaunch itself through the task once it exists, or simply run without elevation.
    """
    from hotkey_agent import admin_task  # lazy: admin_task imports this module

    try:
        if admin_mode:
            ok, message = admin_task.ensure(logon_trigger=autostart)
            if not ok:
                log.warning("autostart: admin task not ready: %s", message)
            if autostart and not ok:
                enable()
            else:
                disable()
        else:
            if admin_task.task_exists():
                ok, message = admin_task.delete()
                if not ok:
                    log.warning("autostart: admin task not removed: %s", message)
            if autostart:
                enable()
            else:
                disable()
    except OSError as exc:
        log.warning("autostart: sync failed: %s", exc)
