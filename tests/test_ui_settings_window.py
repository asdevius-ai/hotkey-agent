import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox  # noqa: E402

from hotkey_agent import macros as macros_mod  # noqa: E402
from hotkey_agent.actions import Action  # noqa: E402
from hotkey_agent.config import Config  # noqa: E402
from hotkey_agent.macros import Macro, MacroStore  # noqa: E402
from hotkey_agent.ui import settings_window as sw  # noqa: E402
from hotkey_agent.ui.settings_window import SettingsWindow  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def store(tmp_path):
    s = MacroStore(tmp_path / "macros.json")
    s.save(Macro(name="Alpha", kind="replay", command="open alpha", actions=[Action("url", "https://example.com")]))
    s.save(Macro(name="Beta", kind="prompt", command="do beta"))
    return s


@pytest.fixture
def win(app, store):
    w = SettingsWindow(Config(), store)
    yield w
    w.close()
    # Destroy the C++ object while QApplication is alive; GC at interpreter exit would crash (0xC0000005).
    w.deleteLater()
    QApplication.sendPostedEvents(None, 0)
    QApplication.processEvents()


def test_loads_values(win):
    cfg = Config()
    cfg.general.default_model = "opus"
    cfg.cdp.port = 9333
    cfg.usage.budget_usd_week = 12.5
    win.load(cfg)
    assert win.show_input_edit.text() == "Ctrl+Alt+Space"
    assert win.kill_switch_edit.text() == "Ctrl+Alt+Esc"
    assert win.model_combo.currentText() == "opus"
    assert win.cdp_port.value() == 9333
    assert win.budget_week.value() == 12.5
    assert not win.cdp_enabled.isChecked()
    assert win.collect() == cfg


def test_save_emits_edited_config(win):
    got = []
    win.saved.connect(got.append)
    win.show_input_edit.setText("Ctrl+Shift+K")
    win.model_combo.setCurrentText("sonnet")
    win.autostart_check.setChecked(True)
    win.admin_check.setChecked(True)
    win.answer_seconds.setValue(12)
    win.max_width.setValue(500)
    win.pause_enabled.setChecked(False)
    win.auto_resume.setValue(7)
    win.edge_enabled.setChecked(False)
    win.ctx_clipboard.setChecked(False)
    win.ctx_max_chars.setValue(2000)
    win.cdp_enabled.setChecked(True)
    win.vision_check.setChecked(True)
    win.budget_5h.setValue(3)
    win.history_days.setValue(30)
    win.log_tool_calls.setChecked(False)
    win.updates_check.setChecked(False)
    win.save_button.click()
    assert len(got) == 1
    c = got[0]
    assert isinstance(c, Config)
    assert c.hotkeys.show_input == "Ctrl+Shift+K"
    assert c.general.default_model == "sonnet"
    assert c.general.autostart and c.general.admin_mode and not c.general.check_updates
    assert c.island.answer_seconds == 12 and c.island.max_width == 500
    assert not c.pause.enabled and c.pause.auto_resume_seconds == 7
    assert not c.edge_frame.enabled
    assert not c.context.clipboard and c.context.max_chars == 2000
    assert c.cdp.enabled and c.tools.vision_fallback
    assert c.usage.budget_usd_5h == 3 and c.history.retention_days == 30
    assert not c.logging.log_tool_calls
    # untouched sections are preserved
    assert c.session == Config().session and c.tools.whitelist == Config().tools.whitelist


def test_cancel_discards(win):
    got = []
    win.saved.connect(got.append)
    win.autostart_check.setChecked(True)
    win.cancel_button.click()
    assert got == []


def test_invalid_hotkey_blocks_save(win):
    got = []
    win.saved.connect(got.append)
    win.show_input_edit.setText("Space")
    win.save_button.click()
    assert got == []
    assert not win.show_input_error.isHidden()
    assert win.show_input_error.text()
    assert not win.error_label.isHidden()
    win.show_input_edit.setText("Ctrl+Alt+Space")
    win.save_button.click()
    assert len(got) == 1
    assert win.show_input_error.isHidden()


def test_duplicate_hotkeys_blocked(win):
    win.kill_switch_edit.setText(win.show_input_edit.text())
    assert not win.validate()
    assert not win.kill_switch_error.isHidden()


def test_admin_warning_visible(win):
    win.show()
    win.select_section("startup")
    assert win.admin_warning.isVisible()
    assert win.admin_warning.text()


def test_select_section(win):
    win.select_section("cdp")
    assert win._stack.currentIndex() == win._index["cdp"]
    win.select_section("nope")
    assert win._stack.currentIndex() == win._index["cdp"]


