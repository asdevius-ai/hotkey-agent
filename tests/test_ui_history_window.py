import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from hotkey_agent.history import HistoryDB, HistoryRecord  # noqa: E402
from hotkey_agent.ui import history_window as hw  # noqa: E402
from hotkey_agent.ui.history_window import HistoryWindow  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def db(tmp_path):
    d = HistoryDB(tmp_path / "h.db")
    d.add(HistoryRecord(prompt="open notepad", short="done", full="full notepad answer"))
    d.add(HistoryRecord(prompt="weather in Kyiv", short="sunny", full="full weather", status="error"))
    yield d
    d.close()


@pytest.fixture
def win(app, db):
    w = HistoryWindow(db)
    yield w
    w.close()


def _ids(w):
    return [w.model.record_at(i).id for i in range(w.model.rowCount())]


def test_lists_all(win):
    assert win.model.rowCount() == 2
    assert not win.repeat_button.isEnabled()


def test_search(win):
    win.search_box.setText("weather")
    win.refresh()  # debounce timer is not awaited in tests
    assert win.model.rowCount() == 1
    assert win.model.record_at(0).prompt == "weather in Kyiv"


def test_search_is_debounced(win):
    win.search_box.setText("notepad")
    assert win._timer.isActive()
    assert win._timer.interval() == hw.SEARCH_DEBOUNCE_MS == 250
    assert win.model.rowCount() == 2


def test_select_shows_details_and_copy(win):
    rid = _ids(win)[0]
    assert win.select_record(rid)
    rec = win.current_record()
    assert win.details_text.toPlainText() == rec.full
    win.copy_button.click()
    assert QGuiApplication.clipboard().text() == rec.full


def test_repeat_signal(win):
    got = []
    win.repeat_requested.connect(got.append)
    win.select_record(_ids(win)[0])
    prompt = win.current_record().prompt
    win.repeat_button.click()
    assert got == [prompt]


def test_select_record_clears_filter(win):
    win.search_box.setText("weather")
    win.refresh()
    other = next(i for i in _ids(win.__class__(win._db)) if i not in _ids(win))
    assert win.select_record(other)
    assert win.search_box.text() == ""
    assert win.current_record().id == other


def test_select_unknown(win):
    assert win.select_record(99999) is False


def test_delete_confirm_yes_and_no(win, db, monkeypatch):
    win.select_record(_ids(win)[0])
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.No)
    win.delete_button.click()
    assert db.count() == 2
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    win.delete_button.click()
    assert db.count() == 1
    assert win.model.rowCount() == 1


def test_clear(win, db, monkeypatch):
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.No)
    win.clear_button.click()
    assert db.count() == 2
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    win.clear_button.click()
    assert db.count() == 0
    assert win.model.rowCount() == 0
    assert not win.empty_label.isHidden()
