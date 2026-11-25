#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
test_strip_locators -- 正文定位信息的清洗

为什么要有这个：
  时间轴和块编号各有唯一持有者（素材的 offset_sec、content_block 的 id）。
  模型在 claim 正文里手写一份，就多出一份会和真值分叉的副本 —— 实测它写过
  「（证据 220173）」，而 220173 在 content_block 里不存在。

  清洗必须在落库前做，因为提示词只能降低概率。而清洗本身也有边界：
  它只能认「括号内的」定位，正文里的数字（「210 条」）是内容，不能碰。
"""

import unittest

from bili_digest.distill.extract import strip_locators


class StripsLocators(unittest.TestCase):

    def test_timestamp(self):
        self.assertEqual(strip_locators('新增了 210 条记录（弹幕 05:12）'), '新增了 210 条记录')

    def test_block_id(self):
        self.assertEqual(strip_locators('结论成立（块 220188 的原文）'), '结论成立')

    def test_ordinal(self):
        self.assertEqual(strip_locators('讲了 Docker（第 3 条）'), '讲了 Docker')

    def test_see_also(self):
        self.assertEqual(strip_locators('见第 2 段（见第 2 段）'), '见第 2 段')


class LeavesContentAlone(unittest.TestCase):
    """边界：清洗只认括号内的定位，正文里的数字与年份不能动。"""

    def test_year(self):
        self.assertEqual(strip_locators('视频发布于 2024 年（2024）'), '视频发布于 2024 年（2024）')

    def test_bare_numbers(self):
        self.assertEqual(strip_locators('全库 1296 条，知识科普 210 条'), '全库 1296 条，知识科普 210 条')

    def test_none_text(self):
        self.assertEqual(strip_locators(None), '')


if __name__ == "__main__":
    unittest.main(verbosity=2)
