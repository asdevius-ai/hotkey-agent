import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog  # noqa: E402

from hotkey_agent.actions import Action  # noqa: E402
from hotkey_agent.ui.macro_confirm import MacroSaveDialog  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


PS = [Action("powershell", "Get-Date"), Action("hotkey", "ctrl+c")]
SAFE = [Action("hotkey", "ctrl+c")]


def test_powershell_needs_checkbox(app):
    d = MacroSaveDialog("cmd", "replay", PS)
    assert d.review_check is not None and d.warning_label is not None
    assert "Get-Date" in d.actions_box.toPlainText()
    assert not d.save_button.isEnabled()
    d.name_edit.setText("My macro")
    assert not d.save_button.isEnabled()
    d.review_check.setChecked(True)
    assert d.save_button.isEnabled()
    d.name_edit.setText("   ")
    assert not d.save_button.isEnabled()


def test_replay_without_powershell(app):
    d = MacroSaveDialog("cmd", "replay", SAFE, suggested_name="Copy")
    assert d.review_check is None
    assert d.save_button.isEnabled()


def test_prompt_kind_has_no_actions(app):
    d = MacroSaveDialog("cmd", "prompt", [])
    assert d.actions_box is None
    assert not d.save_button.isEnabled()
    d.name_edit.setText("x" * 61)
    assert not d.save_button.isEnabled()
    d.name_edit.setText("  ok  ")
    assert d.save_button.isEnabled()


def test_accept_returns_stripped_name(app):
    d = MacroSaveDialog("cmd", "prompt", [], suggested_name="  Daily  ")
    d.save_button.click()
    assert d.result() == QDialog.DialogCode.Accepted
    assert d.macro_name() == "Daily"


def test_cancel(app):
    d = MacroSaveDialog("cmd", "prompt", [], suggested_name="Daily")
    d.cancel_button.click()
    assert d.result() == QDialog.DialogCode.Rejected
