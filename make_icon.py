"""Render the app logo to assets/icon.ico (and assets/icon.png) for the build.

The same vector mark the window and tray use (draw_badge in solo_lobby.py),
written out at every size Windows asks for. Run once before building, or again
whenever the logo changes:

    py make_icon.py
"""
import os
import struct
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, Qt  # noqa: E402
from PySide6.QtGui import QGuiApplication, QImage  # noqa: E402

from solo_lobby import draw_badge  # noqa: E402

SIZES = [16, 24, 32, 48, 64, 128, 256]
HERE = os.path.dirname(os.path.abspath(__file__))
APPICON = os.path.join(HERE, "assets", "appicon.png")


def source_image(size: int) -> QImage:
    """Prefer the provided appicon.png; fall back to the drawn mark."""
    if os.path.exists(APPICON):
        img = QImage(APPICON)
        if not img.isNull():
            return img.scaled(size, size, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    return draw_badge(size)


def png_bytes(size: int) -> bytes:
    img = source_image(size)
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "PNG")
    buf.close()
    return bytes(ba)


def build_ico(path: str) -> None:
    pngs = [(s, png_bytes(s)) for s in SIZES]
    header = struct.pack("<HHH", 0, 1, len(pngs))     # reserved, type=icon, count
    offset = 6 + 16 * len(pngs)
    entries, blob = b"", b""
    for s, data in pngs:
        dim = 0 if s >= 256 else s                    # 0 means 256 in the ICO spec
        entries += struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(data), offset)
        offset += len(data)
        blob += data
    with open(path, "wb") as fh:
        fh.write(header + entries + blob)


def main() -> int:
    QGuiApplication(sys.argv)
    here = os.path.dirname(os.path.abspath(__file__))
    assets = os.path.join(here, "assets")
    os.makedirs(assets, exist_ok=True)
    build_ico(os.path.join(assets, "icon.ico"))
    source_image(256).save(os.path.join(assets, "icon.png"), "PNG")
    print("wrote assets/icon.ico and assets/icon.png"
          + (" (from appicon.png)" if os.path.exists(APPICON) else " (drawn)"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
