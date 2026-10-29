"""Draw everything the installer and the program are looked at through.

Pure stdlib, like everything else here: the PNG, ICO and BMP containers are
written by hand rather than reaching for a library the project does not
otherwise need.

    python3 packaging/make_icon.py

    calms.ico             the program and the setup file, 7 sizes
    wizard-large.bmp      the teal panel beside Welcome and Finished
    wizard-large-2x.bmp   the same at double resolution, for a sharp screen
    wizard-small.bmp      the mark in the corner of every other page
    wizard-small-2x.bmp

The mark is a rounded teal square with three white waves through it. Water
reads at 16 pixels where a letter does not, and 16 pixels is the size that
matters — it is what a taskbar and a Start menu actually show. The wizard
panel is the same idea at the other end of the scale: the mark over a deep
gradient, with the water carried on across the foot of the panel.

Inno Setup reads only uncompressed BMP here, so that is what it gets: 24-bit,
bottom-up, rows padded to four bytes. No alpha, which is why the panel is
composited onto its own background rather than handed over transparent.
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


def png_bytes(rows, width, height):
    """A minimal RGBA PNG: signature, IHDR, IDAT, IEND.

    Width and height are both asked for even though every icon here is square,
    because the one caller that is not square got a square header out of the
    old signature and quietly lost the bottom half of the picture.
    """
    def chunk(kind, payload):
        return (struct.pack(">I", len(payload)) + kind + payload
                + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF))

    raw = b"".join(b"\x00" + row for row in rows)      # filter 0 on every line
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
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


def blend(base, w, h, mark, size, left, top):
    """Composite the RGBA mark onto an opaque RGB canvas, honouring its alpha.

    The canvas is a list of bytearrays so this can write into it in place;
    everything stays RGBA until the BMP writer drops the alpha it cannot use.
    """
    for y in range(size):
        if not 0 <= top + y < h:
            continue
        row, src = base[top + y], mark[y]
        for x in range(size):
            if not 0 <= left + x < w:
                continue
            alpha = src[x * 4 + 3]
            if not alpha:
                continue
            i = (left + x) * 4
            for channel in range(3):
                over, under = src[x * 4 + channel], row[i + channel]
                row[i + channel] = (over * alpha + under * (255 - alpha)) // 255


def render_banner(width, height):
    """The panel beside Welcome and Finished: the mark on a white plate over a
    deep gradient, with the same water running across the foot.

    The first attempt drew the mark straight onto the teal and it vanished —
    the icon's own background is that colour. A light plate is what an app
    icon sits on when the surface behind it is dark, and it is what makes the
    shape read from across a desk. The foot waves went the same way: shaded
    two steps from the gradient they sit on, they were invisible, so the
    gradient now runs much darker and the waves are darker still.
    """
    top_colour, foot_colour = TEAL, (7, 43, 51)
    rows = []
    for y in range(height):
        row = bytearray()
        mix = y / max(height - 1, 1)
        base = tuple(round(top_colour[i] + (foot_colour[i] - top_colour[i]) * mix)
                     for i in range(3))
        for x in range(width):
            colour = base
            for crest, amplitude, shade in ((0.70, 0.032, (6, 50, 57)),
                                            (0.81, 0.027, (4, 33, 40))):
                line = height * crest + math.sin((x / width) * math.pi * 2.0) * height * amplitude
                if y >= line:
                    colour = shade
            row += bytes(colour) + b"\xff"
        rows.append(row)

    size = round(width * 0.52)
    left, upper = (width - size) // 2, round(height * 0.26)
    pad = max(round(size * 0.14), 4)
    plate, radius = size + pad * 2, (size + pad * 2) * 0.24
    for y in range(plate):
        if not 0 <= upper - pad + y < height:
            continue
        row = rows[upper - pad + y]
        for x in range(plate):
            px = left - pad + x
            if not 0 <= px < width:
                continue
            if rounded_square_coverage(x + 0.5, y + 0.5, plate, radius):
                row[px * 4:px * 4 + 3] = bytes(WHITE)
    blend(rows, width, height, render(size), size, left, upper)
    return rows


def render_corner(width, height):
    """The small image sits on the white header strip of every inner page, so
    it is the mark on white rather than on the brand colour."""
    rows = [bytearray(b"\xff\xff\xff\xff" * width) for _ in range(height)]
    size = min(width, height) - 6
    mark = render(size)
    blend(rows, width, height, mark, size, (width - size) // 2, (height - size) // 2)
    return rows


def bmp_bytes(rows, width, height):
    """24-bit BGR, bottom-up, rows padded to four bytes."""
    padding = b"\x00" * ((-width * 3) % 4)
    pixels = bytearray()
    for row in reversed(rows):                 # BMP keeps the bottom row first
        for x in range(width):
            r, g, b = row[x * 4], row[x * 4 + 1], row[x * 4 + 2]
            pixels += bytes((b, g, r))
        pixels += padding
    header = struct.pack("<IiiHHIIiiII", 40, width, height, 1, 24, 0,
                         len(pixels), 2835, 2835, 0, 0)
    return (b"BM" + struct.pack("<IHHI", 14 + len(header) + len(pixels), 0, 0,
                                14 + len(header)) + header + bytes(pixels))


def main():
    images = []
    for size in SIZES:
        images.append((size, png_bytes(render(size), size, size)))
        print(f"  drew {size}x{size}")
    out = HERE / "calms.ico"
    out.write_bytes(ico_bytes(images))
    print(f"{out} — {len(SIZES)} sizes, {out.stat().st_size / 1024:.1f} KB")

    # The sizes Inno Setup asks for, each with the 2x a sharp screen picks up.
    for name, width, height, draw in (("wizard-large", 164, 314, render_banner),
                                      ("wizard-large-2x", 328, 628, render_banner),
                                      ("wizard-small", 55, 58, render_corner),
                                      ("wizard-small-2x", 110, 116, render_corner)):
        path = HERE / f"{name}.bmp"
        path.write_bytes(bmp_bytes(draw(width, height), width, height))
        print(f"  drew {name}.bmp  {width}x{height}  {path.stat().st_size / 1024:.1f} KB")


if __name__ == "__main__":
    main()
