"""Regenerate and validate ras_parallel_runner.ico from ras_parallel_runner.svg.

Uses only the Python standard library and existing PySide6 (QtSvg / QtGui).
"""

from __future__ import annotations

import argparse
import struct
import sys
from pathlib import Path

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QRectF, QSize, Qt
from PySide6.QtGui import QGuiApplication, QIcon, QImage, QImageReader, QPainter
from PySide6.QtSvg import QSvgRenderer

ICON_SIZES: tuple[int, ...] = (16, 24, 32, 48, 64, 128, 256)
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def render_svg_to_png_bytes(svg_path: Path, size: int) -> bytes:
    """Render an SVG file to a square 32-bit ARGB PNG byte payload."""
    renderer = QSvgRenderer(str(svg_path))
    if not renderer.isValid():
        raise ValueError(f"Invalid SVG file: {svg_path}")

    image = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)

    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    renderer.render(painter, QRectF(0.0, 0.0, float(size), float(size)))
    painter.end()

    # Convert to unpremultiplied ARGB32 before PNG encoding for maximum compatibility.
    export_img = image.convertToFormat(QImage.Format.Format_ARGB32)
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    ok = export_img.save(buf, "PNG")
    buf.close()
    if not ok:
        raise RuntimeError(f"Failed to encode {size}x{size} PNG from {svg_path}")
    return bytes(ba.data())


def build_ico_bytes(frames: list[tuple[int, bytes]]) -> bytes:
    """Pack (size, png_bytes) pairs into a standard multi-resolution Windows ICO."""
    count = len(frames)
    header = struct.pack("<HHH", 0, 1, count)
    offset = 6 + 16 * count
    entries: list[bytes] = []
    payloads: list[bytes] = []

    for size, png_data in frames:
        if not png_data.startswith(PNG_SIGNATURE):
            raise ValueError(f"Frame {size}x{size} is not a valid PNG payload")
        dim = 0 if size >= 256 else size
        entries.append(
            struct.pack(
                "<BBBBHHII",
                dim,          # bWidth (0 means 256)
                dim,          # bHeight (0 means 256)
                0,            # bColorCount
                0,            # bReserved
                1,            # wPlanes
                32,           # wBitCount
                len(png_data),
                offset,
            )
        )
        payloads.append(png_data)
        offset += len(png_data)

    return header + b"".join(entries) + b"".join(payloads)


def validate_ico(ico_path: Path, expected_sizes: tuple[int, ...] = ICON_SIZES) -> list[int]:
    """Validate binary ICO structure and verify Qt QIcon / QImageReader loading."""
    raw = ico_path.read_bytes()
    if len(raw) < 6:
        raise ValueError(f"ICO file too small: {ico_path}")

    reserved, icon_type, count = struct.unpack_from("<HHH", raw, 0)
    if (reserved, icon_type) != (0, 1):
        raise ValueError(f"Invalid ICO header: reserved={reserved}, type={icon_type}")
    if count != len(expected_sizes):
        raise ValueError(f"Expected {len(expected_sizes)} ICO entries, found {count}")

    parsed_sizes: list[int] = []
    for idx in range(count):
        w, h, _cc, _res, planes, bpp, byte_len, offset = struct.unpack_from(
            "<BBBBHHII", raw, 6 + idx * 16
        )
        width = 256 if w == 0 else w
        height = 256 if h == 0 else h
        if width != height:
            raise ValueError(f"Non-square ICO entry {idx}: {width}x{height}")
        if planes != 1 or bpp != 32:
            raise ValueError(
                f"Entry {width}x{height} unexpected format: planes={planes}, bpp={bpp}"
            )

        payload = raw[offset : offset + byte_len]
        if not payload.startswith(PNG_SIGNATURE):
            raise ValueError(f"Entry {width}x{height} is not PNG-encoded")
        ihdr_w, ihdr_h = struct.unpack_from(">II", payload, 16)
        if (ihdr_w, ihdr_h) != (width, height):
            raise ValueError(
                f"Entry {width}x{height} PNG IHDR mismatch: {ihdr_w}x{ihdr_h}"
            )
        parsed_sizes.append(width)

    if tuple(parsed_sizes) != expected_sizes:
        raise ValueError(
            f"ICO sizes mismatch: expected {expected_sizes}, got {tuple(parsed_sizes)}"
        )

    # Validate via Qt QImageReader (every embedded frame)
    reader = QImageReader(str(ico_path))
    if not reader.canRead():
        raise RuntimeError(f"Qt QImageReader cannot read {ico_path}: {reader.errorString()}")

    qt_sizes: list[int] = []
    for idx in range(reader.imageCount()):
        if not reader.jumpToImage(idx):
            raise RuntimeError(f"QImageReader failed jumping to frame {idx}")
        img = reader.read()
        if img.isNull():
            raise RuntimeError(f"QImageReader returned null image at frame {idx}")
        if img.width() != img.height():
            raise RuntimeError(f"Non-square Qt image at frame {idx}: {img.width()}x{img.height()}")
        # Verify exterior corner pixel is transparent (no opaque square artifact)
        if img.pixelColor(0, 0).alpha() != 0:
            raise RuntimeError(
                f"Expected transparent corner at (0,0) for {img.width()}x{img.height()}, "
                f"got alpha={img.pixelColor(0, 0).alpha()}"
            )
        qt_sizes.append(img.width())

    if tuple(sorted(qt_sizes)) != tuple(sorted(expected_sizes)):
        raise RuntimeError(f"Qt QImageReader sizes {qt_sizes} != expected {list(expected_sizes)}")

    # Validate via Qt QIcon
    icon = QIcon(str(ico_path))
    if icon.isNull():
        raise RuntimeError(f"Qt QIcon failed to load {ico_path}")

    available = sorted(s.width() for s in icon.availableSizes())
    if available != sorted(expected_sizes):
        raise RuntimeError(
            f"Qt QIcon availableSizes {available} != expected {list(expected_sizes)}"
        )

    for size in expected_sizes:
        pm = icon.pixmap(QSize(size, size))
        if pm.isNull() or pm.width() != size or pm.height() != size:
            raise RuntimeError(f"Qt QIcon failed to produce crisp {size}x{size} pixmap")

    return parsed_sizes


def main(argv: list[str] | None = None) -> int:
    assets_dir = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--svg",
        type=Path,
        default=assets_dir / "ras_parallel_runner.svg",
        help="Source SVG path (default: %(default)s)",
    )
    parser.add_argument(
        "--ico",
        type=Path,
        default=assets_dir / "ras_parallel_runner.ico",
        help="Destination ICO path (default: %(default)s)",
    )
    parser.add_argument(
        "--validate-only",
        action="store_true",
        help="Only validate an existing ICO without regenerating it.",
    )
    args = parser.parse_args(argv)

    _app = QGuiApplication.instance() or QGuiApplication(sys.argv[:1])

    if not args.validate_only:
        frames = [(size, render_svg_to_png_bytes(args.svg, size)) for size in ICON_SIZES]
        ico_bytes = build_ico_bytes(frames)
        args.ico.parent.mkdir(parents=True, exist_ok=True)
        args.ico.write_bytes(ico_bytes)

    sizes = validate_ico(args.ico)
    print(f"OK: {args.ico} ({args.ico.stat().st_size} bytes), validated sizes={sizes}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
