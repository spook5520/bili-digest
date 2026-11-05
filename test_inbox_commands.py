#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
test_inbox_commands -- 私信命令表的单元测试（无网络、无模型）

为什么要有这个：
  /help 这张表是"用户唯一能看到自己有什么命令"的地方，而它由代码生成。
  加一条命令忘了改菜单、删一条命令忘了删分支，都会让表与实际能力分叉 ——
  那是本项目最常犯的一类错（同一个事实两处各写一遍）。这里用表驱动锁住。

设计原则：
  · 只用标准库 unittest，与 test_core 一致
  · 不跑子进程：_kb 一律用假实现替掉，测的是路由而不是 kb 本身
"""

import contextlib
import io
import json
import sys
import unittest
from unittest import mock

from bili_digest.ingest import bili_inbox as inbox_mod
from bili_digest.ingest import inbox_cli


class CommandRouting(unittest.TestCase):
    """斜杠文本怎么被分流：命中命令、缺参数、未知命令、普通文本。"""

    def test_help_lists_every_command(self):
        text = inbox_cli.run_command("/help")
        for code in inbox_cli.COMMANDS:
            self.assertIn("/" + code, text, "菜单里少了 /%s" % code)

    def test_help_is_an_alias_too(self):
        self.assertEqual(inbox_cli.run_command("/?"), inbox_cli.run_command("/help"))
        self.assertEqual(inbox_cli.run_command("/0"), inbox_cli.run_command("/help"))

    def test_plain_text_is_not_a_command(self):
        # 自然语言永远不该被命令层吞掉，它要落到 Eval。
        for text in ("库里有没有讲 Ollama 的", "这个视频讲了什么", ""):
            self.assertIsNone(inbox_cli.run_command(text))

    def test_leading_space_is_tolerated(self):
        # 误敲前导空格不该让命令失效，也不该让普通文本变成命令。
        seen = []

        def fake(*argv, **kwargs):
            seen.append(argv)
            return "ok"

        with mock.patch.object(inbox_cli, "_kb", fake):
            inbox_cli.run_command("   /s Docker")
        self.assertEqual(seen, [("search", "Docker")])
        self.assertIsNone(inbox_cli.run_command("   库里有没有讲 Ollama 的"))

    def test_unknown_slash_falls_through(self):
        # 未知的 / 开头不吞：那可能是自然语言，交给上层判断。
        self.assertIsNone(inbox_cli.run_command("/nope"))
        # 只打一个 / 等于求助，给菜单。
        self.assertEqual(inbox_cli.run_command("/"), inbox_cli.run_command("/help"))


class ArgumentHandling(unittest.TestCase):

    def test_missing_argument_shows_usage(self):
        for code in ("s", "e", "w"):
            text = inbox_cli.run_command("/" + code)
            self.assertIn("用法", text, "/%s 缺参数时应给用法" % code)

    def test_command_calls_the_matching_subcommand(self):
        seen = []

        def fake(*argv, **kwargs):
            seen.append(argv)
            return "ok"

        with mock.patch.object(inbox_cli, "_kb", fake):
            inbox_cli.run_command("/s Docker")
            inbox_cli.run_command("/t")
        self.assertEqual(seen[0], ("search", "Docker"))
        self.assertEqual(seen[1], ("stats",))

    def test_numeric_alias_reaches_the_same_subcommand(self):
        seen = []

        def fake(*argv, **kwargs):
            seen.append(argv)
            return "ok"

        with mock.patch.object(inbox_cli, "_kb", fake):
            inbox_cli.run_command("/1 Docker")
            inbox_cli.run_command("/s Docker")
        self.assertEqual(seen[0], seen[1], "/1 和 /s 应落到同一条 kb 子命令")

    def test_trends_needs_a_mode(self):
        seen = []

        def fake(*argv, **kwargs):
            seen.append(argv)
            return "ok"

        with mock.patch.object(inbox_cli, "_kb", fake):
            inbox_cli.run_command("/k")
            inbox_cli.run_command("/k 8")
            inbox_cli.run_command("/k Ollama")
        self.assertEqual(seen[0], ("trends", "--hot", "8"))       # 裸调用给个默认
        self.assertEqual(seen[1], ("trends", "--hot", "8"))
        self.assertEqual(seen[2], ("trends", "--first", "Ollama"))

    def test_highlights_without_target_explains_itself(self):
        self.assertIn("用法", inbox_cli.run_command("/h"))


class LookupDetection(unittest.TestCase):
    """哪些问句能由检索直接回答，哪些必须交给模型。

    这张表的第二条是**已知的漏**：判据故意写窄，宁可让边缘句式走模型，
    也不要把统计类问句拐进检索。漏掉的代价是多花一次模型，拐错的代价是答非所问。
    """

    def test_recognised(self):
        for text in ("库里有没有讲 Docker 的", "库中收录了什么", "帮我查一下库里有没有 Ollama"):
            self.assertTrue(inbox_cli.looks_like_lookup(text), text)

    def test_left_to_the_model(self):
        for text in ("库里条目最多的主题是什么", "这个视频讲了什么", "库里讲弹幕文化的有几条"):
            self.assertFalse(inbox_cli.looks_like_lookup(text), text)



class PullRespectsAllowlist(unittest.TestCase):
    """名单要在 CLI 层也守一遍。

    fetch_dms 返回所有会话（含 B站 系统号）。命令分支在 CLI 里直接跑 kb 并回复，
    不经过 superagent 的 intake，所以 policy 里那份 allowed 管不到它 ——
    不加这道检查，任何人敲 /t 都能拿到库统计。
    """

    def test_strangers_are_skipped(self):
        msgs = [
            {'msg_id': 'ok-1', 'talker': '3546713230936922', 'text': '你好', 'msg_type': 1, 'ts': 1000},
            {'msg_id': 'sys-1', 'talker': '12076317', 'text': '/t', 'msg_type': 1, 'ts': 2000},
        ]
        seen = []

        def fake_fetch(*a, **k):
            return msgs

        class Args:
            mentions_only = False
            dm_only = True          # 不拉 @ 通知，测试只关心私信这条路径
            all = True
            include_shares = False

        captured = []
        with mock.patch.object(inbox_mod, 'fetch_dms', fake_fetch), \
             mock.patch.object(inbox_mod, 'allowed_talkers', lambda: ['3546713230936922']), \
             mock.patch.object(inbox_cli, '_kb', lambda *a, **k: seen.append(a) or 'x'), \
             mock.patch.object(inbox_cli, '_emit', lambda payload: captured.append(payload)):
            inbox_cli.cmd_pull(Args())
        out = captured[-1]
        self.assertEqual(len(out['items']), 1, '名单外的人不该进 items')
        self.assertEqual(out['items'][0]['sender'], '3546713230936922')
        self.assertEqual(out['skipped'], 1)
        self.assertEqual(seen, [], '名单外的命令不该执行')

if __name__ == "__main__":
    unittest.main(verbosity=2)
