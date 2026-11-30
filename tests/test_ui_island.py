"""Island window: headless (QT_QPA_PLATFORM=offscreen), no Win32 styling, no real desktop."""

import os

os.environ["QT_QPA_PLATFORM"] = "offscreen"

import re  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402

import pytest  # noqa: E402
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QEnterEvent, QFontMetrics  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from hotkey_agent.config import IslandCfg  # noqa: E402
from hotkey_agent.ui import anim, theme  # noqa: E402
from hotkey_agent.ui import island as island_mod  # noqa: E402
from hotkey_agent.ui import mascot as mascot_mod  # noqa: E402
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
def make(qapp, motion, monkeypatch):
    monkeypatch.setattr(mascot_mod, "user_mascot_dir", lambda: None)   # built-in mascot, no user files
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


def wait_for(cond, timeout_ms: int = 2000) -> bool:
    """Poll ``cond`` while processing events (QTest.qWaitFor is not exposed by PySide6)."""
    deadline = time.monotonic() + timeout_ms / 1000.0
    while time.monotonic() < deadline:
        if cond():
            return True
        QTest.qWait(10)
    return bool(cond())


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
    max_h = max(w._cfg.max_height, island_mod.EXPANDED_MAX_H) if w.expanded else w._cfg.max_height
    return w.width() <= w._cfg.max_width and w.height() <= max_h


def fits_expanded(w: Island) -> bool:
    return (w.width() <= w._cfg.max_width
            and w.height() <= max(w._cfg.max_height, island_mod.EXPANDED_MAX_H))


def _dbl_ms() -> int:
    from PySide6.QtGui import QGuiApplication
    return QGuiApplication.styleHints().mouseDoubleClickInterval()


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
    btn_top = isl._btn_resume.geometry().top()
    if btn_top > items[0].rect.bottom():
        # stacked (title too wide for one row): the title is never elided, buttons sit under it
        assert items[0].text == "Агента призупинено"
    else:
        # one row: vertically centred (no second line under the title)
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


def test_done_double_click_opens_history_and_macro(isl):
    hist = recorder(isl.open_history)
    mac = recorder(isl.save_macro)
    isl.set_done("Блокнот відкрито", 7, True)
    assert isl.state is IslandState.DONE
    assert isl._btn_macro.isVisible()
    QTest.mouseClick(isl._btn_macro, Qt.MouseButton.LeftButton)
    assert len(mac) == 1 and hist == []
    assert not isl._btn_macro.isVisible()        # offered once
    QTest.mouseDClick(isl, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(30, 20))
    assert hist == [7]
    assert isl.state is IslandState.HIDDEN


def test_done_without_record_click_is_noop(isl):
    hist = recorder(isl.open_history)
    isl.set_done("Готово", None, False)
    QTest.mouseClick(isl, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(30, 20))
    QTest.mouseDClick(isl, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(30, 20))
    QTest.qWait(_dbl_ms() + 100)
    assert hist == [] and isl.state is IslandState.DONE
    assert not isl.expanded                       # nothing more to show: a click does not expand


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
    assert wait_for(lambda: not w.isVisible() and w.state is IslandState.HIDDEN, 2000)


def test_done_hover_holds_then_hides(make, monkeypatch):
    monkeypatch.setattr(island_mod, "LEAVE_GRACE_S", 0.05)
    w = make(answer_seconds=0.05)
    w.set_done("Готово", 1, False)
    p = QPointF(10, 10)
    QApplication.sendEvent(w, QEnterEvent(p, p, p))
    QTest.qWait(200)                            # negative check: must stay up while hovered
    assert w.isVisible() and w.state is IslandState.DONE
    QApplication.sendEvent(w, QEvent(QEvent.Type.Leave))
    assert wait_for(lambda: not w.isVisible(), 2000)


def test_hover_during_auto_fade_cancels_it(make, motion):
    motion(False)
    w = make(answer_seconds=0.05)
    w.set_done("Готово", 1, False)
    assert wait_for(lambda: w.state is IslandState.HIDDEN, 2000)   # auto timer fired -> fading out
    assert w.state is IslandState.HIDDEN and w.isVisible()
    p = QPointF(10, 10)
    QApplication.sendEvent(w, QEnterEvent(p, p, p))
    assert w.state is IslandState.DONE
    assert wait_for(lambda: not w._tween.running and w.windowOpacity() == pytest.approx(1.0), 2000)
    assert w.isVisible()


def test_error_and_stopped_fade_out(make):
    w = make(answer_seconds=0.05)
    w.set_error("Не вдалося відкрити файл")
    assert w.state is IslandState.ERROR and w._shown_view.icon == "mascot"
    assert w._shown_view.mood == "error"
    w.set_error("Зупинено", stopped=True)
    assert w._shown_view.texts[0].text == "Зупинено"
    assert wait_for(lambda: not w.isVisible(), 2000)


