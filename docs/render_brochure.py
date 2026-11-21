#!/usr/bin/env python3
"""Render docs/brochure.html into brochure.jpg (one long image), brochure-hero.jpg (the top,
for the README) and Blue-Keys-M500-brochure.pdf (A4-shaped pages cut in the quiet gaps).

    python3 docs/render_brochure.py [path to chrome]

Needs a headless Chromium (Playwright's: ~/.cache/ms-playwright/chromium-*/chrome-linux64/chrome)
and Pillow + numpy.
"""
import glob
import os
import subprocess
import sys

import numpy as np
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
chrome = sys.argv[1] if len(sys.argv) > 1 else sorted(glob.glob(os.path.expanduser(
    "~/.cache/ms-playwright/chromium-*/chrome-linux64/chrome")))[-1]
tall = os.path.join(HERE, ".render-tall.png")
subprocess.run([chrome, "--headless=new", "--disable-gpu", "--no-sandbox", "--hide-scrollbars",
                "--window-size=1280,9000", "--virtual-time-budget=5000", "--screenshot=" + tall,
                "file://" + os.path.join(HERE, "brochure.html")], check=True, capture_output=True)
img = Image.open(tall).convert("RGB")
os.remove(tall)
rows = np.asarray(img.convert("L"), dtype=np.float32)
busy = rows.std(axis=1) > 3                                   # rows with something on them
last = int(np.nonzero(busy)[0][-1]) + 40 if busy.any() else img.height
img = img.crop((0, 0, img.width, min(img.height, last)))
img.save(os.path.join(HERE, "brochure.jpg"), quality=86, optimize=True)
img.crop((0, 0, img.width, min(img.height, 790))).save(os.path.join(HERE, "brochure-hero.jpg"), quality=88)
page_h = int(img.width * 297 / 210)                           # A4 shape
quiet = ~busy[:img.height]
pages, top = [], 0
while top < img.height:
    want = top + page_h
    if want >= img.height:
        pages.append(img.crop((0, top, img.width, img.height)))
        break
    cut = want
    for y in range(want, max(top + page_h // 2, want - 700), -1):   # back up to a quiet gap
        if quiet[y - 12:y + 12].all():
            cut = y
            break
    pages.append(img.crop((0, top, img.width, cut)))
    top = cut
out = []
for p in pages:                                               # every page the same A4 shape
    page = Image.new("RGB", (img.width, page_h), (5, 8, 15))
    page.paste(p, (0, 0))
    out.append(page)
out[0].save(os.path.join(HERE, "Blue-Keys-M500-brochure.pdf"), save_all=True, append_images=out[1:],
            resolution=150)
print("brochure.jpg %dx%d, %d PDF pages" % (img.width, img.height, len(out)))
