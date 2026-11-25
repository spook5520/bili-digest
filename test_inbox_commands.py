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

class MenuShape(unittest.TestCase):
    """菜单是用户唯一能看到自己有什么命令的地方，它由代码生成，所以这里钉住结构。

    两条约束互相对抗：菜单要短到手机上能一屏看完，又必须列出每一个命令
    （test_help_lists_every_command 盯着后者）。解法是 /help 只给一行一个命令，
    别名、示例、参数细节折进 /help all —— 渐进披露，默认不压人。
    """

    def test_help_all_differs_and_discloses_aliases(self):
        short, full = inbox_cli.HELP_TEXT, inbox_cli.run_command("/help all")
        self.assertNotEqual(short, full)
        self.assertIn("别名", full)
        for alias, target in inbox_cli.ALIASES.items():
            self.assertIn("%s=%s" % (alias, target), full,
                          "别名 %s=%s 没写进 /help all，老用户会以为它失效了" % (alias, target))
        # 短菜单不印别名：它和当前菜单顺序不一致，印出来只会误导。
        self.assertNotIn("1=s", short)

    def test_groups_are_a_subset_without_duplicates(self):
        # 分组只覆盖主菜单要展示的那几条，不再要求等于 COMMANDS ——
        # 其余命令仍然可用，只是不占第一屏。
        grouped = [code for _title, codes in inbox_cli.GROUPS for code in codes]
        self.assertEqual(len(grouped), len(set(grouped)), "命令在分组里重复了")
        self.assertTrue(set(grouped) <= set(inbox_cli.COMMANDS), "分组里有不存在的命令")

    def test_menu_lists_core_and_full_lists_everything(self):
        """主菜单只放核心三条，全量折进 /help all。

        依据：本机 20 条白名单消息里，除 /help 外的命令零使用。命令是快捷方式，
        不是说明书（Google 对话设计指南：不要让用户去背命令表）。但「不展示」
        不等于「不可用」—— so 全量必须还能查到，否则就是偷偷砍功能。
        """
        short = inbox_cli.run_command("/help")
        for code in ("s", "i", "a"):
            self.assertIn("/" + code, short, "主菜单里少了核心命令 /%s" % code)
        full = inbox_cli.run_command("/help all")
        for code in inbox_cli.COMMANDS:
            self.assertIn("/" + code, full, "/help all 里少了 /%s —— 那是偷偷砍功能" % code)

    def test_menu_mentions_natural_language(self):
        # 菜单得告诉人「不用记命令」，否则它存在的意义只剩背语法。
        text = inbox_cli.run_command("/help")
        self.assertIn("直接说人话", text)

    def test_menu_has_no_ascii_table(self):
        # 私信是纯文本、无等宽字体；表格式对齐在手机上必散架。
        text = inbox_cli.run_command("/help")
        for ch in "┌└│─┼":
            self.assertNotIn(ch, text, "菜单里出现了表格字符 %s" % ch)


class DiscoverCommands(unittest.TestCase):
    """入库主线：先 /i 搜候选，再 /a 按序号采纳。此前这条路径只有自然语言入口。"""

    def test_search_lists_candidates(self):
        seen = []

        def fake(*argv, **kwargs):
            seen.append(argv)
            return "ok"

        with mock.patch.object(inbox_cli, "_kb", fake):
            inbox_cli.run_command("/i 强化学习")
        self.assertEqual(seen, [("discover", "--keyword", "强化学习")])

    def test_adopt_takes_serial_numbers(self):
        seen = []

        def fake(*argv, **kwargs):
            seen.append(argv)
            return "ok"

        with mock.patch.object(inbox_cli, "_kb", fake):
            inbox_cli.run_command("/a 1,3")
        self.assertEqual(seen, [("discover", "--adopt", "1,3")])

    def test_missing_argument_explains_the_pair(self):
        # 缺参数时要说清 /i 与 /a 是一对，否则用户不知道该拿序号做什么。
        self.assertIn("用法", inbox_cli.run_command("/i"))
        self.assertIn("用法", inbox_cli.run_command("/a"))
        self.assertIn("/a", inbox_cli.run_command("/i"))


class SearchParsing(unittest.TestCase):
    """search 的文本输出 → 列表卡的数据行。

    两条必须成立：续行不能丢（第 3 条实测折过行），BV 号要被摘出来单独放 ——
    BV 混在正文里会被正文的截断吃掉，而没有 BV 就没法回查是哪条视频。
    """

    def test_parses_numbered_items(self):
        text = ("  混合检索 命中 2 条（top-k=2）\n"
                "  [1] [观众评论 1 inuink] 前半句 · BVxxxxxxxxxx\n"
                "  [2] [AI 洞察] 另一句 · BVxxxxxxxxxx")
        items = inbox_cli.parse_search(text)
        self.assertEqual([i["n"] for i in items], [1, 2])
        self.assertEqual(items[0]["bv"], "BVxxxxxxxxxx")
        self.assertEqual(items[1]["tag"], "AI 洞察")

    def test_continuation_line_joins_previous(self):
        text = "  [1] [AI 洞察] 第一段\n  第二段接在后面"
        items = inbox_cli.parse_search(text)
        self.assertEqual(len(items), 1)
        self.assertIn("第二段", items[0]["text"])

    def test_emoji_in_tag_is_stripped(self):
        # 👍 在没有 emoji 字形的字体里渲成方框。
        text = "  [1] [观众评论 👍3 某人] 正文 · BVxxxxxxxxxx"
        self.assertNotIn("👍", inbox_cli.parse_search(text)[0]["tag"])


if __name__ == "__main__":
    unittest.main(verbosity=2)