"""Hotkey parsing + one real RegisterHotKey roundtrip on unusual combos (nothing is ever pressed)."""

import threading

import pytest

from hotkey_agent.win32 import api
from hotkey_agent.win32.hotkeys import HotkeyManager, format_hotkey, parse_hotkey

CTRL, ALT, SHIFT, WIN, NOREP = (api.MOD_CONTROL, api.MOD_ALT, api.MOD_SHIFT, api.MOD_WIN,
                                api.MOD_NOREPEAT)
# unusual combos nobody uses: F22..F24 with Ctrl+Alt+Shift
F22 = "Ctrl+Alt+Shift+F22"
F23 = "Ctrl+Alt+Shift+F23"
F24 = "Ctrl+Alt+Shift+F24"


@pytest.mark.parametrize(("spec", "expected"), [
    ("Ctrl+Alt+Space", (CTRL | ALT | NOREP, 0x20)),
    ("Ctrl+Alt+Esc", (CTRL | ALT | NOREP, 0x1B)),
    ("Win+Shift+K", (WIN | SHIFT | NOREP, ord("K"))),
    ("ctrl+alt+space", (CTRL | ALT | NOREP, 0x20)),
    ("  CONTROL + ALT + escape ", (CTRL | ALT | NOREP, 0x1B)),
    ("Ctrl+Alt+Shift+F24", (CTRL | ALT | SHIFT | NOREP, 0x87)),
    ("Alt+1", (ALT | NOREP, ord("1"))),
    ("Ctrl+PgDn", (CTRL | NOREP, 0x22)),
    ("Ctrl+Shift++", (CTRL | SHIFT | NOREP, 0xBB)),
    ("Ctrl+/", (CTRL | NOREP, 0xBF)),
    ("Ctrl+Num5", (CTRL | NOREP, 0x65)),
    ("Ctrl+0x7E", (CTRL | NOREP, 0x7E)),
])
def test_parse(spec, expected):
    assert parse_hotkey(spec) == expected


@pytest.mark.parametrize(("spec", "text"), [
    ("Ctrl+Alt+Space", "Ctrl+Alt+Space"),
    ("alt+ctrl+space", "Ctrl+Alt+Space"),
    ("shift+win+k", "Win+Shift+K"),
    ("ctrl+alt+escape", "Ctrl+Alt+Esc"),
    ("ctrl+shift+plus", "Ctrl+Shift+="),
])
def test_format_canonical(spec, text):
    assert format_hotkey(*parse_hotkey(spec)) == text


def test_round_trip_all_known_keys():
    from hotkey_agent.win32.hotkeys import _KEY_NAMES

    for vk in list(_KEY_NAMES) + [0x07, 0xE5]:
        for mods in (CTRL, ALT | SHIFT, WIN | CTRL | ALT | SHIFT):
            text = format_hotkey(mods | NOREP, vk)
            assert parse_hotkey(text) == (mods | NOREP, vk), text


def test_format_ignores_norepeat():
    assert format_hotkey(CTRL | ALT, 0x20) == format_hotkey(CTRL | ALT | NOREP, 0x20)


@pytest.mark.parametrize("spec", [
    "", "   ", "Ctrl+Alt", "Space", "K", "Ctrl+Alt+Foo", "Ctrl+A+B", "Ctrl+", "Ctrl++Alt+A", "Ctrl+0x100",
    "Ctrl+0xZZ", "Ctrl+Alt+Пробіл",
])
def test_invalid_specs_raise_valueerror(spec):
    with pytest.raises(ValueError) as exc:
        parse_hotkey(spec)
    assert str(exc.value)  # a user-facing (Ukrainian) message, never empty


def test_invalid_message_is_ukrainian():
    with pytest.raises(ValueError) as exc:
        parse_hotkey("Ctrl+Alt+Foo")
    assert any("Ѐ" <= ch <= "ӿ" for ch in str(exc.value))


