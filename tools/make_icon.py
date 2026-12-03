#!/usr/bin/env python3
"""生成 512x512 的 CydiaIcon.png（源的图标）。"""

import math
import os

from PIL import Image, ImageDraw, ImageFilter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
S = 512


def lerp(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def rounded_mask(size, radius):
    m = Image.new("L", (size, size), 0)
    ImageDraw.Draw(m).rounded_rectangle([0, 0, size - 1, size - 1],
                                        radius=radius, fill=255)
    return m


def main():
    # 垂直渐变：深靛蓝 -> 青
    top, bottom = (24, 20, 56), (8, 124, 140)
    grad = Image.new("RGB", (S, S))
    gd = ImageDraw.Draw(grad)
    for y in range(S):
        gd.line([(0, y), (S, y)], fill=lerp(top, bottom, (y / (S - 1)) ** 0.85))

    # 左上角柔光
    glow = Image.new("L", (S, S), 0)
    ImageDraw.Draw(glow).ellipse([-S * 0.45, -S * 0.6, S * 0.85, S * 0.5], fill=255)
    glow = glow.filter(ImageFilter.GaussianBlur(110)).point(lambda v: int(v * 0.30))
    grad = Image.composite(Image.new("RGB", (S, S), (255, 255, 255)), grad, glow)

    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    img.paste(grad, (0, 0), rounded_mask(S, 112))

    # 图形层：独立 RGBA 再合成，避免半透明填充覆盖背景
    layer = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)

    cx, cy, r = S / 2, S / 2, 138
    pts = [(cx + r * math.cos(math.radians(-90 + i * 60)),
            cy + r * math.sin(math.radians(-90 + i * 60))) for i in range(6)]

    d.polygon(pts, fill=(255, 255, 255, 20))
    for p in pts:
        d.line([(cx, cy), p], fill=(255, 255, 255, 110), width=9)
    d.line(pts + [pts[0]], fill=(255, 255, 255, 240), width=14, joint="curve")

    img = Image.alpha_composite(img, layer)
    img = img.convert("RGBA")
    img.putalpha(rounded_mask(S, 112))

    out = os.path.join(ROOT, "CydiaIcon.png")
    img.save(out, "PNG", optimize=True)
    print(f"[+] {out} ({os.path.getsize(out)} bytes)")


if __name__ == "__main__":
    main()
