# -*- coding: utf-8 -*-
"""生成扁平化 Haas 字幕工坊图标（纯色块、无渐变、无发光）"""
import os
from PIL import Image, ImageDraw

OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "gui", "assets")
S = 4
N = 1024

BG = (47, 107, 255, 255)
FG = (255, 255, 255, 255)


def rr(d, box, radius, fill):
    d.rounded_rectangle(box, radius=radius, fill=fill)


def draw_icon():
    W = N * S
    img = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    rr(d, (0, 0, W - 1, W - 1), int(232 * S), BG)

    # 声波：7 根白色圆头竖条，居中对称
    bar_w = 52 * S
    gap = 34 * S
    total = 7 * bar_w + 6 * gap
    x0 = (W - total) // 2
    heights = [104, 176, 256, 328, 256, 176, 104]
    cy = int(392 * S)
    for i, h in enumerate(heights):
        hh = h * S
        x = x0 + i * (bar_w + gap)
        rr(d, (x, cy - hh // 2, x + bar_w, cy + hh // 2), bar_w // 2, FG)

    # 字幕条：三条左对齐白色圆角横条
    line_x = int(202 * S)
    line_h = 46 * S
    line_gap = 32 * S
    widths = [620, 432, 520]
    y = int(628 * S)
    for w in widths:
        ww = w * S
        rr(d, (line_x, y, line_x + ww, y + line_h), line_h // 2, FG)
        y += line_h + line_gap

    return img.resize((N, N), Image.LANCZOS)


def main():
    img = draw_icon()
    for sz in (512, 256, 64):
        img.resize((sz, sz), Image.LANCZOS).save(os.path.join(OUT, f"icon{sz}.png"))
    # 多尺寸 ICO（用小尺寸重采样保证清晰）
    ico_sizes = [16, 24, 32, 48, 64, 128, 256]
    base = img.resize((256, 256), Image.LANCZOS)
    base.save(os.path.join(OUT, "icon.ico"), format="ICO", sizes=[(s, s) for s in ico_sizes])
    print("icons written to", OUT)


if __name__ == "__main__":
    main()