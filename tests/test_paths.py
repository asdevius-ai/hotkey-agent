import sys

import pytest

from hotkey_agent import paths


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    monkeypatch.setenv("HOTKEY_AGENT_HOME", str(h))
    return h


def test_env_override_and_creation(home):
    assert not home.exists()
    assert paths.app_dir() == home
    assert home.is_dir()


def test_file_locations(home):
    assert paths.config_path() == home / "config.toml"
    assert paths.fast_path_rules_path() == home / "fast_path.toml"
    assert paths.macros_path() == home / "macros.toml"
    assert paths.history_db_path() == home / "history.sqlite3"
    assert paths.usage_path() == home / "usage.json"


def test_dirs_created_on_demand(home):
    for fn, name in [(paths.logs_dir, "logs"), (paths.workspace_dir, "workspace"), (paths.runtime_dir, "run")]:
        d = fn()
        assert d == home / name
        assert d.is_dir()


def test_default_uses_appdata(tmp_path, monkeypatch):
    monkeypatch.delenv("HOTKEY_AGENT_HOME", raising=False)
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    assert paths.app_dir() == tmp_path / "roaming" / "hotkey-agent"


def test_resource_path_source():
    p = paths.resource_path("x.toml")
    assert p.parent.name == "resources"
    assert p.parent.is_dir()


def test_resource_path_frozen(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert paths.resource_path("a.toml") == tmp_path / "hotkey_agent" / "resources" / "a.toml"
