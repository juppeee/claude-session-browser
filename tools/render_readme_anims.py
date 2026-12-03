#!/usr/bin/env python3
"""Render every Clawd animation from clawd_sprites.py as an animated GIF.

    python tools/render_readme_anims.py

Writes docs/anims/<name_with_underscores>.gif: the sprite pixels scaled up
without smoothing, on the backdrop the app draws behind Clawd when the frame
is on, at the app's frame rate. Needs Pillow (already a build dependency).
Run it again after the sprites change.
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

SIZE = 20          # sprite edge in pixels
SCALE = 6          # 120 x 120 px per GIF
FRAME_MS = 180     # same as the buddy window (_FRAME_MS)
BACKDROP = "#14100e"
OUT = os.path.join(ROOT, "docs", "anims")


def rgb(hex_colour):
    h = hex_colour.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def render(anim):
    palette = [rgb(c) for c in anim["p"]]
    palette[0] = rgb(BACKDROP)      # index 0 is the background
    flat = [v for c in palette for v in c]
    frames = []
    for pixels in anim["f"]:
        im = Image.new("P", (SIZE, SIZE))
        im.putpalette(flat)
        im.putdata(pixels)
        frames.append(im.resize((SIZE * SCALE, SIZE * SCALE), Image.NEAREST))
    return frames


def main():
    anims = json.loads(zlib.decompress(base64.b64decode(BLOB)).decode("utf-8"))
    os.makedirs(OUT, exist_ok=True)
    for anim in anims:
        frames = render(anim)
        path = os.path.join(OUT, anim["n"].replace(" ", "_") + ".gif")
        frames[0].save(path, save_all=True, append_images=frames[1:],
                       duration=FRAME_MS, loop=0, optimize=False, disposal=1)
        print(f"{path}  {len(frames)} frames")


if __name__ == "__main__":
    main()
