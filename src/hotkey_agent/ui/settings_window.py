"""Settings window: one dialog with a section list and stacked pages (ARCHITECTURE section 14a).

The window only edits a copy of the Config and emits signals; the caller persists the result and
performs every side effect (registry, schtasks, opening files).
"""

from __future__ import annotations

import copy

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLayout,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from hotkey_agent import cdp, macros
from hotkey_agent.config import Config
from hotkey_agent.i18n import t
from hotkey_agent.macros import MacroStore
from hotkey_agent.ui import style
from hotkey_agent.win32.hotkeys import parse_hotkey

MODELS = ("haiku", "sonnet", "opus")

# (section id, i18n key of the title)
SECTIONS: tuple[tuple[str, str], ...] = (
    ("hotkeys", "settings.section.hotkeys"),
    ("model", "settings.section.model"),
    ("startup", "settings.section.startup"),
    ("island", "settings.section.island"),
    ("pause", "settings.section.pause"),
    ("edge_frame", "settings.section.edge_frame"),
    ("context", "settings.section.context"),
    ("rules", "settings.section.rules"),
    ("cdp", "settings.section.cdp"),
    ("tools", "settings.section.tools"),
    ("usage", "settings.section.usage"),
    ("history", "settings.section.history_logs"),
    ("updates", "settings.section.updates"),
)

_MODIFIER_KEYS = {
    Qt.Key.Key_Control, Qt.Key.Key_Shift, Qt.Key.Key_Alt, Qt.Key.Key_Meta,
    Qt.Key.Key_AltGr, Qt.Key.Key_unknown,
}
_KEY_NAMES = {
    Qt.Key.Key_Escape: "Esc", Qt.Key.Key_Space: "Space", Qt.Key.Key_Return: "Enter",
    Qt.Key.Key_Enter: "Enter", Qt.Key.Key_Tab: "Tab", Qt.Key.Key_Backspace: "Backspace",
}


