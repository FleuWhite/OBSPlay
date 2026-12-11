"""
Generate assets/obsplay.ico.

Build-time only — Pillow is a developer dependency and is not bundled into the
exe.  Run it again if the mark changes:

    python tools/make_icon.py
"""
from __future__ import annotations

import os

from PIL import Image, ImageDraw

ACCENT = (198, 244, 50, 255)     # #C6F432 (ui.tokens.LIME)
BACKGROUND = (24, 24, 24, 255)

# Windows picks the closest size; supplying real bitmaps for each beats letting
# the shell downscale a single 256px image into mush in the taskbar.
SIZES = (16, 24, 32, 48, 64, 128, 256)


def _render(size: int) -> Image.Image:
    # Draw oversized and downsample: cheap anti-aliasing that keeps the small
    # sizes crisp without hand-tuning each one.
    scale = 8
    canvas = size * scale
    image = Image.new("RGBA", (canvas, canvas), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)

    radius = int(canvas * 0.22)
    draw.rounded_rectangle([0, 0, canvas - 1, canvas - 1], radius=radius, fill=BACKGROUND)

    # Play triangle, optically centred (a centred triangle looks left-heavy).
    left = canvas * 0.36
    right = canvas * 0.72
    top = canvas * 0.28
    bottom = canvas * 0.72
    draw.polygon([(left, top), (right, canvas / 2), (left, bottom)], fill=ACCENT)

    return image.resize((size, size), Image.LANCZOS)


def main() -> None:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    assets = os.path.join(root, "assets")
    os.makedirs(assets, exist_ok=True)
    target = os.path.join(assets, "obsplay.ico")

    frames = [_render(size) for size in SIZES]
    frames[-1].save(
        target,
        format="ICO",
        sizes=[(s, s) for s in SIZES],
        append_images=frames[:-1],
    )
    print(f"wrote {target}")


if __name__ == "__main__":
    main()