def test_hide_animated_stops_timers(isl):
    isl.set_running("крок", "haiku", time.monotonic())
    isl.hide_animated()
    assert not isl.isVisible() and isl.state is IslandState.HIDDEN
    assert not isl._tick.isActive() and not isl._loop.running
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
    assert wait_for(lambda: not isl._tween.running, 2000)
    assert isl.size().width() == 420 and isl.windowOpacity() == pytest.approx(1.0)
    type_text(isl._edit, "x")
    key(isl._edit, Qt.Key.Key_Return)
    assert isl._tween.running and isl._effect is not None     # geometry + cross-fade
    assert isl._loop.running
    assert wait_for(lambda: not isl._tween.running and isl._effect is None, 2000)
    assert isl.width() == min(island_mod.RUNNING_W, 420)
    assert isl._radius == pytest.approx(min(theme.RADIUS_ISLAND, isl.height() / 2))
    assert (isl._shown_view.icon, isl._shown_view.mood) == ("mascot", "thinking")   # step "Думаю…"
    isl.set_step("Відкриваю Блокнот…")
    assert isl._shown_view.mood == "working" and isl._loop.running
    isl.set_paused(3)
    assert wait_for(lambda: not isl._tween.running, 2000)
    assert isl._shown_view.mood == "paused" and isl._loop.running     # the countdown ring drains
    isl.set_question("?", ["a"], False)
    assert not isl._loop.running


def test_reduce_motion_static_indicator(isl, motion):
    motion(True)
    isl.set_running("крок", "haiku", time.monotonic())
    assert not isl._tween.running
    assert not isl._loop.running
    assert isl._shown_view.icon == "mascot"                     # still drawn, just not moving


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


# ------------------------------------------------------------------ stale widgets (regression) / walk

PROMPT = "відкрий калькулятор і порахуй 12345 помножити на 678 і покажи результат у великому вікні"
LONG_STEP = "Відкриваю Калькулятор і рахую дуже довгий вираз у вікні з довгою назвою документа"


def settle(w: Island) -> None:
    """Finish every running transition now (deterministic, no waiting)."""
    for _ in range(3):
        w._tween.finish()
        w._pop.finish()


def visible_controls(w: Island) -> set[int]:
    return {id(c) for c in w._all_controls if c.isVisible()}


def visible_children(w: Island) -> list:
    return [c for c in w.findChildren(QWidget) if c.isVisible() and c is not w._body]


def allowed_controls(w: Island) -> set[int]:
    s = w.state
    if s is IslandState.INPUT:
        ws = [w._edit]
    elif s is IslandState.QUESTION:
        ws = [*w._option_btns[:len(w._options)], w._answer, w._btn_send]
    elif s is IslandState.CONFIRM:
        ws = [w._btn_yes, w._btn_no, w._btn_toggle]
    elif s is IslandState.PAUSED:
        ws = [w._btn_resume, w._btn_cancel]
    elif s is IslandState.DONE:
        ws = [w._btn_macro] + ([w._full_view, w._btn_toggle] if w.expanded else [])
    else:                                   # RUNNING / ERROR / HIDDEN
        ws = []
    return {id(c) for c in ws}


def required_controls(w: Island) -> set[int]:
    s = w.state
    ws = {IslandState.INPUT: [w._edit], IslandState.PAUSED: [w._btn_resume, w._btn_cancel],
          IslandState.CONFIRM: [w._btn_yes, w._btn_no]}.get(s, [])
    if s is IslandState.DONE and w._offer_macro:
        ws = [w._btn_macro]
    if s is IslandState.DONE and w.expanded:
        ws = [*ws, w._full_view, w._btn_toggle]
    if s is IslandState.QUESTION:
        ws = list(w._option_btns[:len(w._options)]) + ([w._answer, w._btn_send] if w._allow_text else [])
    return {id(c) for c in ws}


def assert_only_current_widgets(w: Island) -> None:
    if w.state is IslandState.HIDDEN:
        assert not w.isVisible()
        assert all(c.isHidden() for c in w._all_controls)     # explicit reset, nothing survives a hide
        return
    assert w.isVisible()
    assert w._shown_view.kind is w.state                       # settled: painting matches the state
    vis = visible_controls(w)
    assert vis <= allowed_controls(w), w.state
    assert required_controls(w) <= vis, w.state
    assert {id(c) for c in w._visible_controls} == vis
    assert fits_max(w)
    win = w.rect()
    for c in w._all_controls:
        if c.isVisible():
            assert win.contains(c.geometry()), (w.state, c)
    for item in w._shown_view.texts:
        assert win.contains(item.rect), (w.state, item.text)
        if not item.key:
            assert QFontMetrics(item.font).horizontalAdvance(item.text) <= item.rect.width() + 1
    assert w.windowOpacity() == pytest.approx(1.0)
    assert w._content_opacity == pytest.approx(1.0) and w._effect is None


def assert_running_shows_step(w: Island, step: str) -> None:
    assert w.state is IslandState.RUNNING and w._shown_view.kind is IslandState.RUNNING
    first = w._shown_view.texts[0]
    assert first.text == QFontMetrics(first.font).elidedText(step, Qt.TextElideMode.ElideRight,
                                                            first.rect.width())
    assert visible_children(w) == []                           # no line edit, no stale button


