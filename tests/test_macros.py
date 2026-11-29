from __future__ import annotations

import pytest

from hotkey_agent import macros
from hotkey_agent.actions import Action
from hotkey_agent.macros import Macro, MacroStore


def call(tool, ok=True, **args):
    return {"tool": tool, "args": args, "ok": ok}


# ---- classify ------------------------------------------------------------------------------

def test_shortcut_to_hotkey():
    kind, acts = macros.classify([call("Shortcut", shortcut="ctrl+shift+esc")])
    assert kind == "replay"
    assert [(a.kind, a.value) for a in acts] == [("hotkey", "ctrl+shift+esc")]


@pytest.mark.parametrize("raw,expected", [
    ("Ctrl + Shift + Esc", "ctrl+shift+esc"),
    ("WIN+D", "win+d"),
    ("alt-f4", "alt+f4"),
    ("ctrl c", "ctrl+c"),
])
def test_shortcut_normalization(raw, expected):
    assert macros.classify([call("Shortcut", shortcut=raw)]) == ("replay", [Action("hotkey", expected)])


@pytest.mark.parametrize("raw", ["ctrl+foo", "", "ctrl++", None])
def test_shortcut_unparsable_is_prompt(raw):
    assert macros.classify([call("Shortcut", shortcut=raw)]) == ("prompt", [])


def test_powershell_url():
    kind, acts = macros.classify([call("PowerShell", command="Start-Process https://example.com/a?b=1")])
    assert (kind, acts) == ("replay", [Action("url", "https://example.com/a?b=1")])
    _, acts = macros.classify([call("PowerShell", command='start "http://example.com"')])
    assert acts == [Action("url", "http://example.com")]


def test_powershell_start_name_is_launch():
    assert macros.classify([call("PowerShell", command="Start-Process notepad")]) == (
        "replay", [Action("launch", "notepad")])
    _, acts = macros.classify([call("PowerShell", command="Start-Process 'C:\\Program Files\\x\\x.exe'")])
    assert acts == [Action("launch", "C:\\Program Files\\x\\x.exe")]


@pytest.mark.parametrize("cmd", [
    "Get-Process | Stop-Process",
    "Start-Process notepad -ArgumentList foo",
    "Start-Process notepad; Remove-Item x",
])
def test_powershell_other_is_powershell(cmd):
    assert macros.classify([call("PowerShell", command=cmd)]) == ("replay", [Action("powershell", cmd)])


def test_powershell_empty_is_prompt():
    assert macros.classify([call("PowerShell", command="  ")]) == ("prompt", [])


def test_app_launch():
    assert macros.classify([call("App", mode="launch", name="Notepad")]) == (
        "replay", [Action("launch", "Notepad")])


@pytest.mark.parametrize("c", [
    call("Click", loc=[1, 2]), call("Type", text="x"), call("Scroll"), call("Move"),
    call("MultiSelect"), call("MultiEdit"), call("App", mode="switch", name="x"),
    call("App", mode="resize", name="x"), call("App", mode="launch_executable", executable="x"),
    call("Clipboard", mode="set", text="x"), call("Process", mode="kill", name="x"),
    call("FileSystem", mode="read", path="x"), call("Registry", mode="get"),
    call("Screenshot"), call("AskUser", question="?"), call("Whatever"),
])
def test_unreliable_is_prompt(c):
    good = call("Shortcut", shortcut="win+d")
    assert macros.classify([good, c]) == ("prompt", [])


def test_trailing_observations_ignored():
    calls = [
        call("Shortcut", shortcut="win+d"),
        call("Snapshot"), call("WaitFor", condition="x"), call("DisplayInventory"),
        call("Clipboard", mode="get"), call("Process", mode="list"),
    ]
    assert macros.classify(calls) == ("replay", [Action("hotkey", "win+d")])


@pytest.mark.parametrize("obs", [
    call("Snapshot"), call("WaitFor", condition="x"), call("DisplayInventory"),
    call("Clipboard", mode="get"), call("Process", mode="list"),
])
def test_observation_followed_by_action_is_prompt(obs):
    assert macros.classify([obs, call("Shortcut", shortcut="win+d")]) == ("prompt", [])
    assert macros.classify([call("Shortcut", shortcut="ctrl+c"), obs, call("App", mode="launch", name="x")]) == (
        "prompt", [])


def test_failed_observation_does_not_taint():
    calls = [call("Snapshot", ok=False), call("Shortcut", shortcut="win+d")]
    assert macros.classify(calls) == ("replay", [Action("hotkey", "win+d")])


def test_failed_calls_ignored():
    calls = [call("Click", ok=False, loc=[1, 1]), call("Shortcut", shortcut="nonsense", ok=False),
             call("Shortcut", shortcut="win+d", ok=None)]
    assert macros.classify(calls) == ("replay", [Action("hotkey", "win+d")])


def test_wait_becomes_action_and_is_capped():
    kind, acts = macros.classify([call("App", mode="launch", name="x"), call("Wait", duration=100),
                                  call("Shortcut", shortcut="ctrl+n")])
    assert kind == "replay"
    assert acts == [Action("launch", "x"), Action("wait", 30.0), Action("hotkey", "ctrl+n")]