# ---- real RegisterHotKey (registration only; nothing is pressed) --------------------------------
@pytest.fixture
def managers():
    created: list[HotkeyManager] = []

    def make(on_trigger=lambda name: None) -> HotkeyManager:
        m = HotkeyManager(on_trigger)
        created.append(m)
        return m

    yield make
    for m in created:
        m.stop()


def _register_or_skip(m: HotkeyManager, name: str, spec: str) -> None:
    ok, err = m.register(name, spec)
    if not ok:
        pytest.skip(f"{spec} unavailable in this environment: {err}")


def test_register_twice_reports_conflict_then_cleanup(managers):
    m = managers()
    _register_or_skip(m, "a", F24)
    ok, err = m.register("b", F24)
    assert not ok
    assert "F24" in err
    assert m.bindings() == {"a": F24}
    # a second manager (other thread) sees the conflict too
    other = managers()
    ok2, _ = other.register("x", F24)
    assert not ok2
    assert m.unregister("a")
    assert not m.unregister("a")
    ok3, _ = other.register("x", F24)
    assert ok3


def test_reregister_same_combo_is_noop(managers):
    m = managers()
    _register_or_skip(m, "a", F24)
    assert m.register("a", "ctrl+shift+alt+f24") == (True, "")
    assert m.bindings() == {"a": F24}


def test_wm_hotkey_calls_on_trigger_on_hotkey_thread(managers):
    got: list[tuple[str, str]] = []
    fired = threading.Event()

    def on_trigger(name: str) -> None:
        got.append((name, threading.current_thread().name))
        fired.set()

    m = managers(on_trigger)
    _register_or_skip(m, "show", F24)
    hid = m._call(lambda: m._bindings["show"].id)
    # synthesize the thread message (not input) exactly like the system posts WM_HOTKEY
    assert api.PostThreadMessageW(m._tid, api.WM_HOTKEY, hid, 0)
    assert fired.wait(5)
    assert got == [("show", "hk-hotkeys")]


def test_reregister_all_keeps_old_binding_on_failure(managers):
    m = managers()
    _register_or_skip(m, "a", F24)
    blocker = managers()
    _register_or_skip(blocker, "block", F22)

    res = m.reregister_all({"a": F23})
    assert res == {"a": (True, "")}
    assert m.bindings() == {"a": F23}

    res = m.reregister_all({"a": F22})  # held by the other manager
    assert res["a"][0] is False and "F22" in res["a"][1]
    assert m.bindings() == {"a": F23}   # old binding still active

    res = m.reregister_all({"a": "Ctrl+Nope"})
    assert res["a"][0] is False
    assert m.bindings() == {"a": F23}


def test_reregister_all_swap_and_removal(managers):
    m = managers()
    _register_or_skip(m, "a", F23)
    _register_or_skip(m, "b", F24)
    res = m.reregister_all({"a": F24, "b": F23})
    assert res == {"a": (True, ""), "b": (True, "")}
    assert m.bindings() == {"a": F24, "b": F23}
    res = m.reregister_all({"b": F23})
    assert m.bindings() == {"b": F23}


def test_stop_joins_and_unregisters(managers):
    m = managers()
    _register_or_skip(m, "a", F24)
    m.stop()
    assert not m._thread.is_alive()
    assert not m.running
    assert m.register("a", F24)[0] is False
    m.stop()  # idempotent
    other = managers()
    assert other.register("x", F24)[0]  # released by stop()


def test_stop_from_on_trigger_does_not_deadlock(managers):
    done = threading.Event()
    holder: dict = {}

    def on_trigger(name: str) -> None:
        holder["m"].stop()
        done.set()

    m = managers(on_trigger)
    holder["m"] = m
    _register_or_skip(m, "a", F24)
    hid = m._call(lambda: m._bindings["a"].id)
    api.PostThreadMessageW(m._tid, api.WM_HOTKEY, hid, 0)
    assert done.wait(5)
    m._thread.join(5)
    assert not m._thread.is_alive()
