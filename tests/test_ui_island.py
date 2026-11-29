"""Island window: headless (QT_QPA_PLATFORM=offscreen), no Win32 styling, no real desktop."""

import os

os.environ["QT_QPA_PLATFORM"] = "offscreen"

import threading  # noqa: E402
import time  # noqa: E402

import pytest  # noqa: E402
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QEnterEvent, QFontMetrics  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from hotkey_agent.config import IslandCfg  # noqa: E402
from hotkey_agent.ui import anim  # noqa: E402
from hotkey_agent.ui import island as island_mod  # noqa: E402
from hotkey_agent.ui.island import (  # noqa: E402
    HistoryBrowser,
    Island,
    IslandState,
    format_elapsed,
    wrap_elide,
)

LONG = ("Відкрив Блокнот, надрукував текст листа, зберіг файл на робочому столі під назвою "
        "чернетка.txt і закрив усі зайві вікна, як ви просили, а потім перевірив результат ще раз")
LONG_PS = ("PowerShell: Get-ChildItem -Path C:\\Temp -Recurse -Filter *.log | Where-Object "
           "{ $_.LastWriteTime -lt (Get-Date).AddDays(-30) } | Remove-Item -Force -Verbose "
           "-ErrorAction SilentlyContinue; Write-Output 'done'") * 2


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture
def motion(monkeypatch):
    """Default: reduce motion ON (instant transitions); tests flip it with motion(False)."""
    state = {"reduce": True}
    monkeypatch.setattr(anim, "reduce_motion", lambda: state["reduce"])

    def set_reduce(value: bool) -> None:
        state["reduce"] = value
    set_reduce(True)
    return set_reduce


@pytest.fixture
def make(qapp, motion):
    created: list[Island] = []

    def _make(**cfg) -> Island:
        w = Island(IslandCfg(**cfg))
        created.append(w)
        return w
    yield _make
    for w in created:
        w.hide()
        w.deleteLater()
    qapp.processEvents()


@pytest.fixture
def isl(make):
    return make()


def recorder(signal):
    got: list = []
    signal.connect(lambda *a: got.append(a[0] if len(a) == 1 else a))
    return got


def key(widget, k):
    QTest.keyClick(widget, k)


def type_text(edit, text):
    # QTest.keyClicks asserts on non-ASCII characters (qasciikey.cpp), so insert like an IME would
    edit.insert(text)


def fits_max(w: Island) -> bool:
    return w.width() <= w._cfg.max_width and w.height() <= w._cfg.max_height


# ------------------------------------------------------------------------------------- pure helpers

def test_format_elapsed():
    assert format_elapsed(0) == "00:00"
    assert format_elapsed(75.9) == "01:15"
    assert format_elapsed(3600 + 5) == "60:05"
    assert format_elapsed(-3) == "00:00"


def test_history_browser_draft_restore():
    h = HistoryBrowser(["a", "b", "", "c"])
    assert h.down("draft") is None
    assert h.up("draft") == "c"
    assert h.up("c") == "b"
    assert h.up("b") == "a"
    assert h.up("a") is None          # oldest: stays
    assert h.down("a") == "b"
    assert h.down("b") == "c"
    assert h.down("c") == "draft"     # past the newest -> the draft
    assert h.down("draft") is None
    assert HistoryBrowser([]).up("x") is None


def test_wrap_elide_two_lines(qapp):
    font = island_mod._font(14)
    fm = QFontMetrics(font)
    lines = wrap_elide(LONG, font, 200, 2)
    assert len(lines) == 2
    assert all(fm.horizontalAdvance(s) <= 200 for s in lines)
    assert lines[-1].endswith("\u2026")
    assert wrap_elide("Готово", font, 200, 2) == ["Готово"]
    long_word = "x" * 300
    out = wrap_elide(long_word, font, 120, 3)
    assert len(out) == 3 and all(fm.horizontalAdvance(s) <= 120 for s in out)
    assert wrap_elide("a\nb", font, 120, 2) == ["a", "b"]
    assert wrap_elide("text", font, 0, 2) == []


def test_reduce_motion_zero_durations(motion):
    motion(True)
    assert anim.duration(anim.MORPH_MS) == 0
    motion(False)
    assert anim.duration(anim.MORPH_MS) == anim.MORPH_MS