@pytest.mark.parametrize("animated", [False, True])
def test_regression_no_stale_widgets_after_done_then_new_task(isl, motion, animated):
    """Real screenshot bug: after a DONE with "Зберегти як макрос", the next task showed the old button
    and the left-clipped prompt (the input line edit) in the running view."""
    motion(not animated)
    isl.set_done("Готово", 5, True)
    settle(isl)
    assert isl._btn_macro.isVisible()
    isl.hide_animated()
    settle(isl)
    assert not isl.isVisible()
    isl.show_input(["стара"])
    assert not isl._btn_macro.isVisible()                      # also while it is still appearing
    settle(isl)
    assert visible_controls(isl) == {id(isl._edit)}            # the macro button did not come back
    type_text(isl._edit, PROMPT)
    key(isl._edit, Qt.Key.Key_Return)
    assert isl._edit.cursorPosition() == 0                     # fading-out prompt shows its start
    isl.set_running(LONG_STEP, "haiku", time.monotonic())
    settle(isl)
    assert_running_shows_step(isl, LONG_STEP)
    assert isl._shown_view.texts[0].text.endswith("…")    # elided at the RIGHT
    assert not isl._btn_macro.isVisible() and not isl._edit.isVisible()
    assert all(PROMPT[4:30] not in x.text for x in isl._shown_view.texts)


def test_regression_auto_hidden_done_then_hotkey(make, motion):
    motion(False)
    w = make(answer_seconds=0.05)
    w.set_done("Готово", 5, True)
    assert wait_for(lambda: not w.isVisible(), 3000)    # auto-hide fade finished
    w.show_input([])
    assert not w._btn_macro.isVisible()
    settle(w)
    assert_only_current_widgets(w)


def test_hide_during_crossfade_leaves_nothing_behind(isl, motion):
    motion(False)
    isl.set_done("Готово", 5, True)
    settle(isl)
    isl.show_input([])
    settle(isl)
    type_text(isl._edit, PROMPT)
    key(isl._edit, Qt.Key.Key_Return)                          # INPUT -> RUNNING cross-fade starts
    assert isl._shown_view.kind is IslandState.INPUT           # swap happens at the midpoint, not before
    isl.hide_animated()                                        # e.g. kill switch before the midpoint
    settle(isl)
    assert_only_current_widgets(isl)
    isl.set_running("Крок", "haiku", time.monotonic())
    settle(isl)
    assert_running_shows_step(isl, "Крок")


def test_hover_cancel_of_interrupted_fade_shows_current_view(make, motion):
    motion(False)
    w = make(answer_seconds=0.05)
    w.set_running("Крок", "haiku", time.monotonic())
    settle(w)
    w.set_done("Готово", 1, True)                             # cross-fade RUNNING -> DONE, not settled
    w.hide_animated()
    w._auto_fade = True                                        # as if the done timer started the fade
    p = QPointF(10, 10)
    QApplication.sendEvent(w, QEnterEvent(p, p, p))
    settle(w)
    assert w.state is IslandState.DONE
    assert_only_current_widgets(w)


def _walk(isl: Island, fast: bool):
    """input -> running -> question -> running -> confirm -> running -> paused -> running -> done ->
    hidden -> input -> running -> question -> running -> error -> hidden -> input -> hidden ->
    paused (tray) -> running -> error (stopped) -> done (no macro)."""
    from hotkey_agent.i18n import t

    def click(btn):
        if fast:
            btn.click()                                        # works mid-animation too
        else:
            QTest.mouseClick(btn, Qt.MouseButton.LeftButton)

    def submit():
        type_text(isl._edit, PROMPT)
        key(isl._edit, Qt.Key.Key_Return)

    yield lambda: isl.show_input(["a", "b"])
    yield submit
    yield lambda: isl.set_running("Відкриваю Калькулятор", "haiku", time.monotonic())
    yield lambda: isl.set_question("Який режим?", ["Звичайний", "Інженерний"], True)
    yield lambda: click(isl._option_btns[1])
    yield lambda: isl.set_confirm(LONG_PS)
    yield lambda: click(isl._btn_toggle)
    yield lambda: click(isl._btn_yes)
    yield lambda: isl.set_paused(3)
    yield lambda: click(isl._btn_resume)
    yield lambda: isl.set_step("Друкую 12345*678")
    yield lambda: isl.set_done("Результат: 8 369 910", 9, True, full="Результат: 8 369 910. " + LONG)
    yield lambda: isl.set_expanded(True)
    yield lambda: click(isl._btn_toggle)                      # "Згорнути"
    yield lambda: isl.set_expanded(True)
    yield isl.hide_animated
    yield lambda: isl.show_input(["a"])
    yield submit
    yield lambda: isl.set_running(LONG, "opus", time.monotonic())
    yield lambda: isl.set_question("Як назвати файл?", [], False)
    yield lambda: isl.set_running(LONG, "opus", time.monotonic())
    yield lambda: isl.set_error("Не вдалося знайти вікно")
    yield isl.hide_animated
    yield lambda: isl.show_input([])
    yield lambda: key(isl._edit, Qt.Key.Key_Escape)
    yield lambda: isl.set_paused(0, title=t("island.tray_paused"), countdown=False)
    yield lambda: isl.set_running("Продовжую", "haiku", time.monotonic())
    yield lambda: isl.set_error("Зупинено", stopped=True)
    yield lambda: isl.set_done("Готово", None, False)


