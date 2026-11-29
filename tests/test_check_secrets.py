import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "check_secrets", Path(__file__).resolve().parent.parent / "scripts" / "check_secrets.py"
)
cs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cs)


def _hits(text: str, words=("someuser",)) -> list[str]:
    return cs.scan_text("t", text, list(words))


def test_detects_tokens_and_personal_data() -> None:
    fake_gh = "gh" + "p_" + "a" * 36
    fake_ant = "sk-" + "ant-" + "b" * 30
    assert any("github token" in h for h in _hits(fake_gh))
    assert any("anthropic key" in h for h in _hits(fake_ant))
    # Fixtures are assembled at runtime so this file itself passes the scan.
    at, users, name = "@", "Users", "john" + "doe"
    assert any("e-mail" in h for h in _hits("mail me: " + name + at + "gmail.com"))
    assert any("personal path" in h for h in _hits("C:\\" + users + "\\" + name + "\\AppData"))
    assert any("personal path" in h for h in _hits("/c/" + users + "/" + name + "/x"))
    assert any("local user" in h for h in _hits("hello SomeUser"))
    assert any("credential" in h for h in _hits("pass" + 'word = "hunter2hunter2"'))


def test_allows_placeholders_and_noreply() -> None:
    assert _hits(r"%APPDATA%\hotkey-agent  C:\Users\<you>\x  C:\Users\Public") == []
    assert _hits("123+bot@users.noreply.github.com noreply@github.com git@github.com icon@2x.png") == []


def test_attribution_regex() -> None:
    assert cs.ATTRIBUTION.search("Co-Authored-By: Someone <x@y.z>")
    assert cs.ATTRIBUTION.search("Generated with [Claude Code](https://claude.com/claude-code)")
    assert not cs.ATTRIBUTION.search("Add island animation")


def test_decode_utf16_and_binary() -> None:
    assert cs.decode("hi".encode("utf-16")) == "hi"
    assert cs.decode(b"\x00\x01\x02") is None


def test_push_regex() -> None:
    assert cs.PUSH_CMD.search("git push -u origin main")
    assert cs.PUSH_CMD.search("git -C repo push")
    assert not cs.PUSH_CMD.search("git status")
