import logging
import string

import pytest

from hotkey_agent import i18n
from hotkey_agent.i18n import uk


@pytest.fixture(autouse=True)
def _reset():
    i18n.set_language("uk")
    yield
    i18n.set_language("uk")


def _fields(template: str) -> set[str]:
    return {name for _, name, _, _ in string.Formatter().parse(template) if name is not None}


def test_all_values_non_empty_and_valid_format():
    assert len(uk.STRINGS) > 200
    for key, value in uk.STRINGS.items():
        assert isinstance(value, str) and value.strip(), key
        names = _fields(value)  # raises ValueError on bad braces
        assert all(n.isidentifier() for n in names), key
        value.format(**dict.fromkeys(names, "x"))


def test_keys_are_dotted_lowercase():
    for key in uk.STRINGS:
        assert "." in key and key == key.lower() and " " not in key, key


def test_required_areas_present():
    for prefix in ("island.", "step.", "tray.", "settings.", "history.", "onboarding.", "macro.",
                   "fast.", "context.", "error.", "update.", "common."):
        assert any(k.startswith(prefix) for k in uk.STRINGS), prefix


def test_t_basic_and_format():
    assert i18n.t("island.button.continue") == "Продовжити"
    assert i18n.t("island.countdown", seconds=3) == "Продовжу через 3 с"
    assert i18n.t("step.app_launch", name="Блокнот") == "Відкриваю Блокнот"


def test_missing_key_returns_key_and_logs_once(caplog):
    with caplog.at_level(logging.WARNING):
        assert i18n.t("no.such.key") == "no.such.key"
        assert i18n.t("no.such.key") == "no.such.key"
    assert caplog.text.count("no.such.key") == 1


def test_format_error_returns_unformatted():
    assert i18n.t("island.countdown", wrong=1) == uk.STRINGS["island.countdown"]


def test_set_language_unknown_falls_back():
    i18n.set_language("xx")
    assert i18n.get_language() == "uk"
    assert i18n.t("common.ok") == uk.STRINGS["common.ok"]


def test_wording_conventions():
    text = "\n".join(uk.STRINGS.values())
    for banned in ("Логи", "Клікаю", "Уточнюю в користувача", "(зір)", "оєднання", "макроса"):
        assert banned not in text, banned
    assert uk.STRINGS["tray.menu.logs"] == uk.STRINGS["settings.section.logging"] == "Журнали"
