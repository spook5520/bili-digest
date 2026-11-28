#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_agenda -- suggest_from_log 的两条判据（无网络，用内存库）

为什么要有：
  这个函数在 2026-11-25 之前同时踩了两个错，而且方向相反 ——
    ① 套了 match_content 的泛词门槛，把「安卓逆向 hook」（出现 35 次、
       问得最多的一条）判成「纯泛词」扔掉。它的组成词单个看都是高频词，
       组合起来却正是这人最真实的关注点。
    ② 用 GROUP BY question 精确分组，把 frida hook(23) 与 Frida hook(16)
       分成两行 —— 合计 39 次的同一件事，看起来像两件。
  两个错叠在一起，恰好让「最该被看见的那条」消失。
"""
import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from bili_digest.quality import agenda


def _db(rows, actor="human"):
    """schema 必须带 actor —— 真实表有这一列，而 suggest_from_log 会用它过滤。

    早先这里是 `CREATE TABLE query_log (question TEXT)` 的简化 mock，
    于是加过滤后 SQL 报 no such column，被函数里那句 `except: return []`
    吞成空结果，四个测试挂了三个 —— 而当时的 pre-commit 用
    `if ! cmd | tail -3` 判断，管道退出码取自 tail，照样放行。
    """
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE query_log (question TEXT, actor TEXT)")
    con.execute("CREATE TABLE open_question (question TEXT)")
    con.executemany("INSERT INTO query_log(question, actor) VALUES(?,?)",
                    [(q, actor) for q in rows])
    return con


class SuggestFromLog(unittest.TestCase):
    def test_case_and_space_variants_merge(self):
        """大小写不同的同一句话要合并 —— 否则合计 39 次的事看起来像两件。"""
        con = _db(["Frida hook"] * 16 + ["frida hook"] * 23)
        out = agenda.suggest_from_log(con, min_times=3)
        con.close()
        self.assertEqual(len(out), 1, "Frida hook / frida hook 应合并成一条")
        self.assertEqual(out[0]["n"], 39)

    def test_high_df_words_do_not_drop_a_real_question(self):
        """「安卓逆向 hook」不能因为组成词高频就被滤掉。

        它的每个词单独看都是 df 高的常见词，但组合起来是这个人问得最多的事
        （35 次）。用 match_content 的泛词门槛判断「有没有信息量」是错位的。
        """
        con = _db(["安卓逆向 hook"] * 35)
        out = agenda.suggest_from_log(con, min_times=3)
        con.close()
        self.assertEqual(len(out), 1, "高频词组成的问题不能整条消失")
        self.assertEqual(out[0]["q"], "安卓逆向 hook")

    def test_pure_stopwords_still_filtered(self):
        """纯停用词仍然要滤掉 —— 判据边界别从一端滑到另一端。"""
        con = _db(["怎么"] * 5)
        out = agenda.suggest_from_log(con, min_times=3)
        con.close()
        self.assertEqual(out, [])

    def test_distinct_questions_stay_separate(self):
        """不做词集包含合并：「Frida」与「Frida hook 怎么用」可能是不同的追问。"""
        con = _db(["Frida"] * 10 + ["Frida hook 怎么用"] * 10)
        out = agenda.suggest_from_log(con, min_times=3)
        con.close()
        self.assertEqual(len(out), 2)

    def test_agent_queries_are_not_counted(self):
        """agent 自己反复查的词不能算「人反复在问」。

        实测：安卓逆向 hook 35 次里 22 次是 agent，Frida 24 次里 9 次。
        discover 把「Frida hook(42次)」报成用户需求，其中 22 次是系统的回声。
        """
        con = _db(["安卓逆向 hook"] * 3, actor="human")
        con.executemany("INSERT INTO query_log(question, actor) VALUES(?,?)",
                        [("安卓逆向 hook", "agent")] * 22)
        out = agenda.suggest_from_log(con, min_times=3)
        con.close()
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["n"], 3, "只应统计人问的 3 次，不是 25 次")

    def test_probe_queries_are_not_counted(self):
        """probe 是自检，次数再多也不说明有人在关心。"""
        con = _db(["检索"] * 2, actor="human")
        con.executemany("INSERT INTO query_log(question, actor) VALUES(?,?)",
                        [("检索", "probe")] * 9)
        out = agenda.suggest_from_log(con, min_times=3)
        con.close()
        self.assertEqual(out, [], "2 次人 + 9 次 probe 不该达到阈值")


if __name__ == "__main__":
    unittest.main()