def test_crossfade_phases():
    assert anim.crossfade(0.0) == (False, 1.0)
    assert anim.crossfade(0.25) == (False, 0.5)
    assert anim.crossfade(0.75) == (True, 0.5)
    assert anim.crossfade(1.0) == (True, 1.0)


# ------------------------------------------------------------------------------------------- input

def test_show_input_and_submit(isl):
    sub = recorder(isl.submitted)
    isl.show_input(["стара команда"])
    assert isl.state is IslandState.INPUT and isl.isVisible()
    assert isl.width() == 420 and isl.height() <= 120
    assert isl._edit.isVisible()
    key(isl._edit, Qt.Key.Key_Return)            # empty -> ignored
    assert sub == [] and isl.state is IslandState.INPUT
    type_text(isl._edit, "відкрий блокнот")
    key(isl._edit, Qt.Key.Key_Return)
    assert sub == ["відкрий блокнот"]
    assert isl.state is IslandState.RUNNING
    assert not isl._edit.isVisible()


def test_escape_dismisses(isl):
    dis = recorder(isl.dismissed)
    isl.show_input([])
    key(isl._edit, Qt.Key.Key_Escape)
    assert dis == [None] or len(dis) == 1
    assert isl.state is IslandState.HIDDEN and not isl.isVisible()


def test_up_down_history_and_edit_recalled(isl):
    sub = recorder(isl.submitted)
    isl.show_input(["перша", "друга", "третя"])
    type_text(isl._edit, "чернетка")
    key(isl._edit, Qt.Key.Key_Up)
    assert isl._edit.text() == "третя"
    key(isl._edit, Qt.Key.Key_Up)
    key(isl._edit, Qt.Key.Key_Up)
    key(isl._edit, Qt.Key.Key_Up)
    assert isl._edit.text() == "перша"
    key(isl._edit, Qt.Key.Key_Down)
    key(isl._edit, Qt.Key.Key_Down)
    assert isl._edit.text() == "третя"
    key(isl._edit, Qt.Key.Key_Down)
    assert isl._edit.text() == "чернетка"
    key(isl._edit, Qt.Key.Key_Up)
    type_text(isl._edit, " ще раз")           # editing a recalled entry
    key(isl._edit, Qt.Key.Key_Return)
    assert sub == ["третя ще раз"]


# ------------------------------------------------------------------------------------ state machine

def test_running_texts_and_timer(isl):
    isl.set_running("Відкриваю Блокнот…", "haiku", time.monotonic() - 65)
    assert isl.state is IslandState.RUNNING and isl.isVisible()
    texts = [x.text for x in isl._shown_view.texts]
    assert texts[0].startswith("Відкриваю")      # full or elided, depends on the available font
    fm = QFontMetrics(isl._f_main)
    assert fm.horizontalAdvance(texts[0]) <= isl._shown_view.texts[0].rect.width()
    assert any("haiku" in s for s in texts)
    assert isl._dynamic_text("timer") == "01:05"
    assert isl._tick.isActive()
    isl.set_step("Друкую текст")
    assert isl.state is IslandState.RUNNING
    assert isl._shown_view.texts[0].text.startswith("Друкую")


def test_set_step_never_leaves_interactive_states(isl):
    isl.set_running("крок", "haiku", time.monotonic())
    isl.set_question("Який файл?", ["a.txt", "b.txt"], False)
    isl.set_step("Маю запитання")
    assert isl.state is IslandState.QUESTION
    isl.set_paused(3)
    isl.set_step("інший крок")
    assert isl.state is IslandState.PAUSED
    isl.set_running("інший крок", "haiku", time.monotonic())
    assert isl.state is IslandState.RUNNING


def test_question_options_and_text(isl):
    ans = recorder(isl.answered)
    isl.set_running("крок", "haiku", time.monotonic())
    isl.set_question("Зберегти зміни?", ["Так", "Ні", "Скасувати"], True)
    assert isl.state is IslandState.QUESTION
    btns = [b for b in isl._option_btns if b.isVisible()]
    assert [b.text() for b in btns] == ["Так", "Ні", "Скасувати"]
    assert isl._answer.isVisible() and isl._btn_send.isVisible()
    QTest.mouseClick(btns[1], Qt.MouseButton.LeftButton)
    assert ans == ["Ні"] and isl.state is IslandState.RUNNING

    isl.set_question("Як назвати файл?", [], False)          # no options -> text field forced
    assert isl._answer.isVisible()
    QTest.mouseClick(isl._btn_send, Qt.MouseButton.LeftButton)   # empty -> ignored
    assert ans == ["Ні"]
    type_text(isl._answer, "звіт.txt")
    key(isl._answer, Qt.Key.Key_Return)
    assert ans == ["Ні", "звіт.txt"] and isl.state is IslandState.RUNNING

    isl.set_question("Ще раз?", [], True)
    type_text(isl._answer, "так")
    QTest.mouseClick(isl._btn_send, Qt.MouseButton.LeftButton)
    assert ans[-1] == "так"


