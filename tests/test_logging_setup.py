import logging
import os
import time

import pytest

from hotkey_agent import logging_setup as ls
from hotkey_agent import paths
from hotkey_agent.config import LoggingCfg


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOTKEY_AGENT_HOME", str(tmp_path / "home"))
    yield
    for name in ("hotkey_agent", ls.AUDIT_LOGGER):
        lg = logging.getLogger(name)
        for h in list(lg.handlers):
            lg.removeHandler(h)
            h.close()


def _flush():
    for name in ("hotkey_agent", ls.AUDIT_LOGGER):
        for h in logging.getLogger(name).handlers:
            h.flush()


def _read(name):
    _flush()
    p = paths.logs_dir() / name
    return p.read_text(encoding="utf-8") if p.exists() else ""


def test_app_log_written_with_rotation_settings():
    ls.setup_logging(LoggingCfg())
    logging.getLogger("hotkey_agent.x").info("hello")
    assert "hello" in _read("hotkey-agent.log")
    h = next(h for h in logging.getLogger("hotkey_agent").handlers if hasattr(h, "maxBytes"))
    assert h.maxBytes == 2 * 1024 * 1024 and h.backupCount == 5


def test_command_and_tool_logged_to_audit():
    ls.setup_logging(LoggingCfg())
    ls.log_command("t1", "відкрий блокнот", "haiku")
    ls.log_tool_call("t1", "Click", {"x": 1}, True, 42)
    ls.log_tool_call("t1", "Type", {"text": "a"}, None, None)
    audit = _read("audit.log")
    assert "відкрий блокнот" in audit and "tool=Click status=ok ms=42" in audit
    assert "status=pending" in audit
    assert "відкрий блокнот" not in _read("hotkey-agent.log")


def test_args_truncated():
    ls.setup_logging(LoggingCfg())
    ls.log_tool_call("t", "Type", {"text": "x" * 1000}, True, 1)
    line = _read("audit.log").splitlines()[-1]
    assert "x" * 400 not in line and line.endswith("...")


def test_disabled_creates_no_files(capsys):
    ls.setup_logging(LoggingCfg(enabled=False))
    log = logging.getLogger("hotkey_agent.y")
    log.info("quiet-info")
    log.warning("loud-warning")
    ls.log_command("t", "secret cmd", "haiku")
    ls.log_tool_call("t", "Click", {}, True, 1)
    assert not any(isinstance(h, logging.FileHandler) for h in logging.getLogger("hotkey_agent").handlers)
    assert not list(paths.logs_dir().glob("*.log*"))
    assert capsys.readouterr().err == ""


def test_disabled_with_console_warns_on_stderr_only(capsys):
    ls.setup_logging(LoggingCfg(enabled=False), console=True)
    log = logging.getLogger("hotkey_agent.y")
    log.info("quiet-info")
    log.warning("loud-warning")
    err = capsys.readouterr().err
    assert "loud-warning" in err and "quiet-info" not in err
    assert not list(paths.logs_dir().glob("*.log*"))


def test_custom_name_uses_own_log_and_no_audit():
    ls.setup_logging(LoggingCfg(), name="hotkey-agent-cli")
    logging.getLogger("hotkey_agent.x").info("from-cli")
    ls.log_command("t", "cmd-from-cli", "haiku")
    assert "from-cli" in _read("hotkey-agent-cli.log")
    assert not (paths.logs_dir() / "audit.log").exists()
    assert not (paths.logs_dir() / "hotkey-agent.log").exists()
    assert not any(isinstance(h, logging.FileHandler) for h in logging.getLogger(ls.AUDIT_LOGGER).handlers)


def test_tool_calls_toggle_keeps_commands():
    ls.setup_logging(LoggingCfg(log_tool_calls=False))
    ls.log_command("t", "cmd1", "haiku")
    ls.log_tool_call("t", "Click", {}, True, 1)
    audit = _read("audit.log")
    assert "cmd1" in audit and "tool=" not in audit


def test_setup_twice_does_not_duplicate_handlers():
    ls.setup_logging(LoggingCfg())
    ls.setup_logging(LoggingCfg())
    assert len(logging.getLogger("hotkey_agent").handlers) == 1
    assert len(logging.getLogger(ls.AUDIT_LOGGER).handlers) == 1


def test_purge_old_logs():
    d = paths.logs_dir()
    old, new, other = d / "a.log", d / "b.log.1", d / "keep.txt"
    for f in (old, new, other):
        f.write_text("x")
    past = time.time() - 30 * 86400
    os.utime(old, (past, past))
    os.utime(other, (past, past))
    assert ls.purge_old_logs(14) == 1
    assert not old.exists() and new.exists() and other.exists()
