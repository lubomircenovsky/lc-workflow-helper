"""Generate the add-on's colored panel icons (icons/png/*.png).

Original artwork drawn from simple geometric primitives; the generated PNGs are
dedicated to the public domain (CC0 1.0), as Blender's extension platform
requires for bundled assets. Development tool only (needs Pillow); the PNGs are
committed and this script is excluded from the extension package.

    python scripts/generate_icons.py
"""
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

SIZE = 32
SCALE = 8  # supersampling factor for smooth edges
S = SIZE * SCALE
W = round(2.4 * SCALE)  # stroke width

# Categories are monochrome, close to Blender's own icon tone on the default
# dark theme, so they read as part of the UI; only Favorites is gold.
MONO = "#D4D4D4"
GOLD = "#F2C14E"
# Result statuses; shapes differ so color is never the only cue.
OK = "#70CB89"
WARNING = "#E5BE62"
ERROR = "#EF8585"
INFO = "#83AFF0"
IDLE = "#B0B0B0"

OUT = Path(__file__).resolve().parents[1] / "icons" / "png"


def p(*xy):
    """Scale 32-px design coordinates to the supersampled canvas."""
    return [v * SCALE for v in xy]


def canvas():
    image = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    return image, ImageDraw.Draw(image)


def save(image, name):
    OUT.mkdir(parents=True, exist_ok=True)
    image.resize((SIZE, SIZE), Image.LANCZOS).save(OUT / f"{name}.png")


def line(d, color, *points):
    d.line(p(*points), fill=color, width=W, joint="curve")
    for x, y in zip(points[::2], points[1::2]):
        r = W / 2
        d.ellipse((x * SCALE - r, y * SCALE - r, x * SCALE + r, y * SCALE + r), fill=color)


def ring(d, color, cx, cy, r, width=W):
    d.ellipse(p(cx - r, cy - r, cx + r, cy + r), outline=color, width=width)


def dot(d, color, cx, cy, r):
    d.ellipse(p(cx - r, cy - r, cx + r, cy + r), fill=color)


def rect(d, color, x0, y0, x1, y1, fill=False):
    if fill:
        d.rounded_rectangle(p(x0, y0, x1, y1), radius=1.5 * SCALE, fill=color)
    else:
        d.rounded_rectangle(p(x0, y0, x1, y1), radius=1.5 * SCALE, outline=color, width=W)


# --- categories ------------------------------------------------------------

def shape_keys(c):
    image, d = canvas()
    d.ellipse(p(4, 9, 20, 25), outline=c, width=W)
    d.ellipse(p(12, 5, 28, 21), outline=c, width=W)
    return image


def favorites(c):
    import math
    image, d = canvas()
    points = []
    for i in range(10):
        r = 13 if i % 2 == 0 else 5.6
        a = math.radians(-90 + i * 36)
        points.append((16 + r * math.cos(a)) * SCALE)
        points.append((17 + r * math.sin(a)) * SCALE)
    d.polygon(points, fill=c)
    return image


def mesh(c):
    image, d = canvas()
    line(d, c, 16, 5, 27, 26, 5, 26, 16, 5)
    for x, y in ((16, 5), (27, 26), (5, 26)):
        dot(d, c, x, y, 3.2)
    return image


def quad(c):
    image, d = canvas()
    rect(d, c, 5, 5, 27, 27)
    line(d, c, 16, 5, 16, 27)
    line(d, c, 5, 16, 27, 16)
    return image


def cad(c):
    image, d = canvas()
    line(d, c, 4, 27, 4, 19, 11, 19, 11, 12, 19, 12, 19, 5, 28, 5, 28, 27, 4, 27)
    return image


def gn(c):
    image, d = canvas()
    line(d, c, 8, 9, 23, 16)
    line(d, c, 8, 23, 23, 16)
    for x, y in ((8, 9), (8, 23), (23, 16)):
        dot(d, c, x, y, 4.6)
    return image


def materials(c):
    image, d = canvas()
    ring(d, c, 16, 16, 11)
    d.pieslice(p(5, 5, 27, 27), 45, 225, fill=c)
    return image


def colors(c):
    image, d = canvas()
    for i, angle in enumerate((-25, 0, 25)):
        layer = Image.new("RGBA", (S, S), (0, 0, 0, 0))
        ld = ImageDraw.Draw(layer)
        rect(ld, c, 12, 4, 20, 25, fill=i == 2)
        if i != 2:
            rect(ld, c, 12, 4, 20, 25)
        image.alpha_composite(layer.rotate(angle, center=(16 * SCALE, 27 * SCALE), resample=Image.BICUBIC))
    return image


def uv(c):
    image, d = canvas()
    # Unfolded cube net: a cross of five squares.
    line(d, c, 12, 4, 20, 4, 20, 12, 28, 12, 28, 20, 20, 20, 20, 28, 12, 28, 12, 20, 4, 20, 4, 12, 12, 12, 12, 4)
    line(d, c, 12, 12, 20, 12, 20, 20, 12, 20, 12, 12)
    return image


def bakers(c):
    image, d = canvas()
    for y in (5, 10, 15):
        line(d, c, 4, y + 3, 16, y, 28, y + 3, 16, y + 6, 4, y + 3)
    line(d, c, 16, 22, 16, 29)
    line(d, c, 12, 25, 16, 29, 20, 25)
    return image


def presets(c):
    image, d = canvas()
    for y, x in ((8, 20), (16, 10), (24, 23)):
        line(d, c, 4, y, 28, y)
        dot(d, c, x, y, 3.6)
    return image


def kalibra(c):
    image, d = canvas()
    line(d, c, 5, 10, 21, 10, 21, 27, 5, 27, 5, 10)
    line(d, c, 5, 10, 11, 5, 27, 5, 27, 21, 21, 27)
    line(d, c, 21, 10, 27, 5)
    return image


if __name__ == "__main__":
    main()