def test_confirm_buttons_and_toggle(isl):
    got = recorder(isl.confirm_answered)
    isl.set_confirm("Видалити файл звіт.txt?")
    assert isl.state is IslandState.CONFIRM
    assert not isl._btn_toggle.isVisible()       # short text: nothing to expand
    QTest.mouseClick(isl._btn_yes, Qt.MouseButton.LeftButton)
    assert got == [True] and isl.state is IslandState.RUNNING

    isl.set_confirm(LONG_PS)
    assert isl._btn_toggle.isVisible()
    collapsed_lines = len(isl._shown_view.texts)
    h0 = isl.height()
    QTest.mouseClick(isl._btn_toggle, Qt.MouseButton.LeftButton)
    assert isl.state is IslandState.CONFIRM
    assert len(isl._shown_view.texts) > collapsed_lines
    assert isl.height() > h0 and fits_max(isl)
    assert isl._shown_view.texts[-1].text.endswith("\u2026")
    QTest.mouseClick(isl._btn_toggle, Qt.MouseButton.LeftButton)
    assert len(isl._shown_view.texts) == collapsed_lines
    QTest.mouseClick(isl._btn_no, Qt.MouseButton.LeftButton)
    assert got == [True, False]


def test_confirm_expands_more_with_bigger_max(make):
    w = make(max_height=220)
    w.set_confirm(LONG_PS)
    QTest.mouseClick(w._btn_toggle, Qt.MouseButton.LeftButton)
    assert len(w._shown_view.texts) > 3 and fits_max(w)


def test_paused_countdown_and_buttons(isl):
    res = recorder(isl.resume_clicked)
    can = recorder(isl.cancel_clicked)
    isl.set_running("крок", "haiku", time.monotonic())
    isl.set_paused(4)
    assert isl.state is IslandState.PAUSED
    assert isl._dynamic_text("countdown") == "Продовжу через 4 с"
    assert isl._tick.isActive()
    QTest.mouseClick(isl._btn_cancel, Qt.MouseButton.LeftButton)
    assert len(can) == 1 and isl.state is IslandState.PAUSED
    isl.set_paused(2.2)
    assert isl._btn_resume.isEnabled()
    assert isl._dynamic_text("countdown") == "Продовжу через 3 с"
    QTest.mouseClick(isl._btn_resume, Qt.MouseButton.LeftButton)
    assert len(res) == 1 and isl.state is IslandState.RUNNING


