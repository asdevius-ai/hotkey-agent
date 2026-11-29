import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import json  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402

import pytest  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from hotkey_agent.config import Config  # noqa: E402
from hotkey_agent.ui import onboarding as ob  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def cfg():
    c = Config()
    c.general.claude_command = [sys.executable]  # an existing file: resolves as is
    return c


def _proc(stdout="", returncode=0):
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr="")


def _patch_run(monkeypatch, fn):
    monkeypatch.setattr(ob.subprocess, "run", fn)


def _raiser(exc):
    def run(*a, **k):
        raise exc
    return run


def test_claude_ok(cfg, monkeypatch):
    calls = []

    def run(argv, **kw):
        calls.append((argv, kw))
        return _proc("2.1.0 (Claude Code)")

    _patch_run(monkeypatch, run)
    r = ob.check_claude(cfg)
    assert r.ok and r.fix == ""
    assert calls[0][0][-1] == "--version"
    assert calls[0][1]["timeout"] == 15
    assert calls[0][1]["creationflags"] == ob.CREATE_NO_WINDOW


def test_claude_missing_exe(cfg, monkeypatch):
    cfg.general.claude_command = ["definitely-not-claude-xyz"]
    _patch_run(monkeypatch, _raiser(AssertionError("must not run")))
    r = ob.check_claude(cfg)
    assert not r.ok and r.fix == ob.FIX_CLAUDE


def test_claude_timeout(cfg, monkeypatch):
    _patch_run(monkeypatch, _raiser(subprocess.TimeoutExpired("x", 15)))
    r = ob.check_claude(cfg)
    assert not r.ok and r.fix == ob.FIX_CLAUDE


def test_login_ok(cfg, monkeypatch):
    out = json.dumps({"loggedIn": True, "authMethod": "claude.ai", "apiKeySource": "none"})
    seen = []
    _patch_run(monkeypatch, lambda argv, **k: seen.append(argv) or _proc(out))
    r = ob.check_login(cfg)
    assert r.ok
    assert seen[0][-2:] == ["auth", "status"]


def test_login_not_logged_in(cfg, monkeypatch):
    _patch_run(monkeypatch, lambda *a, **k: _proc(json.dumps({"loggedIn": False})))
    r = ob.check_login(cfg)
    assert not r.ok and r.fix == ob.FIX_LOGIN


def test_login_garbage_output(cfg, monkeypatch):
    _patch_run(monkeypatch, lambda *a, **k: _proc("oops", 1))
    assert not ob.check_login(cfg).ok


@pytest.mark.parametrize("data", [
    {"loggedIn": True, "authMethod": "api_key"},
    {"loggedIn": True, "authMethod": "claude.ai", "apiKeySource": "ANTHROPIC_API_KEY"},
])
def test_login_api_key_warning(cfg, monkeypatch, data):
    _patch_run(monkeypatch, lambda *a, **k: _proc(json.dumps(data)))
    r = ob.check_login(cfg)
    assert not r.ok and r.fix == ob.FIX_LOGIN


def test_login_timeout(cfg, monkeypatch):
    _patch_run(monkeypatch, _raiser(subprocess.TimeoutExpired("x", 15)))
    assert not ob.check_login(cfg).ok


def test_uv_ok_missing_timeout(cfg, monkeypatch):
    _patch_run(monkeypatch, lambda *a, **k: _proc("uvx 0.5"))
    assert ob.check_uv(cfg).ok
    _patch_run(monkeypatch, _raiser(FileNotFoundError()))
    r = ob.check_uv(cfg)
    assert not r.ok and r.fix == ob.FIX_UV
    _patch_run(monkeypatch, _raiser(subprocess.TimeoutExpired("x", 15)))
    assert not ob.check_uv(cfg).ok


def test_windows_mcp(cfg, monkeypatch):
    seen = []

    def run(argv, **kw):
        seen.append((argv, kw))
        return _proc("usage")

    _patch_run(monkeypatch, run)
    assert ob.check_windows_mcp(cfg).ok
    argv, kw = seen[0]
    assert f"windows-mcp=={cfg.tools.windows_mcp_version}" in argv
    assert "3.14" in argv and argv[-2:] == ["windows-mcp", "--help"]
    assert kw["timeout"] == 180

    _patch_run(monkeypatch, _raiser(subprocess.TimeoutExpired("x", 180)))
    assert not ob.check_windows_mcp(cfg).ok
    _patch_run(monkeypatch, _raiser(FileNotFoundError()))
    assert not ob.check_windows_mcp(cfg).ok
    _patch_run(monkeypatch, lambda *a, **k: _proc("", 1))
    assert not ob.check_windows_mcp(cfg).ok


def test_run_all(cfg, monkeypatch):
    out = json.dumps({"loggedIn": True, "authMethod": "claude.ai"})
    _patch_run(monkeypatch, lambda *a, **k: _proc(out))
    results = ob.run_all(cfg)
    assert len(results) == 4 and all(r.ok for r in results)


def test_dialog_set_results(app, cfg):
    d = ob.OnboardingDialog(cfg)
    fired = []
    d.recheck_requested.connect(lambda: fired.append(1))
    d.recheck_button.click()
    assert fired == [1] and not d.recheck_button.isEnabled()
    d.set_results([
        ob.CheckResult("a", True, "ok", ""),
        ob.CheckResult("b", False, "bad", "claude auth login"),
        ob.CheckResult("c", True, "ok", ""),
        ob.CheckResult("d", True, "ok", ""),
    ])
    assert d.recheck_button.isEnabled()
    rows = d._rows
    assert rows[1]["copy"].isHidden() is False
    assert rows[0]["copy"].isHidden()
    rows[1]["copy"].click()
    assert QGuiApplication.clipboard().text() == "claude auth login"
    assert d.summary_label.text() == ""
    d.set_results([ob.CheckResult(str(i), True, "ok", "") for i in range(4)])
    assert d.summary_label.text() != ""
