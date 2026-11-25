"""图片卡片的测试 —— 这条链路是唯一真正跑通的对外回复通道，之前没有测试。

背景（为什么要它，值多少）：
  B站私信单次约 500 字 / 2000 字节，超了只能截断，而截断后的半句话恰恰最没用。
  私信外链被 B站列为违规导流（限流/移除/封号），所以「发个网页链接」不通。
  图片是唯一不受字数约束、又不违规的通道。

  相关提交：399ea43（卡片）· 0d67cf3（BV 号不进食图片）·
            7b02b9c（接进消息流：之前做了渲染却永远走不到）·
            051b0fc（长回复补全文图：文本仍照发）

★ 测试策略：不做 golden image 对比。
  出处 jacobian.org「Testing Image Generation」——两条可行路子是
  「mock 掉 PIL.ImageDraw 断言调用了哪些绘制」和「检查特定像素的颜色」。
  整图像素比对在字体/抗锯齿/PIL 版本变化时会假红，维护成本高于价值。
  这里取：尺寸断言 + 特定像素 + 结构特征（行高、截断行为）。

★ 已知的一个真实边界（2026-11-25 实测）：
  msyh 对某些字符串有 1px 的字距微调（"fastembed" 整体 121px、逐字符和 122px）。
  所以【不能用「整体宽 == 逐字符和」来断言字符没丢】——差值 1px 是正常的。
  真要判字符丢失得比"同一字体下两个不同字符串"的宽度差（如 fastembed 121 vs
  fastembd 107，差 14px 才是一个 e 的宽度）。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from PIL import Image                                     # noqa: E402

from bili_digest.ingest import render_card as rc          # noqa: E402


class TestRenderTextCard(unittest.TestCase):
    """长文本卡：尺寸、截断、页脚可读性。"""

    def test_size_matches_content(self):
        """高度必须随行数增长，而不是固定值 —— 否则长文会被画到图外。"""
        short = rc.render_text_card("T", "一行")
        long_ = rc.render_text_card("T", "\n".join("第 %d 行" % i for i in range(20)))
        self.assertEqual(short.width, rc.WIDTH)
        self.assertEqual(long_.width, rc.WIDTH)
        self.assertGreater(long_.height, short.height)

    def test_max_lines_truncation(self):
        """超过 MAX_LINES 必须截断并给出提示 —— 3000px 长图在手机上是灾难。"""
        body = "\n".join("第 %d 行内容" % i for i in range(200))
        img = rc.render_text_card("T", body)
        # 60 行 * 36px 行高 + 头尾，上限设得比 200 行的自然高度小得多
        self.assertLess(img.height, 60 * 36 + 260,
                        "200 行没有触发截断，图会无限长")

    def test_empty_body_does_not_crash(self):
        """空正文要出图而不是抛异常 —— Source 在无内容时也会走到这里。"""
        img = rc.render_text_card("T", "")
        self.assertGreater(img.height, 0)

    def test_footer_uses_cjk_font_not_boxes(self):
        """页脚必须是中文可读，不能是方框。

        render_card.py 里那句注释记着这是「同一个坑的第三次」
        （前两次：「万」、emoji）—— 用 consola（无中文字形）画中文页脚
        会整行渲成方框。这里用像素判据：中文页脚区不能是纯单色。
        """
        img = rc.render_text_card("标题", "正文", footer="中文页脚测试")
        # 取底部页脚区域，统计不同颜色数；方框会给出极少的颜色
        band = img.crop((rc.PAD, img.height - 48, rc.WIDTH - rc.PAD, img.height - 8))
        colors = {px for _n, px in band.getcolors(maxcolors=100000) or []}
        self.assertGreater(len(colors), 3,
                           "页脚区域颜色过少，疑似中文渲成方框")

    def test_body_is_not_blank(self):
        """正文区域必须有前景像素 —— 防止字体加载失败导致整图空白。"""
        img = rc.render_text_card("标题", "这是一段必须被画出来的中文正文")
        band = img.crop((rc.PAD, 80, rc.WIDTH - rc.PAD, img.height - 60))
        colors = {px for _n, px in band.getcolors(maxcolors=100000) or []}
        self.assertGreater(len(colors), 3, "正文区域没有前景像素")


class TestCharWidthInvariant(unittest.TestCase):
    """字符宽度的判据 —— 用来防「丢字符」这类静默错误。"""

    def test_char_dropped_shows_as_width_delta(self):
        """丢一个 e 会让宽度少约 14px —— 这是判定字符丢失的正确方法。

        ★ 不要用「整体宽 == 逐字符和」：实测 msyh 对 "fastembed" 有 1px
          字距微调（整体 121、逐字符和 122），那 1px 不是丢字符。
          正确判据是比两个只差一个字符的字符串。
        """
        f = rc._f("reg", 24)
        probe = Image.new("RGB", (rc.WIDTH, 10))
        d = rc.ImageDraw.Draw(probe)
        w_full = rc._w(d, "fastembed", f)
        w_drop = rc._w(d, "fastembd", f)
        self.assertGreater(w_full - w_drop, 8,
                           "少一个 e 的宽度差不该这么小，判据失效")

    def test_full_string_keeps_its_width(self):
        """整行渲染的宽度必须等于分段之和 —— 说明拼接没有吞字符。"""
        f = rc._f("reg", 24)
        probe = Image.new("RGB", (rc.WIDTH, 10))
        d = rc.ImageDraw.Draw(probe)
        line = "fastembed 按批内最长 pad"
        parts = ["fastembed", " ", "按批内最长", " ", "pad"]
        self.assertEqual(rc._w(d, line, f),
                         sum(rc._w(d, t, f) for t in parts),
                         "整行宽与分段和不符，拼接过程吞了字符")


class TestSaveCard(unittest.TestCase):
    """落盘：文件名、格式、可再读。"""

    def test_saves_png_and_reads_back(self):
        d = tempfile.mkdtemp(prefix="bd-card-")
        path = os.path.join(d, "c.png")
        img = rc.render_text_card("T", "正文")
        out = rc.save_card(img, path)
        self.assertTrue(os.path.isfile(out))
        with Image.open(out) as reopened:
            self.assertEqual(reopened.format, "PNG")
            self.assertEqual(reopened.size, img.size)

    def test_does_not_write_into_production_paths(self):
        """守卫：卡片只许写临时目录，不许落进库目录。"""
        from bili_digest.paths import DB
        d = tempfile.mkdtemp(prefix="bd-card-")
        out = rc.save_card(rc.render_text_card("T", "x"), os.path.join(d, "g.png"))
        self.assertNotEqual(os.path.dirname(os.path.abspath(out)),
                            os.path.dirname(os.path.abspath(str(DB))))


class TestReplyLimitContract(unittest.TestCase):
    """私信长度上限的契约 —— 图片存在的理由就是这个数字。"""

    def test_reply_limit_is_known_and_small(self):
        """REPLY_LIMIT 必须存在且远小于图片能承载的量。

        这个断言锁的是「为什么需要图」这个前提：如果哪天上限被悄悄放大到几千，
        图片通道的必要性就该重新评估，测试会提醒人回来看一眼。
        """
        from bili_digest.ingest import bili_inbox as bi
        limit = getattr(bi, "REPLY_LIMIT", None)
        self.assertIsNotNone(limit, "REPLY_LIMIT 不见了 —— 截断逻辑失去依据")
        self.assertLess(limit, 1000, "私信上限异常大，图片方案的前提变了")


if __name__ == "__main__":
    unittest.main(verbosity=2)