@pytest.mark.parametrize("mode", ["instant", "animated", "animated-rapid"])
@pytest.mark.parametrize("cfg", [{}, {"max_width": 300, "max_height": 80},
                                 {"max_width": 240, "max_height": 80},     # config minimum
                                 {"max_width": 900, "max_height": 400}])
def test_state_walk_only_current_widgets_visible(make, motion, mode, cfg):
    motion(mode == "instant")
    w = make(**cfg)
    for step in _walk(w, fast=mode == "animated-rapid"):
        step()
        if mode != "animated-rapid":
            settle(w)
            assert_only_current_widgets(w)
            if w.state is IslandState.RUNNING:
                assert_running_shows_step(w, w._step)
        else:                                                  # max respected mid-animation as well
            assert fits_max(w) or (w._tween.running and fits_expanded(w))   # (collapsing answer)
    settle(w)
    assert_only_current_widgets(w)
    assert w.state is IslandState.DONE


def test_morph_spring_stays_within_max_and_anchored(isl, motion):
    motion(False)
    isl.show_input([])
    settle(isl)
    center = isl.geometry().center().x()
    type_text(isl._edit, "x")
    key(isl._edit, Qt.Key.Key_Return)
    tw = isl._tw
    assert tw["spring"]
    widths = []
    for i in range(0, 101, 5):                                 # sample the curve deterministically
        isl._on_tween_step(i / 100)
        g = isl.geometry()
        widths.append(g.width())
        assert fits_max(isl)
        assert abs(g.center().x() - center) <= 1
        assert g.y() == tw["rect_to"].y()
    assert min(widths) < tw["rect_to"].width()                  # the spring overshoots slightly ...
    assert widths[-1] == tw["rect_to"].width()                  # ... and lands exactly


def test_tween_has_no_spurious_end_frame(qapp):
    seen: list[float] = []
    tw = anim.Tween(qapp, seen.append)
    tw.start(200)
    tw.finish()
    seen.clear()
    tw.start(200)                                              # restart a finished animation
    assert all(v < 0.5 for v in seen), seen                    # used to emit 1.0 first (snap to end)
    tw.stop()


def test_content_crossfade_is_continuous_and_swaps_at_midpoint(isl, motion):
    motion(False)
    isl.set_running("Крок", "haiku", time.monotonic())
    settle(isl)
    isl.set_question("Так чи ні?", ["Так", "Ні"], False)
    assert isl._effect is not None
    ops = []
    for i in range(0, 101, 2):
        isl._on_tween_step(i / 100)
        ops.append(isl._content_opacity)
        if isl._shown_view.kind is IslandState.RUNNING:
            assert not any(b.isVisible() for b in isl._option_btns)
    assert isl._shown_view.kind is IslandState.QUESTION
    assert min(ops) == pytest.approx(0.0, abs=0.1) and ops[-1] == pytest.approx(1.0)
    assert all(abs(a - b) <= 0.2 for a, b in zip(ops, ops[1:], strict=False))   # no jumps
    settle(isl)
    assert isl._effect is None


def test_interrupted_crossfade_continues_from_current_opacity(isl, motion):
    motion(False)
    isl.set_running("Крок", "haiku", time.monotonic())
    settle(isl)
    isl.set_question("?", ["a"], False)
    isl._on_tween_step(0.15)                                   # old content partly faded out
    o = isl._content_opacity
    assert 0.0 < o < 1.0
    isl.set_confirm("Видалити?")                               # new target mid-way
    isl._on_tween_step(0.0)
    assert isl._content_opacity == pytest.approx(o, abs=0.02)  # no flash back to full opacity


def test_hide_fades_and_slides_up(isl, motion):
    motion(False)
    isl.set_done("Готово", 1, False)
    settle(isl)
    g0 = isl.geometry()
    isl.hide_animated()
    isl._on_tween_step(0.5)
    assert isl.geometry().y() < g0.y() and isl.windowOpacity() < 1.0
    assert isl.geometry().y() >= g0.y() - anim.HIDE_SLIDE_PX
    settle(isl)
    assert not isl.isVisible() and isl.windowOpacity() == pytest.approx(1.0)


def test_done_icon_pops_in(isl, motion):
    motion(False)
    isl.set_running("Крок", "haiku", time.monotonic())
    settle(isl)
    isl.set_done("Готово", 1, False)
    isl._tween.finish()                                         # view swapped -> pop started
    assert isl._pop.running and isl._icon_scale < 1.0
    isl._pop.finish()
    assert isl._icon_scale == pytest.approx(1.0)
    motion(True)
    isl.set_error("Помилка")
    assert not isl._pop.running and isl._icon_scale == pytest.approx(1.0)


def test_running_pulse_loop_only_while_running(isl, motion):
    motion(False)
    isl.set_running("Крок", "haiku", time.monotonic())
    assert isl._loop.running
    isl.set_question("?", ["a"], False)
    assert not isl._loop.running                               # idle: nothing animates
    isl.set_done("ok", 1, False)
    settle(isl)
    assert isl._loop.running                                   # the short "done" hop ...
    assert wait_for(lambda: not isl._loop.running, 3000)       # ... then nothing animates
    assert not isl._tween.running and not isl._pop.running


