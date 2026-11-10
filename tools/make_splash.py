"""Draw the start-up picture (assets/splash.png) the exe shows while it unpacks.

    python tools/make_splash.py [assets/splash.png]

A small cover icon and the tool's name in the four languages of the program, drawn with
the Noto Sans CJK collection in fonts/ (KR, SC and JP faces), four times larger and then
shrunk so the edges are smooth. The picture is static: PyInstaller shows it before any
Python runs, so no language choice can be made yet.
"""
from __future__ import annotations

import os
import sys

from PIL import Image, ImageDraw, ImageFont

sys.stdout.reconfigure(encoding="utf-8")
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
BOLD = os.path.join(ROOT, "fonts", "NotoSansCJK-Bold.ttc")
REGULAR = os.path.join(ROOT, "fonts", "NotoSansCJK-Regular.ttc")
JP, KR, SC = 0, 1, 2                           # face indexes inside the collections

SCALE = 4
W, H = 320, 104
INK, MUTED, RULE = "#17202B", "#5B6572", "#D9E0E6"
COVER, COVER_TEXT, ACCENT = "#1F2937", "#F3F4F6", "#2563EB"


def main(path: str) -> None:
    s = SCALE
    img = Image.new("RGB", (W * s, H * s), "white")
    d = ImageDraw.Draw(img)
    d.rectangle((0, 0, W * s - 1, H * s - 1), outline=RULE, width=s)
    # a little book cover: dark page, two title lines, the publisher line at the bottom
    x0, y0, x1, y1 = 22 * s, 20 * s, 62 * s, 84 * s
    d.rectangle((x0 + 3 * s, y0 + 3 * s, x1 + 3 * s, y1 + 3 * s), fill=RULE)
    d.rectangle((x0, y0, x1, y1), fill=COVER)
    d.rectangle((x0 + 7 * s, y0 + 16 * s, x1 - 7 * s, y0 + 20 * s), fill=COVER_TEXT)
    d.rectangle((x0 + 7 * s, y0 + 25 * s, x1 - 14 * s, y0 + 29 * s), fill=COVER_TEXT)
    d.rectangle((x0 + 12 * s, y1 - 12 * s, x1 - 12 * s, y1 - 9 * s), fill=ACCENT)
    # the name in the four languages: Korean first (the README's order), the others below
    ko = ImageFont.truetype(BOLD, 18 * s, index=KR)
    en = ImageFont.truetype(REGULAR, 12 * s, index=KR)
    zh = ImageFont.truetype(REGULAR, 12 * s, index=SC)
    ja = ImageFont.truetype(REGULAR, 12 * s, index=JP)
    x = 78 * s
    d.text((x, 34 * s), "전자책 표지 만들기", font=ko, fill=INK, anchor="lm")
    d.text((x, 58 * s), "Ebook Cover Maker", font=en, fill=MUTED, anchor="lm")
    zh_name, sep, ja_name = "电子书封面制作", "  ·  ", "電子書籍表紙メーカー"
    d.text((x, 78 * s), zh_name, font=zh, fill=MUTED, anchor="lm")
    xs = x + d.textlength(zh_name, font=zh)
    d.text((xs, 78 * s), sep, font=en, fill=MUTED, anchor="lm")
    d.text((xs + d.textlength(sep, font=en), 78 * s), ja_name, font=ja, fill=MUTED, anchor="lm")
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    small = img.resize((W, H), Image.Resampling.LANCZOS).quantize(64)      # a palette keeps the file small
    small.save(path, optimize=True)
    print(path, os.path.getsize(path), "bytes")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "assets", "splash.png"))
