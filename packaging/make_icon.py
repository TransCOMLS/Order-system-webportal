"""Draw calms.ico, so the thing people double-click every day is not a blank page.

Pure stdlib, like everything else here: the PNG and ICO containers are written
by hand rather than reaching for a library the project does not otherwise need.

    python3 packaging/make_icon.py          # writes packaging/calms.ico

The mark is a rounded teal square with three white waves through it. Water
reads at 16 pixels where a letter does not, and 16 pixels is the size that
matters — it is what a taskbar and a Start menu actually show.
"""

import math
import struct
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent

TEAL_DARK = (10, 74, 80)      # the deep end
TEAL = (14, 95, 90)           # the system's accent
WHITE = (255, 255, 255)
SIZES = (16, 24, 32, 48, 64, 128, 256)
SUPERSAMPLE = 4               # drawn large and averaged down, for clean edges


def rounded_square_coverage(x, y, size, radius):
    """1 inside the rounded square, 0 outside — no antialiasing of its own,
    because the supersampling pass does that better than a fudge factor."""
    inset = size * 0.045                     # a hair of breathing room
    left = top = inset
    right = bottom = size - inset
    if not (left <= x <= right and top <= y <= bottom):
        return 0.0
    # Only the four corner discs can put a point outside the shape.
    cx = min(max(x, left + radius), right - radius)
    cy = min(max(y, top + radius), bottom - radius)
    return 1.0 if math.hypot(x - cx, y - cy) <= radius else 0.0


def wave_coverage(x, y, size):
    """Three waves across the square, the lower ones darker and thinner so the
    mark still has a front and a back at a glance."""
    span = size - 2 * (size * 0.045)
    for index, (centre, amplitude, thickness) in enumerate((
            (0.40, 0.055, 0.085),
            (0.60, 0.050, 0.070),
            (0.78, 0.042, 0.055))):
        phase = index * 1.1
        crest = size * centre + math.sin((x / span) * math.pi * 2.0 + phase) * size * amplitude
        if abs(y - crest) <= size * thickness / 2:
            return index
    return -1


def render(size):
    """RGBA bytes for one square, drawn big and averaged down."""
    big = size * SUPERSAMPLE
    radius = big * 0.22
    rows = []
    for py in range(size):
        row = bytearray()
        for px in range(size):
            r = g = b = a = 0.0
            for sy in range(SUPERSAMPLE):
                for sx in range(SUPERSAMPLE):
                    x = px * SUPERSAMPLE + sx + 0.5
                    y = py * SUPERSAMPLE + sy + 0.5
                    if not rounded_square_coverage(x, y, big, radius):
                        continue
                    wave = wave_coverage(x, y, big)
                    if wave == 0:
                        colour = WHITE
                    elif wave == 1:
                        colour = (214, 238, 234)
                    elif wave == 2:
                        colour = (150, 203, 197)
                    else:
                        # A gentle top-to-bottom shift, so a flat square does
                        # not look like a sticker.
                        mix = y / big
                        colour = tuple(round(TEAL[i] + (TEAL_DARK[i] - TEAL[i]) * mix)
                                       for i in range(3))
                    r += colour[0]; g += colour[1]; b += colour[2]; a += 255
            taken = SUPERSAMPLE * SUPERSAMPLE
            if a == 0:
                row += b"\x00\x00\x00\x00"
            else:
                # Average the colour over the covered samples only, or the
                # edges pick up a dark fringe from the transparent ones.
                covered = a / 255
                row += bytes((round(r / covered), round(g / covered),
                              round(b / covered), round(a / taken)))
        rows.append(bytes(row))
    return rows


def png_bytes(rows, size):
    """A minimal RGBA PNG: signature, IHDR, IDAT, IEND."""
    def chunk(kind, payload):
        return (struct.pack(">I", len(payload)) + kind + payload
                + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF))

    raw = b"".join(b"\x00" + row for row in rows)      # filter 0 on every line
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9))
            + chunk(b"IEND", b""))


def ico_bytes(images):
    """images: [(size, png)] -> one .ico. Windows has taken PNG-compressed
    entries since Vista, which keeps the large sizes from dominating the file."""
    count = len(images)
    header = struct.pack("<HHH", 0, 1, count)
    offset = 6 + 16 * count
    directory, payload = b"", b""
    for size, png in images:
        directory += struct.pack("<BBBBHHII",
                                 0 if size >= 256 else size,
                                 0 if size >= 256 else size,
                                 0, 0, 1, 32, len(png), offset)
        payload += png
        offset += len(png)
    return header + directory + payload


def main():
    images = []
    for size in SIZES:
        images.append((size, png_bytes(render(size), size)))
        print(f"  drew {size}x{size}")
    out = HERE / "calms.ico"
    out.write_bytes(ico_bytes(images))
    print(f"{out} — {len(SIZES)} sizes, {out.stat().st_size / 1024:.1f} KB")


if __name__ == "__main__":
    main()
