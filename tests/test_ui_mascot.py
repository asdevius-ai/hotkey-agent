"""Island mascot: procedural moods and the optional user-supplied files (headless)."""

import os

os.environ["QT_QPA_PLATFORM"] = "offscreen"

import logging  # noqa: E402

import pytest  # noqa: E402
from PySide6.QtCore import QRectF, Qt  # noqa: E402
from PySide6.QtGui import QColor, QImage, QPainter  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from hotkey_agent.ui import mascot as m  # noqa: E402
from hotkey_agent.ui import theme  # noqa: E402

SIZE = 64


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def render(mascot: m.Mascot, mood: str, t: float, still: bool = False, ring: float | None = None,
           size: int = SIZE) -> QImage:
    img = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)
    p = QPainter(img)
    mascot.paint(p, QRectF(0, 0, size, size), t, mood, still=still, ring=ring)
    p.end()
    return img


def opaque_pixels(img: QImage) -> int:
    return sum(1 for y in range(0, img.height(), 2) for x in range(0, img.width(), 2)
               if img.pixelColor(x, y).alpha() > 0)


# ------------------------------------------------------------------------------------- built-in spark

@pytest.mark.parametrize("mood", m.MOODS)
@pytest.mark.parametrize("still", [False, True])
def test_every_mood_paints(qapp, mood, still):
    mascot = m.Mascot(None)
    for t in (0.0, 0.13, 0.5, 1.7, 3.3, 10.0):
        img = render(mascot, mood, t, still=still, ring=0.5 if mood == "paused" else None)
        assert opaque_pixels(img) > 50                       # something visible was drawn
    for size in (20, 30, 45, 60):                            # 100 / 150 / 200 % of a 30 px box
        assert opaque_pixels(render(m.Mascot(None), mood, 0.2, still=still, size=size)) > 0


@pytest.mark.parametrize("mood", ["working", "thinking", "idle"])
def test_continuous_moods_change_pixels_between_frames(qapp, mood):
    mascot = m.Mascot(None)
    mascot.set_mood(mood, 0.0)
    a, b = render(mascot, mood, 0.4), render(mascot, mood, 0.9)
    assert a != b
    assert mascot.animating(0.9)


@pytest.mark.parametrize("mood,reaction", [("done", m.DONE_REACTION_S), ("error", m.ERROR_REACTION_S)])
def test_reactions_move_then_settle(qapp, mood, reaction):
    mascot = m.Mascot(None)
    mascot.set_mood("working", 0.0)
    mascot.set_mood(mood, 10.0)
    assert mascot.animating(10.05)
    assert render(mascot, mood, 10.0 + reaction * 0.25) != render(mascot, mood, 10.0 + reaction * 0.6)
    assert not mascot.animating(10.0 + reaction + 0.01)      # the frame clock may stop
    settled = render(mascot, mood, 10.0 + reaction + 0.5)
    assert settled == render(mascot, mood, 10.0 + reaction + 3.0)
    assert settled == render(m.Mascot(None), mood, 0.0, still=True)   # = the reduce-motion pose


def test_mood_state_machine(qapp):
    mascot = m.Mascot(None)
    mascot.set_mood("done", 5.0)
    mascot.set_mood("done", 6.0)                             # same mood: the reaction is not restarted
    assert mascot.mood_since == 5.0
    mascot.set_mood("nonsense", 7.0)
    assert mascot.mood == "idle"
    mascot.set_mood("paused", 8.0)
    assert not mascot.animating(8.5)                         # paused is still
    mascot.set_mood("working", 9.0)
    assert mascot.animating(9.5) and not mascot.animating(9.5, still=True)


@pytest.mark.parametrize("mood", m.MOODS)
def test_reduce_motion_is_static(qapp, mood):
    mascot = m.Mascot(None)
    frames = {render(mascot, mood, t, still=True).bits().tobytes() for t in (0.0, 0.37, 1.2, 3.55, 9.9)}
    assert len(frames) == 1


