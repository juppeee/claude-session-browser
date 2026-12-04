#!/usr/bin/env python3
"""Render the installer's wizard images from the Clawd sprites.

    python tools/render_installer_images.py

Writes installer/wizard-<w>.png (the panel on the welcome and finish pages)
and installer/small-<w>.png (the corner image on the other pages), each in
the sizes Inno Setup picks from for 100 %, 125 %, 150 % and 200 % display
scaling. Needs Pillow. Run it again after the sprites change.
"""

import base64
import json
import os
import sys
import zlib

from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from clawd_sprites import BLOB  # noqa: E402

OUT = os.path.join(ROOT, "installer")
SIZE = 20
PANEL = "#14100e"          # the app's backdrop behind Clawd
SCALES = (1.0, 1.25, 1.5, 2.0)
WIZARD = (164, 314)        # Inno's welcome/finish image at 100 %
SMALL = (58, 58)           # Inno's corner image at 100 %


def rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def sprite(name, frame=0):
    anims = json.loads(zlib.decompress(base64.b64decode(BLOB)).decode("utf-8"))
    anim = next(a for a in anims if a["n"] == name)
    pal = [rgb(c) for c in anim["p"]]
    im = Image.new("RGBA", (SIZE, SIZE))
    im.putdata([(0, 0, 0, 0) if i == 0 else pal[i] + (255,)
                for i in anim["f"][frame]])
    return im.crop(im.getbbox())


def place(canvas, img, scale, centre_y):
    big = img.resize((img.width * scale, img.height * scale), Image.NEAREST)
    x = (canvas.width - big.width) // 2
    y = int(centre_y - big.height / 2)
    canvas.alpha_composite(big, (x, y))


def main():
    os.makedirs(OUT, exist_ok=True)
    clawd = sprite("idle breathe")
    for s in SCALES:
        w, h = round(WIZARD[0] * s), round(WIZARD[1] * s)
        panel = Image.new("RGBA", (w, h), rgb(PANEL) + (255,))
        # Whole pixels only: as large as fits in about 70 % of the width.
        place(panel, clawd, max(1, int(w * 0.7) // clawd.width), h * 0.42)
        panel.convert("RGB").save(os.path.join(OUT, f"wizard-{w}.png"))

        sw = round(SMALL[0] * s)
        small = Image.new("RGBA", (sw, sw), (0, 0, 0, 0))
        place(small, clawd, max(1, int(sw * 0.9) // clawd.width), sw / 2)
        small.save(os.path.join(OUT, f"small-{sw}.png"))
    for f in sorted(os.listdir(OUT)):
        print(os.path.join("installer", f))


if __name__ == "__main__":
    main()