class HotkeyEdit(QLineEdit):
    """Read-only field that captures a key combination as a 'Ctrl+Alt+Space' string."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setReadOnly(True)
        self.setPlaceholderText(t("settings.hotkeys.press_new"))

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        key = Qt.Key(event.key())
        if key in _MODIFIER_KEYS:
            return
        mods = event.modifiers()
        parts = []
        if mods & Qt.KeyboardModifier.ControlModifier:
            parts.append("Ctrl")
        if mods & Qt.KeyboardModifier.AltModifier:
            parts.append("Alt")
        if mods & Qt.KeyboardModifier.ShiftModifier:
            parts.append("Shift")
        if mods & Qt.KeyboardModifier.MetaModifier:
            parts.append("Win")
        name = _KEY_NAMES.get(key)
        if name is None:
            if Qt.Key.Key_F1 <= key <= Qt.Key.Key_F24:
                name = f"F{int(key) - int(Qt.Key.Key_F1) + 1}"
            elif 0x20 < int(key) < 0x7F:
                name = chr(int(key)).upper()
            else:
                name = event.text() or f"0x{event.nativeVirtualKey():02X}"
        parts.append(name)
        self.setText("+".join(parts))
        event.accept()


def _warning_box(text: str) -> QLabel:
    lab = QLabel(text)
    lab.setWordWrap(True)
    lab.setFrameShape(QFrame.Shape.StyledPanel)
    style.set_role(lab, "warning")
    return lab


def _note(text: str) -> QLabel:
    lab = QLabel(text)
    lab.setWordWrap(True)
    style.set_role(lab, "muted")
    return lab


def _spin(lo: int, hi: int) -> QSpinBox:
    s = QSpinBox()
    s.setRange(lo, hi)
    return s


def _dspin(lo: float, hi: float, step: float = 1.0, decimals: int = 1) -> QDoubleSpinBox:
    s = QDoubleSpinBox()
    s.setRange(lo, hi)
    s.setSingleStep(step)
    s.setDecimals(decimals)
    return s


class SettingsWindow(QDialog):
    saved = Signal(object)  # Config
    open_fast_rules = Signal()
    reload_fast_rules = Signal()
    clear_history = Signal()
    open_logs = Signal()
    check_updates_now = Signal()
    launch_cdp_browser = Signal(str)  # browser id from cdp.BROWSERS (explicit user action)

    def __init__(self, cfg: Config, macro_store: MacroStore, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._cfg = copy.deepcopy(cfg)
        self._macros = macro_store
        self.setWindowTitle(t("settings.title"))
        self.resize(780, 520)
        style.apply(self)

        self._list = QListWidget()
        self._list.setFixedWidth(200)
        self._stack = QStackedWidget()
        self._index: dict[str, int] = {}
        for name, title_key in SECTIONS:
            self._list.addItem(t(title_key))
            self._index[name] = self._stack.addWidget(getattr(self, f"_page_{name}")())
        self._list.currentRowChanged.connect(self._stack.setCurrentIndex)

        self.save_button = QPushButton(t("common.save"))
        self.cancel_button = QPushButton(t("common.cancel"))
        self.save_button.setDefault(True)
        style.mark_primary(self.save_button)
        self.save_button.clicked.connect(self._on_save)
        self.cancel_button.clicked.connect(self.reject)
        self.error_label = QLabel()
        self.error_label.setWordWrap(True)
        style.set_role(self.error_label, "error")
        self.error_label.hide()

        buttons = QHBoxLayout()
        buttons.addWidget(self.error_label, 1)
        buttons.addWidget(self.save_button)
        buttons.addWidget(self.cancel_button)
        body = QHBoxLayout()
        body.addWidget(self._list)
        body.addWidget(self._stack, 1)
        body.setSpacing(style.SPACING)
        buttons.setSpacing(style.SPACING)
        root = QVBoxLayout(self)
        root.setContentsMargins(style.MARGIN, style.MARGIN, style.MARGIN, style.MARGIN)
        root.setSpacing(style.SPACING)
        root.addLayout(body, 1)
        root.addLayout(buttons)

        self.load(self._cfg)
        self.refresh_macros()
        self._list.setCurrentRow(0)

    # ------------------------------------------------------------------ pages
    @staticmethod
    def _wrap(*widgets: QWidget | QLayout) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        for w in widgets:
            if isinstance(w, QWidget):
                lay.addWidget(w)
            else:
                lay.addLayout(w)
        lay.addStretch(1)
        return page

    @staticmethod
    def _form(*rows: tuple[str, QWidget]) -> QFormLayout:
        form = QFormLayout()
        for label, widget in rows:
            form.addRow(label, widget)
        return form

    def _page_hotkeys(self) -> QWidget:
        self.show_input_edit = HotkeyEdit()
        self.kill_switch_edit = HotkeyEdit()
        self.show_input_error = QLabel()
        self.kill_switch_error = QLabel()
        for lab in (self.show_input_error, self.kill_switch_error):
            lab.setWordWrap(True)
            style.set_role(lab, "error")
            lab.hide()
        return self._wrap(
            QLabel(t("settings.hotkeys.show_input")), self.show_input_edit, self.show_input_error,
            QLabel(t("settings.hotkeys.kill_switch")), self.kill_switch_edit, self.kill_switch_error,
        )

    def _page_model(self) -> QWidget:
        self.model_combo = QComboBox()
        self.model_combo.addItems(MODELS)
        return self._wrap(
            self._form((t("settings.general.default_model"), self.model_combo)),
            _note(t("settings.general.model_hint")),
        )

    def _page_startup(self) -> QWidget:
        self.autostart_check = QCheckBox(t("settings.general.autostart"))
        self.admin_check = QCheckBox(t("settings.general.admin_mode"))
        self.admin_warning = _warning_box(
            t("settings.general.admin_mode_warning") + "\n\n" + t("settings.general.admin_mode_details")
        )
        return self._wrap(self.autostart_check, self.admin_check, self.admin_warning)

    def _page_island(self) -> QWidget:
        self.answer_seconds = _dspin(1, 60, 0.5)
        self.max_width = _spin(240, 1200)
        self.max_height = _spin(80, 600)
        return self._wrap(self._form(
            (t("settings.island.answer_seconds"), self.answer_seconds),
            (t("settings.island.max_width"), self.max_width),
            (t("settings.island.max_height"), self.max_height),
        ))

    def _page_pause(self) -> QWidget:
        self.pause_enabled = QCheckBox(t("settings.pause.enabled"))
        self.auto_resume = _dspin(1, 30, 0.5)
        return self._wrap(
            self.pause_enabled, self._form((t("settings.pause.auto_resume_seconds"), self.auto_resume))
        )

    def _page_edge_frame(self) -> QWidget:
        self.edge_enabled = QCheckBox(t("settings.edge_frame.enabled"))
        return self._wrap(self.edge_enabled)

    def _page_context(self) -> QWidget:
        self.ctx_window = QCheckBox(t("settings.context.active_window"))
        self.ctx_selected = QCheckBox(t("settings.context.selected_text"))
        self.ctx_clipboard = QCheckBox(t("settings.context.clipboard"))
        self.ctx_fallback = QCheckBox(t("settings.context.selection_copy_fallback"))
        self.ctx_max_chars = _spin(100, 100000)
        return self._wrap(
            self.ctx_window, self.ctx_selected, self.ctx_clipboard, self.ctx_fallback,
            self._form((t("settings.context.max_chars"), self.ctx_max_chars)),
            _note(t("settings.context.privacy_note")),
        )

    def _page_rules(self) -> QWidget:
        self.open_rules_button = QPushButton(t("settings.rules.open"))
        self.reload_rules_button = QPushButton(t("settings.rules.reload"))
        self.open_rules_button.clicked.connect(self.open_fast_rules)
        self.reload_rules_button.clicked.connect(self.reload_fast_rules)
        self.rule_errors = QPlainTextEdit()
        self.rule_errors.setReadOnly(True)
        self.rule_errors.setMaximumHeight(90)
        self.macro_table = QTableWidget(0, 3)
        self.macro_table.setHorizontalHeaderLabels(
            [t("macro.name"), t("macro.kind"), t("settings.macros.command")]
        )
        self.macro_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.macro_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.macro_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.macro_table.horizontalHeader().setStretchLastSection(True)
        self.macro_empty = _note(t("macro.list_empty"))
        self.view_macro_button = QPushButton(t("settings.macros.view"))
        self.rename_macro_button = QPushButton(t("macro.rename"))
        self.delete_macro_button = QPushButton(t("macro.delete"))
        self.view_macro_button.clicked.connect(self._view_macro)
        self.rename_macro_button.clicked.connect(self._rename_macro)
        self.delete_macro_button.clicked.connect(self._delete_macro)

        page = QWidget()
        lay = QVBoxLayout(page)
        row = QHBoxLayout()
        row.addWidget(self.open_rules_button)
        row.addWidget(self.reload_rules_button)
        row.addStretch(1)
        lay.addLayout(row)
        lay.addWidget(QLabel(t("settings.rules.errors")))
        lay.addWidget(self.rule_errors)
        lay.addWidget(QLabel(t("settings.macros.title")))
        lay.addWidget(self.macro_table, 1)
        lay.addWidget(self.macro_empty)
        row2 = QHBoxLayout()
        row2.addWidget(self.view_macro_button)
        row2.addWidget(self.rename_macro_button)
        row2.addWidget(self.delete_macro_button)
        row2.addStretch(1)
        lay.addLayout(row2)
        return page

    def _page_cdp(self) -> QWidget:
        self.cdp_enabled = QCheckBox(t("settings.cdp.enabled"))
        self.cdp_port = _spin(1024, 65535)
        # One explicit-action button per browser; the app launches it (with the SAVED config).
        self.cdp_launch_buttons: dict[str, QPushButton] = {}
        row = QHBoxLayout()
        for browser in cdp.BROWSERS:
            btn = QPushButton(cdp.browser_label(browser))
            btn.clicked.connect(lambda _=False, b=browser: self.launch_cdp_browser.emit(b))
            self.cdp_launch_buttons[browser] = btn
            row.addWidget(btn)
        row.addStretch(1)
        self.cdp_enabled.toggled.connect(self._sync_cdp_buttons)
        return self._wrap(
            self.cdp_enabled,
            self._form((t("settings.cdp.port"), self.cdp_port)),
            _warning_box(t("settings.cdp.warning") + "\n\n" + t("settings.cdp.details")),
            QLabel(t("settings.cdp.launch_title")),
            row,
            _note(t("settings.cdp.launch_hint")),
        )

    def _sync_cdp_buttons(self, enabled: bool) -> None:
        for btn in self.cdp_launch_buttons.values():
            btn.setEnabled(bool(enabled))

    def _page_tools(self) -> QWidget:
        self.vision_check = QCheckBox(t("settings.tools.vision_fallback"))
        self.vision_warning = _warning_box(t("settings.tools.vision_warning"))
        self.confirm_check = QCheckBox(t("settings.tools.confirm_destructive"))
        self.confirm_warning = _warning_box(t("settings.tools.confirm_warning"))
        return self._wrap(self.vision_check, self.vision_warning, self.confirm_check, self.confirm_warning)

    def _page_usage(self) -> QWidget:
        self.budget_5h = _dspin(0, 1_000_000, 0.5, 2)
        self.budget_week = _dspin(0, 1_000_000, 1.0, 2)
        return self._wrap(
            self._form(
                (t("settings.usage.budget_usd_5h"), self.budget_5h),
                (t("settings.usage.budget_usd_week"), self.budget_week),
            ),
            _note(t("settings.usage.note")),
        )

    def _page_history(self) -> QWidget:
        self.history_enabled = QCheckBox(t("settings.history.enabled"))
        self.history_days = _spin(1, 36500)
        self.logging_enabled = QCheckBox(t("settings.logging.enabled"))
        self.log_tool_calls = QCheckBox(t("settings.logging.log_tool_calls"))
        self.logging_days = _spin(1, 36500)
        self.clear_history_button = QPushButton(t("settings.history.clear"))
        self.open_logs_button = QPushButton(t("settings.logging.open_dir"))
        self.clear_history_button.clicked.connect(self._on_clear_history)
        self.open_logs_button.clicked.connect(self.open_logs)
        return self._wrap(
            self.history_enabled,
            self._form((t("settings.history.retention_days"), self.history_days)),
            self.clear_history_button,
            self.logging_enabled,
            self.log_tool_calls,
            self._form((t("settings.logging.retention_days"), self.logging_days)),
            _note(t("settings.logging.privacy_note")),
            self.open_logs_button,
        )

    def _page_updates(self) -> QWidget:
        self.updates_check = QCheckBox(t("settings.general.check_updates"))
        self.check_now_button = QPushButton(t("settings.updates.check_now"))
        self.check_now_button.clicked.connect(self.check_updates_now)
        return self._wrap(self.updates_check, self.check_now_button)

    # ------------------------------------------------------------------ values
    def load(self, cfg: Config) -> None:
        """Fill every field from cfg."""
        self._cfg = copy.deepcopy(cfg)
        self.show_input_edit.setText(cfg.hotkeys.show_input)
        self.kill_switch_edit.setText(cfg.hotkeys.kill_switch)
        if self.model_combo.findText(cfg.general.default_model) < 0:
            self.model_combo.addItem(cfg.general.default_model)
        self.model_combo.setCurrentText(cfg.general.default_model)
        self.autostart_check.setChecked(cfg.general.autostart)
        self.admin_check.setChecked(cfg.general.admin_mode)
        self.answer_seconds.setValue(cfg.island.answer_seconds)
        self.max_width.setValue(cfg.island.max_width)
        self.max_height.setValue(cfg.island.max_height)
        self.pause_enabled.setChecked(cfg.pause.enabled)
        self.auto_resume.setValue(cfg.pause.auto_resume_seconds)
        self.edge_enabled.setChecked(cfg.edge_frame.enabled)
        self.ctx_window.setChecked(cfg.context.active_window)
        self.ctx_selected.setChecked(cfg.context.selected_text)
        self.ctx_clipboard.setChecked(cfg.context.clipboard)
        self.ctx_fallback.setChecked(cfg.context.selection_copy_fallback)
        self.ctx_max_chars.setValue(cfg.context.max_chars)
        self.cdp_enabled.setChecked(cfg.cdp.enabled)
        self.cdp_port.setValue(cfg.cdp.port)
        self._sync_cdp_buttons(cfg.cdp.enabled)
        self.vision_check.setChecked(cfg.tools.vision_fallback)
        self.confirm_check.setChecked(cfg.tools.confirm_destructive)
        self.budget_5h.setValue(cfg.usage.budget_usd_5h)
        self.budget_week.setValue(cfg.usage.budget_usd_week)
        self.history_enabled.setChecked(cfg.history.enabled)
        self.history_days.setValue(cfg.history.retention_days)
        self.logging_enabled.setChecked(cfg.logging.enabled)
        self.log_tool_calls.setChecked(cfg.logging.log_tool_calls)
        self.logging_days.setValue(cfg.logging.retention_days)
        self.updates_check.setChecked(cfg.general.check_updates)

    def collect(self) -> Config:
        """Build a new Config from the fields (no validation)."""
        c = copy.deepcopy(self._cfg)
        c.hotkeys.show_input = self.show_input_edit.text().strip()
        c.hotkeys.kill_switch = self.kill_switch_edit.text().strip()
        c.general.default_model = self.model_combo.currentText()
        c.general.autostart = self.autostart_check.isChecked()
        c.general.admin_mode = self.admin_check.isChecked()
        c.general.check_updates = self.updates_check.isChecked()
        c.island.answer_seconds = float(self.answer_seconds.value())
        c.island.max_width = self.max_width.value()
        c.island.max_height = self.max_height.value()
        c.pause.enabled = self.pause_enabled.isChecked()
        c.pause.auto_resume_seconds = float(self.auto_resume.value())
        c.edge_frame.enabled = self.edge_enabled.isChecked()
        c.context.active_window = self.ctx_window.isChecked()
        c.context.selected_text = self.ctx_selected.isChecked()
        c.context.clipboard = self.ctx_clipboard.isChecked()
        c.context.selection_copy_fallback = self.ctx_fallback.isChecked()
        c.context.max_chars = self.ctx_max_chars.value()
        c.cdp.enabled = self.cdp_enabled.isChecked()
        c.cdp.port = self.cdp_port.value()
        c.tools.vision_fallback = self.vision_check.isChecked()
        c.tools.confirm_destructive = self.confirm_check.isChecked()
        c.usage.budget_usd_5h = float(self.budget_5h.value())
        c.usage.budget_usd_week = float(self.budget_week.value())
        c.history.enabled = self.history_enabled.isChecked()
        c.history.retention_days = self.history_days.value()
        c.logging.enabled = self.logging_enabled.isChecked()
        c.logging.log_tool_calls = self.log_tool_calls.isChecked()
        c.logging.retention_days = self.logging_days.value()
        return c

    def validate(self) -> bool:
        """Validate hotkeys; show messages under the fields. Returns True when all is valid."""
        ok = True
        for edit, label in (
            (self.show_input_edit, self.show_input_error),
            (self.kill_switch_edit, self.kill_switch_error),
        ):
            try:
                parse_hotkey(edit.text())
            except ValueError as exc:
                label.setText(str(exc))
                label.show()
                ok = False
            else:
                label.clear()
                label.hide()
        if (
            ok
            and self.show_input_edit.text().strip().lower() == self.kill_switch_edit.text().strip().lower()
        ):
            self.kill_switch_error.setText(t("settings.hotkeys.duplicate"))
            self.kill_switch_error.show()
            ok = False
        if not ok:
            self.select_section("hotkeys")
            self.error_label.setText(t("settings.hotkeys.invalid"))
            self.error_label.show()
        else:
            self.error_label.clear()
            self.error_label.hide()
        return ok

    def _on_save(self) -> None:
        if not self.validate():
            return
        self.saved.emit(self.collect())
        self.accept()

    # ------------------------------------------------------------------ API
    def select_section(self, name: str) -> None:
        idx = self._index.get(name)
        if idx is not None:
            self._list.setCurrentRow(idx)

    def set_fast_rule_errors(self, errors: list[str]) -> None:
        self.rule_errors.setPlainText("\n".join(errors))

    # ------------------------------------------------------------------ history
    def _on_clear_history(self) -> None:
        answer = QMessageBox.question(
            self, t("settings.history.clear"), t("settings.history.clear_confirm")
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.clear_history.emit()

    # ------------------------------------------------------------------ macros
    def refresh_macros(self) -> None:
        items = self._macros.list()
        self.macro_table.setRowCount(len(items))
        for row, m in enumerate(items):
            for col, text in enumerate((m.name, t(f"macro.kind.{m.kind}"), m.command)):
                self.macro_table.setItem(row, col, QTableWidgetItem(text))
        self.macro_empty.setVisible(not items)
        for b in (self.view_macro_button, self.rename_macro_button, self.delete_macro_button):
            b.setEnabled(bool(items))

    def _selected_macro_name(self) -> str | None:
        row = self.macro_table.currentRow()
        if row < 0:
            return None
        item = self.macro_table.item(row, 0)
        return item.text() if item else None

    def _view_macro(self) -> None:
        name = self._selected_macro_name()
        m = self._macros.get(name) if name else None
        if m is None:
            return
        lines = macros.describe_actions(m.actions)
        dlg = QDialog(self)
        dlg.setWindowTitle(m.name)
        lay = QVBoxLayout(dlg)
        view = QPlainTextEdit("\n".join(lines))
        view.setReadOnly(True)
        lay.addWidget(view)
        close = QPushButton(t("common.close"))
        close.clicked.connect(dlg.accept)
        lay.addWidget(close)
        dlg.resize(480, 320)
        dlg.exec()

    def _rename_macro(self) -> None:
        name = self._selected_macro_name()
        if not name:
            return
        new, ok = QInputDialog.getText(self, t("macro.rename"), t("macro.name"), text=name)
        if not ok:
            return
        try:
            cleaned = macros.validate_name(new)
            self._macros.rename(name, cleaned)
        except ValueError:
            QMessageBox.warning(self, t("macro.rename"), t("macro.name_exists", name=new.strip()))
            return
        except OSError as exc:
            QMessageBox.warning(self, t("macro.rename"), str(exc))
            return
        self.refresh_macros()

    def _delete_macro(self) -> None:
        name = self._selected_macro_name()
        if not name:
            return
        answer = QMessageBox.question(self, t("macro.delete"), t("macro.delete_confirm", name=name))
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            self._macros.delete(name)
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, t("macro.delete"), str(exc))
            return
        self.refresh_macros()
