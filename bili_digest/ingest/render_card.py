"""把命令回复渲染成一张 PNG 卡片。

为什么要有它：B站私信单次约 500 字 / 2000 字节，命令结果常常更长。截断是唯一能保证
送达的办法，但截断后的半句话恰恰最没用。图片不受这个上限约束。

设计依据（都有出处，不是审美偏好）：
  · Tufte 的 data-ink ratio：一条数据条是数据墨水，不是装饰；分隔线、边框、阴影
    这类「图表垃圾」一律不加。
  · KPI 卡片三件套（actual / target / gap）：只给一个数，读者无从判断好坏；所以
    主数字旁必须给出它的上下文（占比、分母）。
  · Bento：用色块面积建立层级 —— 最重要的那个数字字号是正文的 3 倍以上。
  · 深色主题无障碍（Android AEP / WCAG AA）：正文与背景对比度 ≥ 4.5:1。
  · 中文排版：字重只用两档（regular / bold），细体在小字号下不可读；标题靠字重
    拉开差异，不靠字距。
  · 数字用等宽字形（tabular figures），否则右对齐的列会跳舞。
"""
from __future__ import annotations

import os
from typing import Iterable, Sequence

from PIL import Image, ImageDraw, ImageFont

WIDTH = 900
PAD = 56
# 深色但不是纯黑：纯黑在 OLED 上与背景融合，卡片边界会消失。
BG = (13, 16, 20)
SURFACE = (22, 27, 34)
TITLE = (242, 244, 247)
NUM = (255, 255, 255)
LABEL = (150, 160, 175)
MUTED = (110, 120, 135)
ACCENT = (91, 157, 255)
TRACK = (38, 45, 56)

_REG = r"C:\Windows\Fonts\msyh.ttc"
_BOLD = r"C:\Windows\Fonts\msyhbd.ttc"
_MONO = r"C:\Windows\Fonts\consola.ttf"
_fonts: dict[str, str] = {}


def _pick(kind: str) -> str:
    if kind not in _fonts:
        cands = {"reg": (_REG, "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc"),
                 "bold": (_BOLD, "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc"),
                 # 数字用等宽字形：右对齐时每一位占同样宽度，列才不会跳。
                 "mono": (_MONO, "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf")}[kind]
        for c in cands:
            if os.path.isfile(c):
                _fonts[kind] = c
                break
        else:
            raise RuntimeError("找不到字体 %s；没有它渲染出来会全是方框" % kind)
    return _fonts[kind]