def test_pause_ring_drains_and_stops(isl, motion):
    motion(False)
    isl.set_paused(0.3)
    settle(isl)
    assert isl._shown_view.mood == "paused" and isl._loop.running
    f0 = isl._pause_fraction()
    assert wait_for(lambda: isl._pause_fraction() < f0, 2000)
    assert wait_for(lambda: isl._pause_fraction() == 0.0 and not isl._loop.running, 3000)
    isl.set_paused(5, countdown=False)                         # tray pause: no ring, no loop
    assert not isl._loop.running
    motion(True)
    isl.set_paused(3)
    assert not isl._loop.running and isl._tick.isActive()      # reduce motion: steps once a second


def test_running_row_layout_pill_and_timer_baseline(isl):
    isl.set_running("Крок", "sonnet", time.monotonic())
    texts = isl._shown_view.texts
    pill = next(x for x in texts if x.pill)
    timer = next(x for x in texts if x.key == "timer")
    assert pill.text == "sonnet" and pill.color == island_mod.TEXT_MUTED
    assert timer.color == island_mod.TEXT_MUTED
    assert (pill.rect.top(), pill.rect.height()) == (timer.rect.top(), timer.rect.height())
    assert pill.font == timer.font                              # same font + same row -> same baseline
    assert timer.rect.left() > pill.rect.right()
    assert texts[0].rect.left() == pill.rect.left() >= island_mod.PAD_X + island_mod.ICON


def test_palette_uses_theme_tokens(isl):
    assert theme.qcolor(theme.SURFACE, theme.SURFACE_ALPHA) == island_mod.BG
    assert theme.qcolor(theme.SURFACE_BORDER) == island_mod.EDGE
    assert theme.qcolor(theme.ACCENT) == island_mod.ACCENT
    assert theme.qcolor(theme.TEXT) == island_mod.TEXT
    assert theme.qcolor(theme.TEXT_MUTED) == island_mod.TEXT_MUTED
    assert isl._btn_yes._bg == island_mod.ACCENT and isl._btn_no._bg == island_mod.RAISED
    assert theme.ACCENT in isl._answer.styleSheet() and theme.SURFACE_RAISED in isl._answer.styleSheet()
    assert island_mod.FONT_FAMILIES == [theme.FONT_FAMILY, theme.FONT_FALLBACK]
    isl.show_input([])
    assert isl._radius == pytest.approx(theme.RADIUS_INPUT)
    isl.set_done("ok", 1, False)
    assert isl._radius == pytest.approx(min(theme.RADIUS_ISLAND, isl.height() / 2))
    with open(island_mod.__file__, encoding="utf-8") as fh:
        code = fh.read().split('"""', 2)[2]                     # skip the module docstring
    assert not re.search(r"QColor\(\s*\d", code)                # no hard-coded RGB colours
    assert not re.search(r"#[0-9a-fA-F]{6}\b", code)


def test_button_hover_blends(isl, motion):
    motion(False)
    isl.set_paused(3)
    settle(isl)
    b = isl._btn_resume
    p = QPointF(5, 5)
    QApplication.sendEvent(b, QEnterEvent(p, p, p))
    assert b._hover.running and b._hover.target == 1.0
    assert wait_for(lambda: not b._hover.running, 2000)
    assert b._hover.value == pytest.approx(1.0)
    b.hide()
    assert b._hover.value == 0.0                               # never comes back looking hovered
    motion(True)
    b.show()
    QApplication.sendEvent(b, QEnterEvent(p, p, p))
    assert b._hover.value == 1.0                               # reduce motion: instant


def test_reduce_motion_all_durations_zero(motion):
    motion(True)
    for ms in (anim.MORPH_MS, anim.STATE_MS, anim.HIDE_MS, anim.BUTTON_MS):
        assert anim.duration(ms) == 0
    assert anim.MORPH_MS == theme.ANIM_MORPH_MS and anim.STATE_MS == theme.ANIM_STATE_MS
    assert anim.HIDE_MS == theme.ANIM_HIDE_MS and anim.PULSE_MS == theme.ANIM_PULSE_MS
    assert anim.BUTTON_MS == theme.ANIM_BUTTON_MS


def test_paused_layout_one_row_or_stacked(make):
    from hotkey_agent.i18n import t

    wide = make(max_width=1200)
    wide.set_paused(3)
    items = wide._shown_view.texts
    assert items[0].text == t("island.user_interrupted")                # fits beside the buttons
    assert wide._btn_resume.geometry().top() < items[0].rect.bottom()  # one row
    narrow = make(max_width=240, max_height=200)
    narrow.set_paused(3)
    items = narrow._shown_view.texts
    assert narrow._btn_resume.geometry().top() > items[-1].rect.bottom()   # buttons under the text
    assert fits_max(narrow)
    for c in (narrow._btn_resume, narrow._btn_cancel):
        assert narrow.rect().contains(c.geometry())
    low = make(max_width=240, max_height=80)                           # no room for a second row
    low.set_paused(3)
    assert fits_max(low) and low.height() == island_mod.PAUSED_H