def test_paused_with_title_and_without_countdown(isl):
    from hotkey_agent.i18n import t

    isl.set_running("крок", "haiku", time.monotonic())
    isl.set_paused(4, title=t("island.tray_paused"), countdown=False)
    assert isl.state is IslandState.PAUSED
    items = isl._shown_view.texts
    assert len(items) == 1 and items[0].key != "countdown"
    elided = QFontMetrics(isl._f_title).elidedText("Агента призупинено", Qt.TextElideMode.ElideRight,
                                                   items[0].rect.width())
    assert items[0].text == elided
    # vertically centred (no second line under the title)
    assert abs(items[0].rect.center().y() - isl._layout.size.height() // 2) <= 1
    assert not isl._tick.isActive()
    assert isl._btn_resume.isVisible() and isl._btn_cancel.isVisible()
    # back to the normal user-input pause: default title and the countdown again
    isl.set_paused(3)
    items = isl._shown_view.texts
    assert [x.key for x in items] == ["", "countdown"]
    assert items[0].text == QFontMetrics(isl._f_title).elidedText(
        t("island.user_interrupted"), Qt.TextElideMode.ElideRight, items[0].rect.width())
    assert isl._tick.isActive()


def test_pause_countdown_ticks(isl, qapp):
    isl.set_paused(1.2)
    assert isl._dynamic_text("countdown") == "Продовжу через 2 с"
    QTest.qWait(400)
    assert isl._dynamic_text("countdown") == "Продовжу через 1 с"


def test_done_click_opens_history_and_macro(isl):
    hist = recorder(isl.open_history)
    mac = recorder(isl.save_macro)
    isl.set_done("Блокнот відкрито", 7, True)
    assert isl.state is IslandState.DONE
    assert isl._btn_macro.isVisible()
    QTest.mouseClick(isl._btn_macro, Qt.MouseButton.LeftButton)
    assert len(mac) == 1 and hist == []
    assert not isl._btn_macro.isVisible()        # offered once
    QTest.mouseClick(isl, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(30, 20))
    assert hist == [7]
    assert isl.state is IslandState.HIDDEN


def test_done_without_record_click_is_noop(isl):
    hist = recorder(isl.open_history)
    isl.set_done("Готово", None, False)
    QTest.mouseClick(isl, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(30, 20))
    assert hist == [] and isl.state is IslandState.DONE


def test_done_text_elided_to_two_lines(isl):
    isl.set_done(LONG * 3, 1, False)
    lines = [x.text for x in isl._shown_view.texts]
    assert len(lines) == 2 and lines[-1].endswith("\u2026")
    fm = QFontMetrics(isl._f_main)
    assert all(fm.horizontalAdvance(x.text) <= x.rect.width() for x in isl._shown_view.texts)


def test_done_auto_hide(make):
    w = make(answer_seconds=0.05)
    w.set_done("Готово", 1, False)
    assert w.isVisible()
    QTest.qWait(200)
    assert not w.isVisible() and w.state is IslandState.HIDDEN


def test_done_hover_holds_then_hides(make, monkeypatch):
    monkeypatch.setattr(island_mod, "LEAVE_GRACE_S", 0.05)
    w = make(answer_seconds=0.05)
    w.set_done("Готово", 1, False)
    p = QPointF(10, 10)
    QApplication.sendEvent(w, QEnterEvent(p, p, p))
    QTest.qWait(200)
    assert w.isVisible() and w.state is IslandState.DONE
    QApplication.sendEvent(w, QEvent(QEvent.Type.Leave))
    QTest.qWait(250)
    assert not w.isVisible()


def test_hover_during_auto_fade_cancels_it(make, motion):
    motion(False)
    w = make(answer_seconds=0.05)
    w.set_done("Готово", 1, False)
    QTest.qWait(150)                            # auto timer fired at 50 ms -> fading out now
    assert w.state is IslandState.HIDDEN and w.isVisible()
    p = QPointF(10, 10)
    QApplication.sendEvent(w, QEnterEvent(p, p, p))
    assert w.state is IslandState.DONE
    QTest.qWait(anim.FADE_OUT_MS + 100)
    assert w.isVisible() and w.windowOpacity() == pytest.approx(1.0)


def test_error_and_stopped_fade_out(make):
    w = make(answer_seconds=0.05)
    w.set_error("Не вдалося відкрити файл")
    assert w.state is IslandState.ERROR and w._shown_view.icon == "error"
    w.set_error("Зупинено", stopped=True)
    assert w._shown_view.icon == "stopped"
    QTest.qWait(200)
    assert not w.isVisible()


def test_hide_animated_stops_timers(isl):
    isl.set_running("крок", "haiku", time.monotonic())
    isl.hide_animated()
    assert not isl.isVisible() and isl.state is IslandState.HIDDEN
    assert not isl._tick.isActive() and not isl._spinner.running
    assert isl.interactive_rects() == [] and isl.interactive_rects_snapshot() == []


# ------------------------------------------------------------------------------------- size limits

@pytest.mark.parametrize("cfg", [{}, {"max_width": 300, "max_height": 80}, {"max_width": 600, "max_height": 200}])
def test_size_never_exceeds_max(make, cfg):
    w = make(**cfg)
    w.show_input(["x"])
    assert fits_max(w)
    w.set_running(LONG, "opus", time.monotonic())
    assert fits_max(w)
    w.set_question(LONG, ["варіант один", "варіант два", "три", "чотири", "п'ять"], True)
    assert fits_max(w)
    w.set_confirm(LONG_PS)
    if w._btn_toggle.isVisible():
        QTest.mouseClick(w._btn_toggle, Qt.MouseButton.LeftButton)
    assert fits_max(w)
    w.set_paused(4)
    assert fits_max(w)
    w.set_done(LONG, 3, True)
    assert fits_max(w)
    w.set_error(LONG)
    assert fits_max(w)


def test_controls_inside_window(isl):
    isl.set_question(LONG, ["a", "b"], True)
    for c in isl._visible_controls:
        assert isl.rect().contains(c.geometry())


# ----------------------------------------------------------------------------------------- motion

def test_animated_morph_reaches_target(isl, motion):
    motion(False)
    isl.show_input([])
    assert isl._tween.running
    QTest.qWait(anim.FADE_IN_MS + 150)
    assert not isl._tween.running
    assert isl.size().width() == 420 and isl.windowOpacity() == pytest.approx(1.0)
    type_text(isl._edit, "x")
    key(isl._edit, Qt.Key.Key_Return)
    assert isl._tween.running and isl._effect is not None     # geometry + cross-fade
    assert isl._spinner.running
    QTest.qWait(anim.MORPH_MS + 150)
    assert not isl._tween.running and isl._effect is None
    assert isl.width() == min(island_mod.RUNNING_W, 420)
    assert isl._radius == pytest.approx(isl.height() / 2)
    assert isl._shown_view.icon == "spinner"
    isl.set_paused(3)
    QTest.qWait(anim.MORPH_MS + 100)
    assert not isl._spinner.running


def test_reduce_motion_static_indicator(isl, motion):
    motion(True)
    isl.set_running("крок", "haiku", time.monotonic())
    assert not isl._tween.running
    assert not isl._spinner.running
    assert isl._shown_view.icon == "dot"


# ------------------------------------------------------------------------------- interactive rects

def test_interactive_rects_in_button_states(isl):
    assert isl.interactive_rects() == []
    states = [
        lambda: isl.set_question("?", ["a", "b"], True),
        lambda: isl.set_confirm("Видалити?"),
        lambda: isl.set_paused(3),
        lambda: isl.set_done("ok", 1, True),
    ]
    for apply in states:
        apply()
        rects = isl.interactive_rects()
        assert rects and all(not r.isEmpty() for r in rects)
        snap = isl.interactive_rects_snapshot()
        assert snap == [(r.left(), r.top(), r.left() + r.width(), r.top() + r.height()) for r in rects]
        # offscreen: dpr 1 -> physical == logical geometry
        g = isl.geometry()
        assert snap[0] == (g.x(), g.y(), g.x() + g.width(), g.y() + g.height())


def test_snapshot_thread_safety(isl, qapp):
    stop = threading.Event()
    errors: list[BaseException] = []
    seen: list[int] = []

    def reader() -> None:
        try:
            while not stop.is_set():
                snap = isl.interactive_rects_snapshot()
                for r in snap:
                    assert isinstance(r, tuple) and len(r) == 4
                    assert all(isinstance(v, int) for v in r)
                    assert r[2] > r[0] and r[3] > r[1]
                seen.append(len(snap))
                isl.has_focus()
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=reader) for _ in range(3)]
    for th in threads:
        th.start()
    try:
        for i in range(40):
            isl.set_running(f"крок {i}", "haiku", time.monotonic())
            isl.set_question("?", ["a"], i % 2 == 0)
            isl.set_done("ok", i, i % 3 == 0)
            if i % 5 == 0:
                isl.hide_animated()
            qapp.processEvents()
    finally:
        stop.set()
        for th in threads:
            th.join(5)
    assert not errors
    assert seen


def test_has_focus_is_bool(isl):
    assert isl.has_focus() is False
    isl.show_input([])
    assert isinstance(isl.has_focus(), bool)


def test_offscreen_skips_win32(isl, monkeypatch):
    assert isl._native is False
    called = []
    monkeypatch.setattr(isl, "_restore_foreground", lambda: called.append(1))
    isl.show_input([])
    key(isl._edit, Qt.Key.Key_Escape)
    assert isl.state is IslandState.HIDDEN


def test_coordinate_mapping_roundtrip():
    origin, scale = (1920, -200), 1.5
    lx, ly = island_mod.phys_to_logical(1920 + 300, -200 + 150, origin, scale)
    assert (lx, ly) == (1920 + 200, -200 + 100)
    assert island_mod.logical_to_phys(lx, ly, origin, scale) == (1920 + 300, -200 + 150)
