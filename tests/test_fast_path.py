from __future__ import annotations

from pathlib import Path

import pytest

from hotkey_agent import fast_path, paths
from hotkey_agent.fast_path import FastPath


@pytest.fixture(autouse=True)
def known_apps(monkeypatch):
    known = {"блокнот", "калькулятор", "chrome", "telegram"}
    monkeypatch.setattr(fast_path, "can_launch", lambda name: name.casefold() in known)


@pytest.fixture
def fp(tmp_path):
    return FastPath(tmp_path / "fast_path.toml")  # file does not exist: builtin only


def kv(m):
    return [(a.kind, a.value) for a in m.actions]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("гучніше", [("volume", {"op": "up"})]),
        ("Зроби гучніше, будь ласка", [("volume", {"op": "up"})]),
        ("голосніше", [("volume", {"op": "up"})]),
        ("тихіше!", [("volume", {"op": "down"})]),
        ("  тихіше   будь ласка ", [("volume", {"op": "down"})]),
        ("гучність 30", [("volume", {"op": "set", "percent": 30})]),
        ("звук на 30%", [("volume", {"op": "set", "percent": 30})]),
        ("Гучність на 45 відсотків", [("volume", {"op": "set", "percent": 45})]),
        ("гучність 250", [("volume", {"op": "set", "percent": 100})]),
        ("вимкни звук", [("volume", {"op": "mute"})]),
        ("без звуку", [("volume", {"op": "mute"})]),
        ("увімкни звук", [("volume", {"op": "unmute"})]),
        ("пауза", [("media", "play_pause")]),
        ("прибав звук", [("volume", {"op": "up"})]),
        ("прибав гучність", [("volume", {"op": "up"})]),
        ("убав звук", [("volume", {"op": "down"})]),
        ("відкрий www.example.org", [("url", "https://www.example.org")]),
        ("відкрий example.ua/path?a=1", [("url", "https://example.ua/path?a=1")]),
        ("play", [("media", "play_pause")]),
        ("наступний трек", [("media", "next")]),
        ("попередній трек", [("media", "prev")]),
        ("згорни все", [("window", "minimize_all")]),
        ("покажи робочий стіл", [("window", "minimize_all")]),
        ("вікно ліворуч", [("window", "snap_left")]),
        ("вікно праворуч", [("window", "snap_right")]),
        ("розгорни вікно", [("window", "maximize")]),
        ("відкрий блокнот", [("launch", "блокнот")]),
        ("Запусти Chrome, будь ласка", [("launch", "Chrome")]),
        ("відкрий github.com", [("url", "https://github.com")]),
        ("відкрий YouTube.com", [("url", "https://YouTube.com")]),
        ("відкрий https://example.com/A?b=1", [("url", "https://example.com/A?b=1")]),
    ],
)
def test_builtin_rules(fp, text, expected):
    m = fp.match(text)
    assert m is not None, text
    assert kv(m) == expected
    assert m.reply


@pytest.mark.parametrize(
    "text",
    [
        "відкрий блокнот і напиши привіт",
        "відкрий блокнот, потім калькулятор",
        "відкрий github.com і знайди щось",
        "відкрий невідомуапку",  # unknown -> LLM
        "відкрий calc.exe",  # file name, not a domain, and not a known alias here
        "гучніше і відкрий блокнот",
        "продовжи",
        "продовжити відтворення",
        "стоп",
        "stop",
        "відкрий readme.md",
        "відкрий report.pptx",
        "відкрий notes.csv",
        "відкрий index.html",
        "відкрий data.json",
        "відкрий foo.xyz",
        "напиши листа",
        "",
        "   ",
    ],
)
def test_no_match(fp, text):
    assert fp.match(text) is None