def test_every_state_paints(isl, motion):
    """Smoke: every view (incl. the focus ring and mid-animation frames) paints without errors."""
    motion(False)
    isl.show_input([])
    isl._focus = True
    assert not isl.grab().isNull()
    isl._focus = False
    for apply in (lambda: isl.set_running("Крок", "haiku", time.monotonic()),
                  lambda: isl.set_question("?", ["a"], True), lambda: isl.set_confirm("Видалити?"),
                  lambda: isl.set_paused(3), lambda: isl.set_paused(3, countdown=False),
                  lambda: isl.set_done("ok", 1, True), lambda: isl.set_error("x"),
                  lambda: isl.set_error("x", stopped=True)):
        apply()
        isl._on_tween_step(0.3)
        assert not isl.grab().isNull()
        settle(isl)
        assert not isl.grab().isNull()


def _lum(c):
    def ch(v):
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
    return 0.2126 * ch(c.redF()) + 0.7152 * ch(c.greenF()) + 0.0722 * ch(c.blueF())


def _contrast(a, b):
    hi, lo = sorted((_lum(a), _lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_primary_button_states_keep_contrast(isl):
    for b in (isl._btn_send, isl._btn_yes, isl._btn_resume):
        assert b._fg == island_mod.ON_COLOR and b._fg_hover == island_mod.ON_COLOR
        for bg in (b._bg, b._bg_hover, b._bg_pressed):
            assert _contrast(b._fg, bg) >= 4.5


@pytest.mark.parametrize("prior", ["done", "error", "running"])
def test_show_input_from_other_view_is_instant_and_focused(isl, motion, prior):
    motion(False)
    if prior == "done":
        isl.set_done("Готово", 1, False)
    elif prior == "error":
        isl.set_error("Помилка")
    else:
        isl.set_running("Крок", "sonnet", time.monotonic())
    settle(isl)
    isl.show_input([])
    assert isl.state is IslandState.INPUT
    assert isl._edit.isVisible()
    assert isl._edit.hasFocus() or isl.focusWidget() is isl._edit


# ------------------------------------------------------------------- running width (regression check)

@pytest.mark.parametrize("animated", [False, True])
def test_running_width_with_app_flow(isl, motion, animated):
    """The exact app.py sequence: show_input -> type -> Enter -> set_running("Думаю…") -> set_step.
    The running island is wide enough for a short step and the timer (nothing elided)."""
    motion(not animated)
    isl.show_input([])
    settle(isl)
    type_text(isl._edit, "відкрий блокнот")
    key(isl._edit, Qt.Key.Key_Return)
    t0 = time.monotonic()
    isl.set_running("Думаю…", "haiku", t0)
    settle(isl)
    for step in ("Думаю…", "Відкриваю Блокнот…"):
        if step != "Думаю…":
            isl.set_step(step)
            settle(isl)
        first = isl._shown_view.texts[0]
        fm = QFontMetrics(first.font)
        assert first.text == step                                   # not elided
        assert isl.width() >= 260
        assert isl.width() >= first.rect.left() + fm.horizontalAdvance(step) + island_mod.PAD_X
        timer = next(x for x in isl._shown_view.texts if x.key == "timer")
        assert QFontMetrics(timer.font).horizontalAdvance("00:03") <= timer.rect.width()
        assert isl.rect().contains(first.rect) and isl.rect().contains(timer.rect)
        assert isl.size() == isl._layout.size


# --------------------------------------------------------------------------- done: expand / history

def _click_body(w: Island) -> None:
    QTest.mouseClick(w, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(8, 8))


def test_done_single_click_expands_and_suspends_hide(make, motion):
    w = make(answer_seconds=0.4)
    hist = recorder(w.open_history)
    w.set_done("Коротко: блокнот відкрито", 4, False, full=LONG * 4)
    assert w._auto.isActive() and not w.expanded
    collapsed_h = w.height()
    _click_body(w)
    assert not w.expanded and w._click.isActive()              # waits out the double-click interval
    assert wait_for(lambda: w.expanded, _dbl_ms() + 1000)
    assert hist == []
    assert not w._auto.isActive() and w._auto_deadline is None    # auto-hide suspended
    assert w.height() > collapsed_h
    assert w._full_view.isVisible() and w._btn_toggle.isVisible()
    assert w._full_view.toPlainText() == (LONG * 4).strip()
    QTest.qWait(700)                                           # longer than answer_seconds
    assert w.isVisible() and w.state is IslandState.DONE      # stayed up while expanded
    _click_body(w)
    assert wait_for(lambda: not w.expanded, _dbl_ms() + 1000)
    assert w._auto.isActive() and not w._full_view.isVisible()   # hide timer restarted
    assert w.height() == collapsed_h
    assert wait_for(lambda: not w.isVisible(), 3000)


def test_done_double_click_opens_history_without_expanding(isl):
    hist = recorder(isl.open_history)
    isl.set_done("Коротко", 11, False, full=LONG)
    QTest.mouseDClick(isl, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(8, 8))
    assert hist == [11]
    QTest.qWait(_dbl_ms() + 150)
    assert not isl.expanded and isl.state is IslandState.HIDDEN


def test_done_double_click_after_single_click_cancels_expand(isl):
    """Real input: press, release (the single-click timer starts), then the 2nd press arrives as a
    double-click event: the pending expand must be cancelled."""
    hist = recorder(isl.open_history)
    isl.set_done("Коротко", 12, False, full=LONG)
    p = QPoint(8, 8)
    QTest.mousePress(isl, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, p)
    QTest.mouseRelease(isl, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, p)
    assert isl._click.isActive()
    QTest.mouseDClick(isl, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, p)
    assert not isl._click.isActive()
    assert hist == [12]
    QTest.qWait(_dbl_ms() + 150)
    assert not isl.expanded


def test_expanded_height_limit_scroll_and_selectable(make):
    w = make(max_width=420, max_height=120)
    w.set_done("Коротко", 1, True, full=LONG * 20)
    w.set_expanded(True)
    assert w.expanded
    assert w.width() == 420
    assert w._cfg.max_height < w.height() <= island_mod.EXPANDED_MAX_H
    fv = w._full_view
    assert fv.verticalScrollBar().maximum() > 0                   # longer than the box: scrolls
    assert fv.textInteractionFlags() & Qt.TextInteractionFlag.TextSelectableByMouse
    assert theme.TEXT in fv.styleSheet()
    for c in w._visible_controls:
        assert w.rect().contains(c.geometry())
    g = w.geometry()
    assert w.interactive_rects() == [g]                         # offscreen dpr 1: the expanded window
    assert w.interactive_rects_snapshot() == [(g.x(), g.y(), g.x() + g.width(), g.y() + g.height())]
    short = make()
    short.set_done("Коротко", 1, False, full="Коротко. І ще одне речення.")
    short.set_expanded(True)
    assert short.expanded and short.height() < island_mod.EXPANDED_MAX_H   # sized to the text


def test_expanded_controls_esc_and_macro(isl):
    mac = recorder(isl.save_macro)
    isl.set_done("Коротко", 3, True, full=LONG)
    isl.set_expanded(True)
    assert isl._btn_macro.isVisible()
    QTest.mouseClick(isl._btn_macro, Qt.MouseButton.LeftButton)
    assert len(mac) == 1
    QTest.qWait(_dbl_ms() + 100)
    assert isl.expanded                                         # the button did not toggle the view
    QTest.mouseClick(isl._full_view.viewport(), Qt.MouseButton.LeftButton)
    QTest.qWait(_dbl_ms() + 100)
    assert isl.expanded                                         # clicks in the text select, not toggle
    QTest.keyClick(isl._full_view, Qt.Key.Key_Escape)
    assert not isl.expanded and isl._auto.isActive()
    isl.set_expanded(True)
    QTest.mouseClick(isl._btn_toggle, Qt.MouseButton.LeftButton)   # "Згорнути"
    assert not isl.expanded
    isl.set_expanded(True)
    QTest.keyClick(isl, Qt.Key.Key_Escape)
    assert not isl.expanded


def test_expand_collapse_morph_is_animated_spring(isl, motion):
    motion(False)
    isl.set_done("Коротко", 3, False, full=LONG * 3)
    settle(isl)
    h0 = isl.height()
    isl.set_expanded(True)
    assert isl._tween.running and isl._tw["spring"]
    for i in range(0, 101, 5):
        isl._on_tween_step(i / 100)
        assert isl.height() <= max(isl._cfg.max_height, island_mod.EXPANDED_MAX_H)
    settle(isl)
    assert isl.height() > h0 and isl._full_view.isVisible()
    isl.set_expanded(False)
    assert isl._tween.running
    settle(isl)
    assert isl.height() == h0 and not isl._full_view.isVisible()
    motion(True)
    isl.set_expanded(True)                                       # reduce motion: instant
    assert not isl._tween.running and isl._full_view.isVisible()


def test_new_result_or_hide_resets_expanded(isl):
    isl.set_done("Коротко", 3, False, full=LONG)
    isl.set_expanded(True)
    isl.set_done("Інше", 4, False, full=LONG)
    assert not isl.expanded
    isl.set_expanded(True)
    isl.hide_animated()
    assert not isl._done_expanded
    isl.set_running("Крок", "haiku", time.monotonic())
    assert not isl._full_view.isVisible()


# ----------------------------------------------------------------------------------------- mascot

def _icon_image(w: Island):
    return w.grab(w._shown_view.icon_rect.adjusted(-4, -4, 4, 4)).toImage()


def test_mascot_in_states_animates_or_static(isl, motion):
    motion(False)
    isl.set_running("Відкриваю Блокнот…", "haiku", time.monotonic())
    settle(isl)
    a = _icon_image(isl)
    QTest.qWait(250)
    assert _icon_image(isl) != a                                # breathing / rotating
    motion(True)
    isl.set_running("Відкриваю Блокнот…", "haiku", time.monotonic())
    settle(isl)
    a = _icon_image(isl)
    QTest.qWait(250)
    assert _icon_image(isl) == a                                # reduce motion: a still pose
    for apply, mood in ((lambda: isl.set_paused(3), "paused"),
                        (lambda: isl.set_done("ok", 1, False), "done"),
                        (lambda: isl.set_error("x"), "error")):
        apply()
        settle(isl)
        assert (isl._shown_view.icon, isl._shown_view.mood) == ("mascot", mood)
        assert not isl.grab().isNull()


# ---- pause countdown: one deadline, ring and text always in step (fake clock) -------------------------


class FakeClock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clocked(qapp, motion, monkeypatch):
    monkeypatch.setattr(mascot_mod, "user_mascot_dir", lambda: None)
    made: list[Island] = []

    def _make() -> tuple[Island, FakeClock]:
        clock = FakeClock()
        w = Island(IslandCfg(), clock=clock)
        made.append(w)
        return w, clock
    yield _make
    for w in made:
        w.hide()
        w.deleteLater()
    qapp.processEvents()


def shown_seconds(w: Island) -> int:
    m = re.search(r"(\d+)", w._dynamic_text("countdown"))
    assert m, w._dynamic_text("countdown")
    return int(m.group(1))


def assert_in_step(w: Island) -> None:
    """The text is the ring times the pause length, rounded up: they can never disagree."""
    ring = w._pause_fraction()
    assert shown_seconds(w) == island_mod.countdown_seconds(ring * w._pause_total)


def test_repeated_set_paused_does_not_restart_the_ring(clocked, motion):
    """The reported bug: the app repeats set_paused(seconds_left) every 250 ms; the ring stayed almost
    full while the text already said 1 s. Now both drain together over the whole pause."""
    motion(False)
    w, clock = clocked()
    w.set_running("крок", "haiku", clock())
    total, start = 30.0, clock.t
    w.set_paused(total, total=total)
    settle(w)
    lay = w._layout
    assert w._pause_fraction() == pytest.approx(1.0) and shown_seconds(w) == 30
    for i in range(1, 117):                       # 29 s of app ticks
        clock.t = start + i * 0.25
        left = total - i * 0.25
        w.set_paused(left, total=total)
        assert w._pause_fraction() == pytest.approx(left / total, abs=1e-6)
        assert_in_step(w)
    assert w._layout is lay                       # repeats never re-lay out / restart the view
    assert shown_seconds(w) == 1 and w._pause_fraction() == pytest.approx(1 / 30, abs=1e-6)


def test_extended_pause_eases_the_ring_back_up(clocked, motion):
    motion(False)
    w, clock = clocked()
    w.set_running("крок", "haiku", clock())
    w.set_paused(30, total=30)
    clock.t += 20
    w.set_paused(10, total=30)
    assert w._pause_fraction() == pytest.approx(1 / 3) and shown_seconds(w) == 10
    w.set_paused(30, total=30)                    # the user moved the mouse again: full pause again
    assert w._pause_fraction() == pytest.approx(1 / 3, abs=1e-6)   # no jump ...
    assert shown_seconds(w) == 10                  # ... and the text agrees with the ring
    assert w._loop.running
    seen = []
    for _ in range(7):                             # ... it eases up over RING_CATCHUP_S
        clock.t += island_mod.RING_CATCHUP_S / 8
        seen.append(w._pause_fraction())
        assert_in_step(w)
    assert all(b > a for a, b in zip(seen, seen[1:], strict=False)) and seen[0] > 1 / 3 and seen[-1] < 1.0
    clock.t += island_mod.RING_CATCHUP_S
    left = 30 - 2 * island_mod.RING_CATCHUP_S + island_mod.RING_CATCHUP_S / 8
    assert w._pause_fraction() == pytest.approx(left / 30, abs=1e-6)
    assert_in_step(w)
    # reduce motion: an extension shows the new value at once
    motion(True)
    clock.t += 10
    w.set_paused(5, total=30)
    w.set_paused(30, total=30)
    assert w._pause_fraction() == pytest.approx(1.0) and shown_seconds(w) == 30


def test_pause_total_defaults_to_the_longest_seen(clocked):
    w, clock = clocked()
    w.set_running("крок", "haiku", clock())
    w.set_paused(10)
    clock.t += 1
    w.set_paused(9)
    assert w._pause_fraction() == pytest.approx(0.9) and shown_seconds(w) == 9
    clock.t += 7.5
    w.set_paused(1.5)
    assert w._pause_fraction() == pytest.approx(0.15) and shown_seconds(w) == 2
    clock.t += 1.5
    assert w._pause_fraction() == 0.0 and shown_seconds(w) == 0


def test_tray_pause_repeats_keep_no_countdown(clocked):
    from hotkey_agent.i18n import t

    w, clock = clocked()
    w.set_running("крок", "haiku", clock())
    for _ in range(5):
        clock.t += 0.25
        w.set_paused(30, title=t("island.tray_paused"), countdown=False, total=30)
    assert [x.key for x in w._shown_view.texts] == [""]
    assert not w._loop.running and not w._tick.isActive()
    w.set_paused(30, total=30)                     # back to the user-input pause: the countdown again
    assert [x.key for x in w._shown_view.texts] == ["", "countdown"] and shown_seconds(w) == 30
