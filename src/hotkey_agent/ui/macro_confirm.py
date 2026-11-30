"""Dialog for saving a successful command as a macro (ARCHITECTURE section 11)."""

from __future__ import annotations

from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from hotkey_agent.actions import Action
from hotkey_agent.i18n import t
from hotkey_agent.macros import describe_actions, validate_name
from hotkey_agent.ui import style


class MacroSaveDialog(QDialog):
    def __init__(
        self,
        command: str,
        kind: str,
        actions: list[Action],
        suggested_name: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(t("macro.save_title"))
        self.setMinimumWidth(480)
        style.apply(self)
        self._kind = kind
        self._has_powershell = kind == "replay" and any(a.kind == "powershell" for a in actions)
        self._name: str | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(style.MARGIN, style.MARGIN, style.MARGIN, style.MARGIN)
        layout.setSpacing(style.SPACING)

        self.command_label = QLabel(command)
        self.command_label.setWordWrap(True)
        layout.addWidget(self.command_label)

        kind_key = "macro.kind.replay" if kind == "replay" else "macro.kind.prompt"
        self.kind_label = QLabel(f"{t('macro.kind')}: {t(kind_key)}")
        self.kind_hint = QLabel(t(f"{kind_key}_hint"))
        self.kind_hint.setWordWrap(True)
        style.set_role(self.kind_hint, "muted")
        layout.addWidget(self.kind_label)
        layout.addWidget(self.kind_hint)

        self.actions_box: QPlainTextEdit | None = None
        self.warning_label: QLabel | None = None
        self.review_check: QCheckBox | None = None
        if kind == "replay":
            self.actions_box = QPlainTextEdit()
            self.actions_box.setReadOnly(True)
            self.actions_box.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
            self.actions_box.setPlainText("\n".join(
                f"{i}. {line}" for i, line in enumerate(describe_actions(actions), 1)
            ))
            layout.addWidget(self.actions_box)
            if self._has_powershell:
                self.warning_label = QLabel(t("macro.confirm_powershell"))
                self.warning_label.setWordWrap(True)
                style.set_role(self.warning_label, "warning")
                layout.addWidget(self.warning_label)
                self.review_check = QCheckBox(t("macro.reviewed"))
                self.review_check.toggled.connect(self._update_state)
                layout.addWidget(self.review_check)

        layout.addWidget(QLabel(t("macro.name")))
        self.name_edit = QLineEdit(suggested_name)
        self.name_edit.setPlaceholderText(t("macro.name_placeholder"))
        self.name_edit.textChanged.connect(self._update_state)
        layout.addWidget(self.name_edit)
        self.name_error = QLabel()
        style.set_role(self.name_error, "error")
        layout.addWidget(self.name_error)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.save_button = QPushButton(t("macro.save"))
        self.save_button.setDefault(True)
        style.mark_primary(self.save_button)
        self.cancel_button = QPushButton(t("macro.cancel"))
        self.save_button.clicked.connect(self._on_save)
        self.cancel_button.clicked.connect(self.reject)
        buttons.addWidget(self.save_button)
        buttons.addWidget(self.cancel_button)
        layout.addLayout(buttons)

        self._update_state()

    def _valid_name(self) -> str | None:
        try:
            return validate_name(self.name_edit.text())
        except ValueError:
            return None

    def _update_state(self, *_args: object) -> None:
        name = self._valid_name()
        text = self.name_edit.text()
        self.name_error.setText(t("macro.name_empty") if name is None and text.strip() == "" else "")
        reviewed = self.review_check.isChecked() if self.review_check is not None else True
        self.save_button.setEnabled(name is not None and reviewed)

    def _on_save(self) -> None:
        name = self._valid_name()
        if name is None or not self.save_button.isEnabled():
            return
        self._name = name
        self.accept()

    def macro_name(self) -> str:
        """The validated name; meaningful after exec() == Accepted."""
        return self._name or ""
