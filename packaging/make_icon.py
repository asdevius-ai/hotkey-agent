"""Build step: render the app icon with ``ui.tray_icon.render_icon`` into a multi-size .ico file.

Usage: python packaging/make_icon.py <out.ico>

Headless (``QT_QPA_PLATFORM=offscreen``), no window is shown. Each size is drawn with the 16 px layout
of the tray gauge (no number in the middle) scaled through the device-pixel ratio, so every size stays
crisp. The .ico container is written by hand with PNG-compressed entries (supported since Windows Vista;
PyInstaller embeds the file as is), which keeps the result small and the repository free of binaries.
"""

from __future__ import annotations

import os
import struct
import sys
from pathlib import Path

SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)
ICON_PERCENT = 40.0  # a partial green-yellow arc: reads as a gauge, the tray icon's motif


def _png_bytes(size: int) -> bytes:
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice

    from hotkey_agent.ui.tray_icon import render_icon

    pm = render_icon(ICON_PERCENT, 16, dpr=size / 16)
    image = pm.toImage()
    if image.width() != size or image.height() != size:
        raise RuntimeError(f"unexpected icon size {image.width()}x{image.height()} for {size}")
    data = QByteArray()
    buf = QBuffer(data)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(buf, "PNG"):
        raise RuntimeError("PNG encoding failed")
    buf.close()
    return bytes(data.data())


def build_ico(images: list[tuple[int, bytes]]) -> bytes:
    """ICONDIR + ICONDIRENTRY[] + PNG payloads (width/height 0 means 256)."""
    header = struct.pack("<HHH", 0, 1, len(images))
    offset = len(header) + 16 * len(images)
    entries = b""
    payload = b""
    for size, png in images:
        dim = 0 if size >= 256 else size
        entries += struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(png), offset + len(payload))
        payload += png
    return header + entries + payload


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: make_icon.py <out.ico>", file=sys.stderr)
        return 2
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PySide6.QtGui import QGuiApplication

    app = QGuiApplication.instance() or QGuiApplication(["make_icon"])
    out = Path(argv[0])
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(build_ico([(s, _png_bytes(s)) for s in SIZES]))
    del app
    print(f"icon: {out.name} ({out.stat().st_size} bytes, sizes {', '.join(map(str, SIZES))})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
