"""Regenerate installer/icon.ico from the drawn app icon.

The icon is drawn in code (qtstyle.draw_app_icon), so the sidebar logo is
sharp at any scale. Windows needs a file for the .exe, the installer, the
taskbar and shortcuts. This writes one from the same drawing, so the two
can't drift apart. Run it after changing the design:

    uv run python installer/make_icon.py

Small sizes are 32-bit bitmaps and 256 px is a PNG, the layout Windows' own
tools produce and every consumer (Explorer, PyInstaller, Inno Setup) reads.
"""

import os
import struct
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QBuffer, QIODevice, Qt  # noqa: E402
from PySide6.QtGui import QGuiApplication, QImage, QPainter  # noqa: E402

from whatsapp_recall import qtstyle  # noqa: E402

SIZES = (16, 20, 24, 32, 40, 48, 64, 256)
OUT = Path(__file__).resolve().parent / "icon.ico"


def render(size: int) -> QImage:
    img = QImage(size, size, QImage.Format_ARGB32_Premultiplied)
    img.fill(Qt.transparent)
    p = QPainter(img)
    qtstyle.draw_app_icon(p, size)
    p.end()
    # Icons store straight (not premultiplied) alpha.
    return img.convertToFormat(QImage.Format_ARGB32)


def as_png(img: QImage) -> bytes:
    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "PNG")
    return bytes(buf.data())


def as_bitmap(img: QImage) -> bytes:
    """BITMAPINFOHEADER, then BGRA rows bottom-up, then the 1-bit AND mask
    (set where fully transparent) for anything that ignores alpha."""
    w, h = img.width(), img.height()
    raw = bytes(img.constBits())
    stride = img.bytesPerLine()
    mask_stride = (w + 31) // 32 * 4
    pixels, mask = [], []
    for y in reversed(range(h)):
        row = raw[y * stride:y * stride + w * 4]   # B, G, R, A per pixel
        pixels.append(row)
        bits = bytearray(mask_stride)
        for x in range(w):
            if row[x * 4 + 3] == 0:
                bits[x // 8] |= 0x80 >> (x % 8)
        mask.append(bytes(bits))
    header = struct.pack("<IiiHHIIiiII", 40, w, h * 2, 1, 32, 0,
                         w * h * 4 + mask_stride * h, 0, 0, 0, 0)
    return header + b"".join(pixels) + b"".join(mask)


def build() -> bytes:
    images = [(s, as_png(render(s)) if s >= 256 else as_bitmap(render(s)))
              for s in SIZES]
    out = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    for size, data in images:
        dim = 0 if size >= 256 else size      # 0 means 256 in an ICONDIR
        out += struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(data),
                           offset)
        offset += len(data)
    return out + b"".join(data for _, data in images)


def main() -> int:
    app = QGuiApplication.instance() or QGuiApplication(sys.argv)  # noqa: F841
    OUT.write_bytes(build())
    print(f"wrote {OUT} ({', '.join(str(s) for s in SIZES)} px)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
