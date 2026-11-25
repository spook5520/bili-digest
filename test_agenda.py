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


def _db(rows):
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE query_log (question TEXT)")
    con.execute("CREATE TABLE open_question (question TEXT)")
    con.executemany("INSERT INTO query_log(question) VALUES(?)", [(q,) for q in rows])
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


if __name__ == "__main__":
    unittest.main()
