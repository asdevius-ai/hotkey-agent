"""History window: searchable table of past commands with a details pane (ARCHITECTURE section 13)."""

from __future__ import annotations

import logging
from datetime import datetime

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QGuiApplication
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from hotkey_agent.history import HistoryDB, HistoryRecord
from hotkey_agent.i18n import t
from hotkey_agent.ui import style, theme

log = logging.getLogger(__name__)

_NO_PARENT = QModelIndex()
SEARCH_DEBOUNCE_MS = 250
_COLUMNS = ("time", "command", "answer", "status", "model", "duration")
_COLUMN_KEYS = {
    "time": "history.column.time",
    "command": "history.column.command",
    "answer": "history.column.answer",
    "status": "history.column.status",
    "model": "history.column.model",
    "duration": "history.column.duration",
}


def _format_ts(ts: str) -> str:
    try:
        return datetime.fromisoformat(ts).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return ts


def _status_color(status: str) -> str:
    if status == "success":
        return theme.SUCCESS
    if status == "error":
        return theme.ERROR
    return theme.TEXT_MUTED


def _format_duration(ms: int) -> str:
    return f"{ms / 1000:.1f} s" if ms else ""


class HistoryModel(QAbstractTableModel):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._records: list[HistoryRecord] = []

    def set_records(self, records: list[HistoryRecord]) -> None:
        self.beginResetModel()
        self._records = list(records)
        self.endResetModel()

    def record_at(self, row: int) -> HistoryRecord | None:
        return self._records[row] if 0 <= row < len(self._records) else None

    def row_of(self, record_id: int) -> int:
        for i, r in enumerate(self._records):
            if r.id == record_id:
                return i
        return -1

    def rowCount(self, parent: QModelIndex = _NO_PARENT) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._records)

    def columnCount(self, parent: QModelIndex = _NO_PARENT) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(_COLUMNS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):  # noqa: N802
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return t(_COLUMN_KEYS[_COLUMNS[section]])
        return None

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        r = self._records[index.row()]
        col = _COLUMNS[index.column()]
        if role == Qt.ItemDataRole.ForegroundRole:
            if col == "status":
                return QBrush(theme.qcolor(_status_color(r.status)))
            if col in ("time", "model", "duration"):
                return QBrush(theme.qcolor(theme.TEXT_MUTED))
            return None
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if col == "time":
            return _format_ts(r.ts)
        if col == "command":
            return r.prompt.replace("\n", " ")
        if col == "answer":
            return r.short.replace("\n", " ")
        if col == "status":
            return t(f"history.status.{r.status}")
        if col == "model":
            return r.model
        return _format_duration(r.duration_ms)


class HistoryWindow(QWidget):
    repeat_requested = Signal(str)

    def __init__(self, db: HistoryDB, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._db = db
        self.setWindowTitle(t("history.title"))
        self.resize(900, 600)
        style.apply(self)

        self.search_box = QLineEdit()
        self.search_box.setPlaceholderText(t("history.search_placeholder"))
        self.search_box.setClearButtonEnabled(True)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(SEARCH_DEBOUNCE_MS)
        self._timer.timeout.connect(self.refresh)
        self.search_box.textChanged.connect(lambda _t: self._timer.start())

        self.model = HistoryModel(self)
        self.table = QTableView()
        self.table.setModel(self.model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.selectionModel().selectionChanged.connect(lambda *_a: self._update_details())

        self.empty_label = QLabel(t("history.empty"))
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.details_title = QLabel(t("history.details"))
        self.details_meta = QLabel()
        self.details_meta.setWordWrap(True)
        self.details_text = QPlainTextEdit()
        self.details_text.setReadOnly(True)

        self.repeat_button = QPushButton(t("history.repeat"))
        self.copy_button = QPushButton(t("history.copy_answer"))
        self.delete_button = QPushButton(t("history.delete"))
        self.clear_button = QPushButton(t("history.clear_all"))
        self.repeat_button.clicked.connect(self._on_repeat)
        self.copy_button.clicked.connect(self._on_copy)
        self.delete_button.clicked.connect(self._on_delete)
        self.clear_button.clicked.connect(self._on_clear)

        buttons = QHBoxLayout()
        for b in (self.repeat_button, self.copy_button, self.delete_button):
            buttons.addWidget(b)
        buttons.addStretch(1)
        buttons.addWidget(self.clear_button)

        style.set_role(self.details_title, "title")
        style.set_role(self.details_meta, "muted")
        style.set_role(self.empty_label, "muted")
        style.mark_primary(self.repeat_button)
        buttons.setSpacing(style.SPACING)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(style.MARGIN, style.MARGIN, style.MARGIN, style.MARGIN)
        layout.setSpacing(style.SPACING)
        layout.addWidget(self.search_box)
        layout.addWidget(self.table, 3)
        layout.addWidget(self.empty_label)
        layout.addWidget(self.details_title)
        layout.addWidget(self.details_meta)
        layout.addWidget(self.details_text, 2)
        layout.addLayout(buttons)

        self.refresh()

    # -- helpers ----------------------------------------------------------------------------
    def current_record(self) -> HistoryRecord | None:
        rows = self.table.selectionModel().selectedRows()
        return self.model.record_at(rows[0].row()) if rows else None

    def _update_details(self) -> None:
        r = self.current_record()
        has = r is not None
        for b in (self.repeat_button, self.copy_button, self.delete_button):
            b.setEnabled(has)
        if r is None:
            self.details_meta.setText("")
            self.details_text.setPlainText("")
            return
        self.details_meta.setText(t("history.tokens", input=r.input_tokens, output=r.output_tokens))
        self.details_text.setPlainText(r.full)

    # -- public API -------------------------------------------------------------------------
    def refresh(self) -> None:
        keep = self.current_record()
        keep_id = keep.id if keep else None
        try:
            records = self._db.list(self.search_box.text().strip())
        except Exception:
            log.exception("history list failed")
            records = []
        self.model.set_records(records)
        self.empty_label.setVisible(not records)
        self.table.setVisible(bool(records))
        if keep_id is not None and self.model.row_of(keep_id) >= 0:
            self.table.selectRow(self.model.row_of(keep_id))
        self._update_details()

    def select_record(self, record_id: int) -> bool:
        """Select a record by id (clears the search filter when it hides the record)."""
        row = self.model.row_of(record_id)
        if row < 0:
            self._timer.stop()
            if self.search_box.text():
                self.search_box.blockSignals(True)
                self.search_box.clear()
                self.search_box.blockSignals(False)
            self.refresh()
            row = self.model.row_of(record_id)
        if row < 0:
            return False
        self.table.selectRow(row)
        self.table.scrollTo(self.model.index(row, 0))
        self._update_details()
        return True

    # -- actions ----------------------------------------------------------------------------
    def _on_repeat(self) -> None:
        r = self.current_record()
        if r is not None:
            self.repeat_requested.emit(r.prompt)

    def _on_copy(self) -> None:
        r = self.current_record()
        if r is not None:
            QGuiApplication.clipboard().setText(r.full)

    def _confirm(self, text: str) -> bool:
        answer = QMessageBox.question(self, t("history.title"), text)
        return answer == QMessageBox.StandardButton.Yes

    def _on_delete(self) -> None:
        r = self.current_record()
        if r is None or r.id is None or not self._confirm(t("history.delete_confirm")):
            return
        self._db.delete(r.id)
        self.refresh()

    def _on_clear(self) -> None:
        if not self._confirm(t("history.clear_confirm")):
            return
        self._db.clear()
        self.refresh()