def test_hotkey_capture(app):
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent

    edit = sw.HotkeyEdit()
    mods = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier
    edit.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Space, mods, " "))
    assert edit.text() == "Ctrl+Alt+Space"
    edit.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Control, Qt.KeyboardModifier.ControlModifier))
    assert edit.text() == "Ctrl+Alt+Space"
    edit.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_F5, Qt.KeyboardModifier.ShiftModifier))
    assert edit.text() == "Shift+F5"


def test_macro_table(win):
    assert win.macro_table.rowCount() == 2
    assert win.macro_table.item(0, 0).text() == "Alpha"
    assert win.macro_table.item(1, 2).text() == "do beta"


def test_macro_rename(win, store, monkeypatch):
    monkeypatch.setattr(QInputDialog, "getText", staticmethod(lambda *a, **k: ("Gamma", True)))
    win.macro_table.selectRow(0)
    win.rename_macro_button.click()
    assert store.get("Gamma") is not None and store.get("Alpha") is None
    assert win.macro_table.item(1, 0).text() == "Gamma" or win.macro_table.item(0, 0).text() == "Gamma"


def test_macro_rename_conflict_shows_error(win, store, monkeypatch):
    shown = []
    monkeypatch.setattr(QInputDialog, "getText", staticmethod(lambda *a, **k: ("Beta", True)))
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *a, **k: shown.append(a)))
    win.macro_table.selectRow(0)
    win.rename_macro_button.click()
    assert shown and store.get("Alpha") is not None


def test_macro_rename_cancel(win, store, monkeypatch):
    monkeypatch.setattr(QInputDialog, "getText", staticmethod(lambda *a, **k: ("", False)))
    win.macro_table.selectRow(0)
    win.rename_macro_button.click()
    assert store.get("Alpha") is not None


def test_macro_delete(win, store, monkeypatch):
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.StandardButton.No))
    win.macro_table.selectRow(0)
    win.delete_macro_button.click()
    assert store.get("Alpha") is not None
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes))
    win.delete_macro_button.click()
    assert store.get("Alpha") is None
    assert win.macro_table.rowCount() == 1


def test_macro_view_uses_describe_actions(win, monkeypatch):
    seen = {}
    monkeypatch.setattr(sw.QDialog, "exec", lambda self: seen.setdefault("text", self.findChild(sw.QPlainTextEdit).toPlainText()))
    win.macro_table.selectRow(0)
    win.view_macro_button.click()
    assert seen["text"] == "\n".join(macros_mod.describe_actions([Action("url", "https://example.com")]))


def test_no_selection_is_noop(win, store, monkeypatch):
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: pytest.fail("no dialog expected")))
    win.macro_table.setCurrentCell(-1, -1)
    win.delete_macro_button.click()
    assert len(store.list()) == 2


def test_rule_errors_and_signals(win, monkeypatch):
    win.set_fast_rule_errors(["a", "b"])
    assert win.rule_errors.toPlainText() == "a\nb"
    fired = []
    for name in ("open_fast_rules", "reload_fast_rules", "open_logs", "check_updates_now", "clear_history"):
        getattr(win, name).connect(lambda n=name: fired.append(n))
    win.open_rules_button.click()
    win.reload_rules_button.click()
    win.open_logs_button.click()
    win.check_now_button.click()
    assert fired == ["open_fast_rules", "reload_fast_rules", "open_logs", "check_updates_now"]


def test_clear_history_needs_confirm(win, monkeypatch):
    fired = []
    win.clear_history.connect(lambda: fired.append(1))
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.StandardButton.No))
    win.clear_history_button.click()
    assert fired == []
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes))
    win.clear_history_button.click()
    assert fired == [1]


def test_cdp_launch_buttons_emit_browser_id(win):
    from hotkey_agent.i18n import t

    assert set(win.cdp_launch_buttons) == {"chrome", "msedge", "brave"}
    assert win.cdp_launch_buttons["msedge"].text() == t("cdp.browser.msedge")
    assert "ще не підключено" not in t("settings.cdp.details")
    got = []
    win.launch_cdp_browser.connect(got.append)
    assert not win.cdp_enabled.isChecked()
    assert not any(b.isEnabled() for b in win.cdp_launch_buttons.values())   # CDP off: buttons off
    win.cdp_launch_buttons["chrome"].click()
    assert got == []
    win.cdp_enabled.setChecked(True)
    for browser in ("chrome", "msedge", "brave"):
        win.cdp_launch_buttons[browser].click()
    assert got == ["chrome", "msedge", "brave"]
    cfg = Config()
    win.load(cfg)
    assert not win.cdp_launch_buttons["brave"].isEnabled()
    cfg.cdp.enabled = True
    win.load(cfg)
    assert win.cdp_launch_buttons["brave"].isEnabled()
