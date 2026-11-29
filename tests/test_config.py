import logging

import pytest

from hotkey_agent import tool_policy
from hotkey_agent.config import Config, load_config, save_config, update_config


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOTKEY_AGENT_HOME", str(tmp_path / "home"))


def test_defaults_when_missing(tmp_path):
    cfg = load_config(tmp_path / "nope.toml")
    assert cfg == Config()
    assert cfg.tools.whitelist == list(tool_policy.DEFAULT_WHITELIST)
    assert cfg.general.claude_command == ["claude"]


def test_roundtrip(tmp_path):
    p = tmp_path / "c.toml"
    cfg = update_config(Config(), "general", default_model="sonnet", claude_command=["py", "x.py"])
    cfg = update_config(cfg, "tools", whitelist=["Click"])
    save_config(cfg, p)
    assert load_config(p) == cfg
    assert not list(tmp_path.glob("*.tmp"))


def test_default_path_used():
    cfg = update_config(Config(), "cdp", port=9333)
    save_config(cfg)
    assert load_config().cdp.port == 9333


def test_unknown_keys_ignored(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('[general]\ndefault_model = "opus"\nbogus = 1\n[nosuch]\nx = 1\n', encoding="utf-8")
    cfg = load_config(p)
    assert cfg.general.default_model == "opus"


def test_wrong_types_use_default_and_warn(tmp_path, caplog):
    p = tmp_path / "c.toml"
    p.write_text('[pause]\nenabled = "yes"\nauto_resume_seconds = "x"\n[island]\nmax_width = true\n',
                 encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        cfg = load_config(p)
    assert cfg.pause.enabled is True
    assert cfg.pause.auto_resume_seconds == 4.0
    assert cfg.island.max_width == 420
    assert "pause.enabled" in caplog.text


def test_clamping(tmp_path, caplog):
    p = tmp_path / "c.toml"
    p.write_text(
        "[pause]\nauto_resume_seconds = 100\n[island]\nanswer_seconds = 0\n"
        "[history]\nretention_days = 0\n[usage]\nbudget_usd_5h = -3\nbudget_usd_week = 7\n",
        encoding="utf-8",
    )
    with caplog.at_level(logging.WARNING):
        cfg = load_config(p)
    assert cfg.pause.auto_resume_seconds == 30
    assert cfg.island.answer_seconds == 1
    assert cfg.history.retention_days == 1
    assert cfg.usage.budget_usd_5h == 0
    assert cfg.usage.budget_usd_week == 7.0
    assert "clamped" in caplog.text


def test_int_accepted_for_float(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("[pause]\nauto_resume_seconds = 3\n", encoding="utf-8")
    v = load_config(p).pause.auto_resume_seconds
    assert v == 3.0 and isinstance(v, float)


def test_bad_list_items_default(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("[tools]\nwhitelist = [1, 2]\n[general]\nclaude_command = []\n", encoding="utf-8")
    cfg = load_config(p)
    assert cfg.tools.whitelist == list(tool_policy.DEFAULT_WHITELIST)
    assert cfg.general.claude_command == ["claude"]


def test_corrupt_file_renamed(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text("this is [not toml", encoding="utf-8")
    assert load_config(p) == Config()
    assert not p.exists()
    bad = list(tmp_path.glob("config.toml.bad-*"))
    assert len(bad) == 1


def test_update_config_returns_copy():
    cfg = Config()
    new = update_config(cfg, "pause", enabled=False)
    assert new.pause.enabled is False
    assert cfg.pause.enabled is True
    new.tools.whitelist.append("X")
    assert "X" not in cfg.tools.whitelist


def test_update_config_unknown():
    with pytest.raises(KeyError):
        update_config(Config(), "nope", a=1)
    with pytest.raises(KeyError):
        update_config(Config(), "pause", nope=1)


def test_defaults_do_not_share_lists():
    a, b = Config(), Config()
    a.tools.whitelist.append("Z")
    assert "Z" not in b.tools.whitelist
