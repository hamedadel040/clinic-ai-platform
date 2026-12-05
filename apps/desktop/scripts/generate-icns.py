#!/usr/bin/env python3
"""Regenerate icons/icon.icns from icons/icon.png (512x512 source).

macOS app bundles need an .icns file; the 1024x1024 entry is upscaled
from the 512px source with Lanczos, so if a 1024px master icon ever
exists, drop it in as icons/icon.png and re-run this script.

Usage:  python3 scripts/generate-icns.py   (run from apps/desktop/)
Requires: Pillow (pip install pillow).
"""
import io
import struct
import sys
from pathlib import Path

from PIL import Image

HERE = Path(__file__).resolve().parent.parent  # apps/desktop/
SRC = HERE / "src-tauri" / "icons" / "icon.png"
OUT = HERE / "src-tauri" / "icons" / "icon.icns"

# (icns element type, size) — PNG payloads, macOS 10.8+ format.
ELEMENTS = [
    ("icp4", 16),
    ("icp5", 32),
    ("icp6", 64),
    ("ic07", 128),
    ("ic08", 256),
    ("ic09", 512),
    ("ic10", 1024),
]


def png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def main() -> int:
    src = Image.open(SRC)
    if src.size != (512, 512):
        print(f"warning: {SRC} is {src.size}, expected 512x512", file=sys.stderr)
    src = src.convert("RGBA")

    body = b""
    for elem_type, size in ELEMENTS:
        resized = src.resize((size, size), Image.LANCZOS)
        data = png_bytes(resized)
        body += elem_type.encode("ascii") + struct.pack(">I", 8 + len(data)) + data

    icns = b"icns" + struct.pack(">I", 8 + len(body)) + body
    OUT.write_bytes(icns)
    print(f"wrote {OUT} ({len(icns)} bytes, elements: "
          + ", ".join(f"{t} {s}x{s}" for t, s in ELEMENTS) + ")")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
