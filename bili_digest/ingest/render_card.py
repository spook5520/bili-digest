"""把命令回复渲染成一张 PNG 卡片。

为什么要有它：B站私信单次约 500 字 / 2000 字节，而命令结果常常更长；截断是唯一
能保证送达的办法，但截断后的半句话恰恰是最没用的部分。图片不受这个上限约束，
同一份信息可以完整显示，还能靠排版表达层次。

排版的两条硬约束（都是别人踩过的坑，见设计笔记）：
  · 中文宽度与英文差很多，**不能数字符数**，要用 font.getbbox() 量实际像素宽，
    超了就等比缩字号 —— 否则标题会被画布裁掉。
  · 卡片适合「浏览」，列表适合「搜索」；一张卡片只放一次回答，不做长列表。
"""
from __future__ import annotations

import os
from datetime import datetime
from typing import Iterable, Sequence

from PIL import Image, ImageDraw, ImageFont

# 900 宽：微信/B站私信里点开是 2x 清晰度，缩略图上文字仍可辨。
WIDTH = 900
PAD = 48
BG = (15, 17, 21)
FG = (232, 234, 238)
DIM = (138, 145, 156)
ACCENT = (255, 180, 84)
LINE = (44, 48, 56)

_FONT_CANDIDATES = (r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\msyhbd.ttc",
                    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc")
_font_path: str | None = None


def _font_path_resolved() -> str:
    global _font_path
    if _font_path is None:
        for p in _FONT_CANDIDATES:
            if os.path.isfile(p):
                _font_path = p
                break
        else:
            raise RuntimeError("找不到中文字体；没有它渲染出来会全是方框")
    return _font_path


def _font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(_font_path_resolved(), size)


def _width(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont) -> int:
    """这段文字实际占多宽 —— 中英文混排时字符数完全骗人。"""
    if not text:
        return 0
    box = draw.textbbox((0, 0), text, font=font)
    return box[2] - box[0]


def _fitted(draw: ImageDraw.ImageDraw, text: str, size: int, max_w: int, floor: int = 20) -> ImageFont.FreeTypeFont:
    """从 size 往下试，直到这段文字放得进 max_w；到 floor 就停（再小也看不清）。"""
    while size > floor:
        f = _font(size)
        if _width(draw, text, f) <= max_w:
            return f
        size -= 2
    return _font(floor)


def _ellipsis(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_w: int) -> str:
    """超宽就截断加省略号；仍是量像素，不是数字符。"""
    if _width(draw, text, font) <= max_w:
        return text
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if _width(draw, text[:mid] + "…", font) <= max_w:
            low = mid
        else:
            high = mid - 1
    return text[:low] + "…"


def render_card(title: str, rows: Sequence[tuple[str, str]], *, note: str = "",
                footer: str | None = None, stamp: str | None = None) -> Image.Image:
    """画一张卡片。

    rows 是 (标签, 值) 对：标签用暗色、值用高亮，靠颜色差建立层次，不加边框。
    返回 Image；高度按内容算，不预留空白。
    """
    probe = Image.new("RGB", (WIDTH, 10))
    pd = ImageDraw.Draw(probe)
    inner = WIDTH - PAD * 2

    title_f = _fitted(pd, title, 52, inner, floor=30)
    label_f = _font(30)
    value_f = _font(30)
    note_f = _font(26)
    foot_f = _font(24)

    line_h = 52
    height = PAD + 56 + 24 + max(1, len(rows)) * line_h
    if note:
        height += 18 + 34
    if footer:
        # 分隔线 + 间距 + 文字本身；原来只加了 PAD，footer 会贴到画布边缘。
        height += 10 + 14 + 34
    height += PAD

    img = Image.new("RGB", (WIDTH, height), BG)
    d = ImageDraw.Draw(img)

    y = PAD
    d.text((PAD, y), title, font=title_f, fill=FG)
    y += 56 + 24

    for label, value in rows:
        d.text((PAD, y), _ellipsis(d, label, label_f, inner // 2), font=label_f, fill=DIM)
        vf = _fitted(d, value, 30, inner // 2, floor=24)
        vw = _width(d, _ellipsis(d, value, vf, inner // 2), vf)
        d.text((WIDTH - PAD - vw, y), _ellipsis(d, value, vf, inner // 2), font=vf, fill=ACCENT)
        y += line_h

    if note:
        y += 18
        d.text((PAD, y), _ellipsis(d, note, note_f, inner), font=note_f, fill=DIM)
        y += 34

    if footer:
        y += 10
        d.line((PAD, y, WIDTH - PAD, y), fill=LINE, width=2)
        y += 14
        d.text((PAD, y), footer, font=foot_f, fill=DIM)

    if stamp:
        d.text((WIDTH - PAD - _width(d, stamp, foot_f), PAD), stamp, font=foot_f, fill=DIM)
    return img


def save_card(img: Image.Image, path: str) -> str:
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    img.save(path, "PNG", optimize=True)
    return path