def test_launch_then_hotkey_gets_wait():
    _, acts = macros.classify([call("App", mode="launch", name="x"), call("Shortcut", shortcut="ctrl+n")])
    assert acts == [Action("launch", "x"), Action("wait", 0.5), Action("hotkey", "ctrl+n")]


def test_no_reliable_actions_is_prompt():
    assert macros.classify([]) == ("prompt", [])
    assert macros.classify([call("Snapshot"), call("Wait", duration=2)]) == ("prompt", [])
    assert macros.classify([call("Shortcut", shortcut="win+d", ok=False)]) == ("prompt", [])


# ---- describe ------------------------------------------------------------------------------

def test_describe_actions():
    lines = macros.describe_actions([
        Action("hotkey", "win+d"), Action("launch", "notepad"), Action("url", "https://a.b"),
        Action("powershell", "Get-Date\nRemove-Item x"), Action("wait", 0.5),
    ])
    assert len(lines) == 5
    assert "win+d" in lines[0] and "notepad" in lines[1] and "https://a.b" in lines[2]
    assert "PowerShell" in lines[3] and "Remove-Item x" in lines[3] and "Get-Date" in lines[3]
    assert "0.5" in lines[4]


# ---- names / phrases -----------------------------------------------------------------------

def test_validate_name():
    assert macros.validate_name("  Звіт  ") == "Звіт"
    for bad in ["", "   ", "a" * 61, "a\nb", "a\x00b"]:
        with pytest.raises(ValueError):
            macros.validate_name(bad)
    assert macros.validate_name("a" * 60) == "a" * 60


@pytest.mark.parametrize("text,expected", [
    ("запам'ятай як Ранок", "Ранок"),
    ("Запам\u2019ятай як Ранок", "Ранок"),
    ("запам\u02bcятай як Мій звіт", "Мій звіт"),
    ("запамятай як ранок", "ранок"),
    ("збережи як макрос Вечір", "Вечір"),
    ("запам'ятай як «Ранок»", "Ранок"),
    ("відкрий блокнот", None),
    ("запам'ятай як", None),
    ("запам'ятай як " + "я" * 70, None),
    ("запам'ятай як звати мого кота: Мурчик", None),
    ("запам'ятай як " + "я" * 41, None),
    ("запам'ятай як " + "я" * 40, "я" * 40),
    ("запам'ятай як раз два три чотири п'ять", "раз два три чотири п'ять"),
    ("запам'ятай як раз два три чотири п'ять шість", None),
    ("запам'ятай як мій номер: 5", None),
])
def test_parse_remember_command(text, expected):
    assert macros.parse_remember_command(text) == expected


# ---- store ---------------------------------------------------------------------------------

def mk(name="Ранок", kind="replay", acts=None, command="відкрий блокнот"):
    if acts is None:
        acts = [Action("launch", "notepad"), Action("wait", 0.5), Action("hotkey", "ctrl+n")]
    return Macro(name=name, kind=kind, command=command, actions=acts, created="2026-01-01T10:00:00")


def test_store_empty(tmp_path):
    s = MacroStore(tmp_path / "m.toml")
    assert s.list() == []
    assert s.get("x") is None
    assert s.delete("x") is False


def test_store_crud_and_roundtrip(tmp_path):
    p = tmp_path / "m.toml"
    s = MacroStore(p)
    s.save(mk("Ярик"))
    s.save(mk("Артем", kind="prompt", acts=[]))
    assert [m.name for m in s.list()] == ["Артем", "Ярик"]
    s2 = MacroStore(p)
    m = s2.get("ярик")
    assert m is not None and m.name == "Ярик"
    assert m.actions == [Action("launch", "notepad"), Action("wait", 0.5), Action("hotkey", "ctrl+n")]
    assert m.command == "відкрий блокнот" and m.created == "2026-01-01T10:00:00" and m.uses == 0
    s2.save(mk("ЯРИК", command="інше"))
    assert len(s2.list()) == 2 and s2.get("Ярик").command == "інше"
    s2.record_use("артем")
    s2.record_use("артем")
    assert s2.get("Артем").uses == 2
    s2.record_use("нема")
    assert s2.delete("АРТЕМ") is True
    assert [m.name for m in s2.list()] == ["ЯРИК"]
    assert not list(tmp_path.glob("*.tmp"))


def test_store_dict_launch_value(tmp_path):
    s = MacroStore(tmp_path / "m.toml")
    s.save(mk("x", acts=[Action("launch", {"target": "a.exe", "args": ["-b"]})]))
    assert s.get("x").actions[0].value == {"target": "a.exe", "args": ["-b"]}


def test_store_corrupt_file(tmp_path):
    p = tmp_path / "m.toml"
    p.write_text("[[macro]\nname = ", encoding="utf-8")
    s = MacroStore(p)
    assert s.list() == []
    assert not p.exists()
    assert len(list(tmp_path.glob("m.toml.bad-*"))) == 1
    s.save(mk("новий"))
    assert [m.name for m in s.list()] == ["новий"]