def test_blinks_every_few_seconds(qapp):
    ts = [i / 100 for i in range(0, 2000)]
    closed = [m.blink_amount(t) > 0.8 for t in ts]
    starts = sum(1 for a, b in zip(closed, closed[1:], strict=False) if b and not a)
    assert 4 <= starts <= 7                                  # ~one blink per 3-4 s over 20 s
    assert all(0.0 <= m.blink_amount(t) <= 1.0 for t in ts)
    mascot = m.Mascot(None)
    mascot.set_mood("working", 0.0)
    t_blink = next(t for t in ts if m.blink_amount(t) > 0.95)
    assert m.Mascot._pose(mascot, t_blink, still=False).lid > 0.9
    assert m.Mascot._pose(mascot, t_blink, still=True).lid == 0.0     # no blinking when still


def test_paused_ring_and_colours_from_theme(qapp):
    mascot = m.Mascot(None)
    full = render(mascot, "paused", 0.0, ring=1.0)
    empty = render(mascot, "paused", 0.0, ring=0.0)
    assert full != empty                                     # the countdown arc is drawn
    top = full.pixelColor(SIZE // 2, 2)                      # 12 o'clock on the ring: the arc colour
    warn = QColor(theme.WARNING)
    assert abs(top.red() - warn.red()) < 40 and abs(top.green() - warn.green()) < 40
    img = render(m.Mascot(None), "working", 0.0, still=True)
    core = img.pixelColor(SIZE // 2, SIZE // 2 + SIZE // 6)  # below the eyes: the body colour
    acc = QColor(theme.ACCENT)
    assert abs(core.red() - acc.red()) < 30 and abs(core.green() - acc.green()) < 30


def test_mascot_module_uses_theme_tokens_only():
    import re
    with open(m.__file__, encoding="utf-8") as fh:
        code = fh.read().split('"""', 2)[2]
    assert not re.search(r"#[0-9a-fA-F]{6}\b", code)
    assert not re.search(r"QColor\(\s*\d", code)


# ----------------------------------------------------------------------------- user-supplied files

def _gif(pixels: list[int]) -> bytes:
    """A 1x1 GIF89a with one frame per entry of ``pixels`` (palette index 0 = white, 1 = black),
    100 ms per frame, looping."""
    out = bytearray(b"GIF89a" + bytes([1, 0, 1, 0, 0x80, 0, 0]) + b"\xff\xff\xff\x00\x00\x00")
    out += b"\x21\xff\x0bNETSCAPE2.0\x03\x01\x00\x00\x00"
    for px in pixels:
        out += b"\x21\xf9\x04\x00\x0a\x00\x00\x00"            # graphic control: delay 10 cs
        out += b"\x2c\x00\x00\x00\x00\x01\x00\x01\x00\x00"    # image descriptor 1x1
        out += b"\x02\x02" + (b"\x44\x01" if px == 0 else b"\x4c\x01") + b"\x00"   # LZW: clear, px, end
    return bytes(out + b"\x3b")


def _png(path, color) -> None:
    img = QImage(4, 4, QImage.Format.Format_ARGB32)
    img.fill(QColor(color))
    assert img.save(str(path), "PNG")


def test_gif_decodes_all_frames(qapp, tmp_path):
    (tmp_path / "working.gif").write_bytes(_gif([0, 1]))
    user = m.UserMascot(tmp_path)
    frames = user.get("working")
    assert frames is not None and len(frames.images) == 2
    assert frames.delays_ms == [100, 100]
    assert frames.index_at(0.05) == 0 and frames.index_at(0.15) == 1 and frames.index_at(0.25) == 0
    assert user.get("working") is frames                      # cached


def test_mood_fallbacks(qapp, tmp_path):
    (tmp_path / "Done.GIF").write_bytes(_gif([1]))             # case-insensitive names
    (tmp_path / "mascot.gif").write_bytes(_gif([0, 1]))
    for i, c in enumerate(("red", "green", "blue")):
        _png(tmp_path / f"thinking_{i:03d}.png", c)
    _png(tmp_path / "thinking_010.png", "white")              # numeric order, not text order
    user = m.UserMascot(tmp_path)
    assert len(user.get("done").images) == 1
    seq = user.get("thinking")
    assert len(seq.images) == 4 and seq.delays_ms == [round(1000 / m.SEQUENCE_FPS)] * 4
    assert seq.images[-1].pixelColor(0, 0) == QColor("white")
    assert user.get("error") is user.get("paused") is user.get("mascot")   # -> mascot.*
    assert len(user.get("error").images) == 2
    empty = m.UserMascot(tmp_path / "missing")
    assert empty.get("working") is None                       # -> built-in mascot


def test_bad_file_falls_back_and_logs_only_the_name(qapp, tmp_path, caplog):
    (tmp_path / "working.gif").write_bytes(b"definitely not a gif")
    (tmp_path / "error.webp").write_bytes(b"\x00" * 64)
    _png(tmp_path / "mascot.png", "black")
    user = m.UserMascot(tmp_path)
    with caplog.at_level(logging.WARNING, logger=m.__name__):
        frames = user.get("working")
        assert frames is user.get("mascot") and frames is not None     # bad -> mascot.*
        assert user.get("error") is frames
    text = caplog.text
    assert "working.gif" in text and "error.webp" in text
    assert str(tmp_path) not in text and tmp_path.name not in text  # file NAME only, no paths
    only_bad = tmp_path / "only_bad"
    only_bad.mkdir()
    (only_bad / "mascot.gif").write_bytes(b"GIF89a broken")
    mascot = m.Mascot(only_bad)
    assert mascot.user.get("done") is None                    # -> built-in mascot, no exception
    assert opaque_pixels(render(mascot, "done", 0.0)) > 50


def test_directory_errors_never_raise(qapp):
    def boom():
        raise OSError("no app dir")
    assert m.UserMascot(boom).get("working") is None
    assert m.UserMascot(None).get("working") is None


def test_user_frames_are_painted_animated_or_static(qapp, tmp_path):
    (tmp_path / "working.gif").write_bytes(_gif([0, 1]))      # white, then black
    mascot = m.Mascot(tmp_path)
    mascot.set_mood("working", 0.0)
    a = render(mascot, "working", 0.05)
    b = render(mascot, "working", 0.15)
    centre = SIZE // 2
    assert a.pixelColor(centre, centre) == QColor("white")
    assert b.pixelColor(centre, centre) == QColor("black")
    assert mascot.animating(0.2)
    still = render(mascot, "working", 0.15, still=True)       # reduce motion: the first frame only
    assert still.pixelColor(centre, centre) == QColor("white")
    assert not mascot.animating(0.2, still=True)
    assert render(mascot, "idle", 0.0) == render(m.Mascot(None), "idle", 0.0)   # no file: built-in


def test_user_frames_keep_aspect_and_prescale(qapp, tmp_path):
    img = QImage(400, 100, QImage.Format.Format_ARGB32)
    img.fill(QColor("black"))
    assert img.save(str(tmp_path / "mascot.png"), "PNG")
    frames = m.UserMascot(tmp_path).get("working")
    assert max(frames.images[0].width(), frames.images[0].height()) <= m.MAX_EDGE_PX
    out = render(m.Mascot(tmp_path), "working", 0.0)
    assert out.pixelColor(SIZE // 2, SIZE // 2).alpha() == 255   # centred, 4:1 -> a band in the middle
    assert out.pixelColor(SIZE // 2, 2).alpha() == 0             # top / bottom stay transparent


def test_default_dir_is_app_dir_mascot(monkeypatch, tmp_path):
    monkeypatch.setenv("HOTKEY_AGENT_HOME", str(tmp_path))
    assert m.user_mascot_dir() == tmp_path / "mascot"
    assert not (tmp_path / "mascot").exists()                 # looked up, never created
