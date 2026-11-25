#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_selfheal -- 自愈动作的预检（无网络、无 DB）

为什么要有：
  selfheal 的 seg 动作把模块路径写成 bili_digest.ingest.seg_boundary（实际在
  distill/），计划里却显示「(自动) seg · 约 30s」。执行时只打一个 ✗ 就过去了，
  于是「切段完整性」这个 WARN 挂了一个多月没人察觉。

  这不是「修不了」，是「修复命令一次都没成功过」，而它看起来一直在工作。
  所以检查必须发生在计划阶段：跑不通的动作不该显示成「(自动)」。
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from bili_digest.quality.selfheal import preflight


class Preflight(unittest.TestCase):
    def test_real_module_passes(self):
        self.assertEqual(preflight(["bili_digest.retrieve.keywords", "--build"]), (True, ""))

    def test_seg_boundary_lives_in_distill_not_ingest(self):
        # 这一条就是那个挂了一个多月的 WARN 的根因
        self.assertTrue(preflight(["bili_digest.distill.seg_boundary", "--build"])[0])
        ok, err = preflight(["bili_digest.ingest.seg_boundary"])
        self.assertFalse(ok, "ingest 下没有 seg_boundary，这里必须判失败")
        self.assertIn("模块不存在", err)

    def test_cli_subcommand_is_not_checked(self):
        # ["bili_digest", "index"] 是 CLI 子命令，不是模块 —— 交给 CLI 自己报错
        self.assertEqual(preflight(["bili_digest", "index"]), (True, ""))

    def test_missing_module_rejected(self):
        self.assertFalse(preflight(["bili_digest.nope.nothere"])[0])

    def test_flags_ignored(self):
        # --build / -x 不能被当成模块名
        self.assertTrue(preflight(["--build", "bili_digest.retrieve.keywords"])[0])


if __name__ == "__main__":
    unittest.main()