def test_store_bad_entry_treated_as_corrupt(tmp_path):
    p = tmp_path / "m.toml"
    p.write_text('[[macro]]\nname = "a"\nkind = "weird"\n', encoding="utf-8")
    assert MacroStore(p).list() == []
    assert list(tmp_path.glob("m.toml.bad-*"))


def test_store_rename(tmp_path):
    s = MacroStore(tmp_path / "m.toml")
    s.save(mk("Один"))
    s.save(mk("Два"))
    s.rename("один", "Три")
    assert s.get("Один") is None and s.get("Три") is not None
    with pytest.raises(ValueError):
        s.rename("Три", "два")
    with pytest.raises(ValueError):
        s.rename("Три", "  ")
    with pytest.raises(ValueError):
        s.rename("нема", "Чотири")
    s.rename("Три", "ТРИ")  # case-only change of the same macro is allowed
    assert s.get("три").name == "ТРИ"


def test_store_save_invalid_name(tmp_path):
    with pytest.raises(ValueError):
        MacroStore(tmp_path / "m.toml").save(mk(" "))


def test_default_path(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    s = MacroStore()
    assert s.path.name == "macros.toml" and str(s.path).startswith(str(tmp_path))


@pytest.mark.parametrize("text", [
    "Ранок", "ранок", "  РАНОК  ", "макрос ранок", "Запусти макрос Ранок", "виконай макрос   ранок",
    "запусти макрос ранок!",
])
def test_find_by_invocation(tmp_path, text):
    s = MacroStore(tmp_path / "m.toml")
    s.save(mk("Ранок"))
    m = s.find_by_invocation(text)
    assert m is not None and m.name == "Ранок"


@pytest.mark.parametrize("text", ["", "ранок вечір", "запусти ранок", "макрос", "макрос інший"])
def test_find_by_invocation_miss(tmp_path, text):
    s = MacroStore(tmp_path / "m.toml")
    s.save(mk("Ранок"))
    assert s.find_by_invocation(text) is None


# ---- replay --------------------------------------------------------------------------------

def test_replay_success_runs_in_order():
    seen = []

    def fake(a):
        seen.append(a)
        return True, ""

    m = mk()
    r = macros.replay(m, fake)
    assert r.ok is True and "Ранок" in r.message and r.steps_done == 3 and r.stopped is False
    assert seen == m.actions


def test_replay_stops_at_first_failure():
    seen = []

    def fake(a):
        seen.append(a.kind)
        return (a.kind != "wait"), "boom"

    r = macros.replay(mk(), fake)
    assert (r.ok, r.message, r.steps_done, r.stopped) == (False, "boom", 1, False)
    assert seen == ["launch", "wait"]


def test_replay_first_step_failure_has_zero_steps_done():
    r = macros.replay(mk(), lambda a: (False, "no"))
    assert (r.ok, r.steps_done) == (False, 0)


def test_replay_exception_is_failure():
    def fake(a):
        raise RuntimeError("x")

    r = macros.replay(mk(), fake)
    assert r.ok is False and r.steps_done == 1 and r.message  # a raising step may have had effects


def test_replay_prompt_executes_nothing():
    def fake(a):
        raise AssertionError("must not run")

    r = macros.replay(mk(kind="prompt", acts=[Action("hotkey", "win+d")]), fake)
    assert r.ok is False and r.steps_done == 0 and r.message != "prompt" and r.message


def test_replay_should_stop_checked_before_each_step():
    seen = []
    stop = {"now": False}

    def fake(a):
        seen.append(a.kind)
        if a.kind == "wait":
            stop["now"] = True
        return True, ""

    r = macros.replay(mk(), fake, should_stop=lambda: stop["now"])
    assert seen == ["launch", "wait"]
    assert (r.ok, r.steps_done, r.stopped) == (False, 2, True)
    assert r.message == macros.t("error.killed")


def test_replay_stopped_before_first_step():
    r = macros.replay(mk(), lambda a: pytest.fail("must not run"), should_stop=lambda: True)
    assert (r.ok, r.steps_done, r.stopped) == (False, 0, True)


def test_store_read_failure_does_not_overwrite(tmp_path, monkeypatch):
    p = tmp_path / "m.toml"
    s = MacroStore(p)
    s.save(mk("Один"))
    original = p.read_bytes()

    def boom(self):
        raise PermissionError("locked")

    monkeypatch.setattr(type(p), "read_bytes", boom)
    assert s.list() == [] and s.get("Один") is None
    with pytest.raises(OSError):
        s.save(mk("Два"))
    with pytest.raises(OSError):
        s.delete("Один")
    with pytest.raises(OSError):
        s.record_use("Один")
    with pytest.raises(OSError):
        s.rename("Один", "Три")
    monkeypatch.undo()
    assert p.read_bytes() == original
    assert [m.name for m in s.list()] == ["Один"]