def _f(kind: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(_pick(kind), size)


def _w(d: ImageDraw.ImageDraw, text: str, font) -> int:
    """实际像素宽 —— 中英文混排时字符数完全骗人。"""
    if not text:
        return 0
    box = d.textbbox((0, 0), text, font=font)
    return box[2] - box[0]


def _fit(d: ImageDraw.ImageDraw, text: str, kind: str, size: int, max_w: int, floor: int = 18):
    while size > floor:
        f = _f(kind, size)
        if _w(d, text, f) <= max_w:
            return f
        size -= 2
    return _f(kind, floor)


def _draw_value(d: ImageDraw.ImageDraw, x_right: int, y: int, value: str, size: int) -> None:
    """右对齐地画一个「数字 + 单位」。

    数字走等宽字形（tabular figures），右对齐的列才不会跳舞；单位走中文字体 ——
    consola 没有中文字形，用它会渲成方框。这两件事必须分开处理。
    """
    import re as _re
    m = _re.match(r"^([0-9][0-9.,]*)\s*(.*)$", value.strip())
    if not m:
        d.text((x_right - _w(d, value, _f("reg", size)), y), value, font=_f("reg", size), fill=NUM)
        return
    num, unit = m.group(1), m.group(2)
    nf, uf = _f("mono", size), _f("reg", size)
    nw = _w(d, num, nf)
    gap = 8 if unit else 0
    uw = _w(d, unit, uf) if unit else 0
    x = x_right - (nw + gap + uw)
    d.text((x, y), num, font=nf, fill=NUM)
    if unit:
        d.text((x + nw + gap, y + 1), unit, font=uf, fill=LABEL)


def _clip(d: ImageDraw.ImageDraw, text: str, font, max_w: int) -> str:
    if _w(d, text, font) <= max_w:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _w(d, text[:mid] + "…", font) <= max_w:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + "…"


def render_card(title: str, rows: Sequence[tuple[str, str]], *, headline: str = "",
                subline: str = "", note: str = "", footer: str | None = None,
                stamp: str | None = None) -> Image.Image:
    """画一张卡片。

    headline 是最重要的那个数：它拿到的字号是正文的三倍以上，占比也最大 ——
    Bento 原则里「最重要的信息获得更大面积」。
    rows 是 (标签, 值)；值里带数字时按最大值画一条数据条，让人一眼看出相对量级。
    """
    probe = Image.new("RGB", (WIDTH, 10))
    pd = ImageDraw.Draw(probe)
    inner = WIDTH - PAD * 2

    title_f = _f("reg", 30)
    stamp_f = _f("mono", 22)
    head_f = _f("bold", 96) if headline else None
    sub_f = _f("reg", 26)
    label_f = _f("reg", 26)
    value_f = _f("mono", 26)
    note_f = _f("reg", 24)
    foot_f = _f("mono", 20)

    bar_h = 10
    row_h = 56
    y = PAD
    h = PAD + 44
    if headline:
        h += 118
    if subline:
        h += 44
    h += 28 + max(1, len(rows)) * row_h
    if note:
        h += 16 + 34
    if footer:
        h += 18 + 30
    h += PAD - 16

    img = Image.new("RGB", (WIDTH, h), BG)
    d = ImageDraw.Draw(img)

    d.text((PAD, y), title, font=title_f, fill=TITLE)
    if stamp:
        d.text((WIDTH - PAD - _w(d, stamp, stamp_f), y + 4), stamp, font=stamp_f, fill=MUTED)
    y += 44

    if headline:
        y += 8
        d.text((PAD, y), headline, font=head_f, fill=NUM)
        y += 118
    if subline:
        d.text((PAD, y), _clip(d, subline, sub_f, inner), font=sub_f, fill=LABEL)
        y += 44

    y += 16
    # 数据条：按行里最大的数归一化。数字本身在值里给绝对量，条只表达相对量级。
    nums: list[float] = []
    for _label, value in rows:
        digits = "".join(ch for ch in value if ch.isdigit() or ch == ".")
        try:
            scale = 10000.0 if "万" in value else 1.0
            nums.append(float(digits) * scale if digits else 0.0)
        except ValueError:
            nums.append(0.0)
    top = max(nums) if nums else 0.0

    bar_x = PAD + 96
    bar_w_max = inner - 96 - 130
    for (label, value), n in zip(rows, nums):
        d.text((PAD, y), _clip(d, label, label_f, 88), font=label_f, fill=LABEL)
        # 轨道先画，让人知道满格有多长；这是「目标」，没有它条长没有意义。
        d.rounded_rectangle((bar_x, y + 14, bar_x + bar_w_max, y + 14 + bar_h), radius=bar_h // 2, fill=TRACK)
        if top > 0 and n > 0:
            bw = max(int(bar_w_max * (n / top)), 6)
            d.rounded_rectangle((bar_x, y + 14, bar_x + bw, y + 14 + bar_h), radius=bar_h // 2, fill=ACCENT)
        _draw_value(d, WIDTH - PAD, y + 2, value, 26)
        y += row_h

    if note:
        y += 16
        d.text((PAD, y), _clip(d, note, note_f, inner), font=note_f, fill=MUTED)
        y += 34

    if footer:
        y += 18
        d.text((PAD, y), footer, font=foot_f, fill=MUTED)
    return img


def save_card(img: Image.Image, path: str) -> str:
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    img.save(path, "PNG", optimize=True)
    return path

# ── 列表卡片：给搜索结果用 ──
#
# 为什么不能照搬上面的统计卡：搜索结果需要「扫读 + 排序」，而卡片视图的信息密度
# 低于紧凑列表，网格/卡片还会让焦点分散（SERP 版式研究：grid 使注意力在结果间摊开）。
# 所以列表卡只做三件事：给序号好回「/a 3」、给来源标签好判断可信度、给正文首句。
def render_list_card(title: str, items: Sequence[dict], *, sub: str = "",
                     footer: str | None = None, stamp: str | None = None) -> Image.Image:
    """items: [{n, tag, text, bv}]，按传入顺序自上而下排。"""
    probe = Image.new("RGB", (WIDTH, 10))
    pd = ImageDraw.Draw(probe)
    inner = WIDTH - PAD * 2

    title_f = _f("reg", 30)
    stamp_f = _f("mono", 22)
    sub_f = _f("reg", 24)
    n_f = _f("mono", 28)
    tag_f = _f("reg", 22)
    body_f = _f("reg", 25)
    bv_f = _f("mono", 20)
    foot_f = _f("mono", 20)

    row_h = 92
    y = PAD
    h = PAD + 44
    if sub:
        h += 38
    h += 20 + max(1, len(items)) * row_h
    if footer:
        h += 20 + 30
    h += PAD - 16

    img = Image.new("RGB", (WIDTH, h), BG)
    d = ImageDraw.Draw(img)

    d.text((PAD, y), title, font=title_f, fill=TITLE)
    if stamp:
        d.text((WIDTH - PAD - _w(d, stamp, stamp_f), y + 4), stamp, font=stamp_f, fill=MUTED)
    y += 44
    if sub:
        d.text((PAD, y), _clip(d, sub, sub_f, inner), font=sub_f, fill=LABEL)
        y += 38
    y += 20

    for it in items:
        # 序号用等宽并右对齐到固定列宽：这样 /a 3 里的 3 与图上的 3 是同一个视觉锚点。
        n_txt = str(it.get("n", ""))
        d.text((PAD, y + 2), n_txt.rjust(2), font=n_f, fill=ACCENT)
        # 标签列要放得下「视频原话 06:53」这种带时间戳的，150 会把时间戳切掉。
        d.text((PAD + 44, y + 4), _clip(d, str(it.get("tag", "")), tag_f, 190), font=tag_f, fill=LABEL)
        body_x = PAD + 44 + 200
        d.text((body_x, y + 4), _clip(d, str(it.get("text", "")), body_f, WIDTH - PAD - body_x), font=body_f, fill=TITLE)
        bv = it.get("bv")
        if bv:
            d.text((PAD + 44, y + 44), bv, font=bv_f, fill=MUTED)
        y += row_h

    if footer:
        y += 20
        d.text((PAD, y), footer, font=foot_f, fill=MUTED)
    return img