def test_can_launch_uses_real_resolver(monkeypatch):
    monkeypatch.undo()  # drop the autouse stub
    assert fast_path.can_launch("блокнот") is True
    monkeypatch.setattr(fast_path.actions, "resolve_launch_target", lambda name, allow_raw=True: None)
    assert fast_path.can_launch("whatever") is False


def write_rules(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    return path


def test_user_rules_first_and_named_groups(tmp_path):
    p = write_rules(
        tmp_path / "r.toml",
        '''
[[rule]]
name = "Мій гучніше"
pattern = '^гучніше$'
actions = [{ kind = "media", value = "next" }]
reply = "переозначено"

[[rule]]
name = "Пошук"
pattern = '^знайди (?P<q>.+)$'
actions = [{ kind = "url", value = "https://www.google.com/search?q={q}" }]
reply = "Шукаю {q}"

[[rule]]
name = "Блок"
pattern = '^нотатка (?P<what>\\w+)$'
actions = [{ kind = "hotkey", value = "win+n" }, { kind = "launch", value = { target = "notepad", args = ["{what}.txt"] } }]
''',
    )
    fp = FastPath(p)
    assert fp.errors == []
    m = fp.match("Гучніше")
    assert m.rule_name == "Мій гучніше" and kv(m) == [("media", "next")] and m.reply == "переозначено"
    m = fp.match("знайди кіт на дереві")
    assert kv(m) == [("url", "https://www.google.com/search?q=%D0%BA%D1%96%D1%82%20%D0%BD%D0%B0%20%D0%B4%D0%B5%D1%80%D0%B5%D0%B2%D1%96")]
    assert m.reply == "Шукаю кіт на дереві"
    m = fp.match("нотатка план")
    assert kv(m) == [("hotkey", "win+n"), ("launch", {"target": "notepad", "args": ["план.txt"]})]
    assert m.reply == "Блок"
    assert fp.match("тихіше").rule_name == "volume_down"  # builtin still works


def test_invalid_rules_are_skipped_with_errors(tmp_path):
    p = write_rules(
        tmp_path / "r.toml",
        """
[[rule]]
name = "bad regex"
pattern = '^(unclosed'
actions = [{ kind = "media", value = "next" }]

[[rule]]
name = "bad kind"
pattern = '^x$'
actions = [{ kind = "format_disk", value = "c:" }]

[[rule]]
name = "no actions"
pattern = '^y$'

[[rule]]
name = "no pattern"
actions = [{ kind = "media", value = "next" }]

[[rule]]
name = "good"
pattern = '^z$'
actions = [{ kind = "media", value = "stop" }]
""",
    )
    fp = FastPath(p)
    assert len(fp.errors) == 4
    assert fp.match("z").rule_name == "good"
    assert fp.match("x") is None
    assert fp.match("^(unclosed") is None


def test_bad_toml_does_not_crash(tmp_path):
    fp = FastPath(write_rules(tmp_path / "r.toml", "[[rule\nname = "))
    assert len(fp.errors) == 1
    assert fp.match("гучніше") is not None  # builtins unaffected


def test_reload(tmp_path):
    p = tmp_path / "r.toml"
    fp = FastPath(p)
    assert fp.match("мій секрет") is None
    write_rules(p, '[[rule]]\nname = "s"\npattern = "^мій секрет$"\nactions = [{ kind = "media", value = "stop" }]\n')
    fp.reload()
    assert fp.match("МІЙ   секрет").rule_name == "s"
    write_rules(p, "not toml [[")
    fp.reload()
    assert fp.errors and fp.match("мій секрет") is None
    p.unlink()
    fp.reload()
    assert fp.errors == []


def test_ensure_user_rules_file(tmp_path, monkeypatch):
    monkeypatch.setenv(paths.ENV_HOME, str(tmp_path))
    dest = fast_path.ensure_user_rules_file()
    assert dest == tmp_path / "fast_path.toml" and dest.is_file()
    fp = FastPath(dest)
    assert fp.errors == []
    assert fp.match("скріншот").actions[0].value == "win+shift+s"
    assert fp.match("відкрий калькулятор").actions[0].value == "calc.exe"
    assert fp.match("мій ip").actions[0].kind == "powershell"
    assert fp.match("загугли кіт").actions[0].kind == "url"
    assert fp.match("знайди файл звіт.docx у документах і відкрий його") is None
    assert fp.match("знайди кіт") is None
    dest.write_text("# mine\n", encoding="utf-8")
    assert fast_path.ensure_user_rules_file().read_text(encoding="utf-8") == "# mine\n"


def test_user_rules_reject_multi_intent_unless_allowed(tmp_path):
    p = write_rules(
        tmp_path / "r.toml",
        """
[[rule]]
name = "strict"
pattern = '^загугли (?P<q>.+)$'
actions = [{ kind = "url", value = "https://g.example/?q={q}" }]

[[rule]]
name = "multi"
pattern = '^зроби (?P<q>.+)$'
actions = [{ kind = "media", value = "next" }]
allow_multi = true
""",
    )
    fp = FastPath(p)
    assert fp.match("загугли кіт").rule_name == "strict"
    assert fp.match("загугли кіт і відкрий блокнот") is None
    assert fp.match("загугли кіт, потім пес") is None
    assert fp.match("зроби це і те").rule_name == "multi"


def _group_rules(tmp_path):
    return FastPath(
        write_rules(
            tmp_path / "r.toml",
            """
[[rule]]
name = "say"
pattern = '^скажи (?P<q>.+)$'
actions = [{ kind = "powershell", value = "Write-Output {q}" }, { kind = "url", value = "https://g.example/?q={q}" }]
reply = "Кажу {q}"
""",
        )
    )


def test_group_values_keep_original_case_and_ps_quoting(tmp_path):
    fp = _group_rules(tmp_path)
    m = fp.match("Скажи Пам'ять Київ")
    assert m.actions[0].value == "Write-Output 'Пам''ять Київ'"
    assert m.actions[1].value == "https://g.example/?q=%D0%9F%D0%B0%D0%BC%27%D1%8F%D1%82%D1%8C%20%D0%9A%D0%B8%D1%97%D0%B2"
    assert m.reply == "Кажу Пам'ять Київ"
    # typographic apostrophes also terminate PowerShell strings: doubled as well
    m = fp.match("скажи пам’ять")
    assert m.actions[0].value == "Write-Output 'пам’’ять'"


def test_ps_group_cannot_inject_code(tmp_path):
    fp = _group_rules(tmp_path)
    m = fp.match("скажи x' ; Remove-Item x")  # multi-intent (';') is refused
    assert m is None
    m = fp.match("скажи x Remove-Item x $(calc) `n")
    assert m.actions[0].value == "Write-Output 'x Remove-Item x $(calc) `n'"
    m = fp.match("скажи a'b")
    assert m.actions[0].value == "Write-Output 'a''b'"
    assert fast_path.ps_quote("; Remove-Item x") == "'; Remove-Item x'"


def test_ps_group_injection_allowed_multi(tmp_path):
    fp = FastPath(
        write_rules(
            tmp_path / "r.toml",
            """
[[rule]]
name = "say"
pattern = '^скажи (?P<q>.+)$'
actions = [{ kind = "powershell", value = "Write-Output {q}" }]
allow_multi = true
""",
        )
    )
    m = fp.match("скажи '; Remove-Item x")
    assert m.actions[0].value == "Write-Output '''; Remove-Item x'"


def test_substitution_is_single_pass(tmp_path):
    fp = _group_rules(tmp_path)
    assert fp.match("скажи {q}").actions[0].value == "Write-Output '{q}'"


def test_long_input_skips_user_rules(tmp_path):
    fp = _group_rules(tmp_path)
    assert fp.match("скажи " + "а" * 100) is not None
    assert fp.match("скажи " + "а" * 600) is None
