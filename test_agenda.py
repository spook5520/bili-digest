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


BASE_TS = 1795000000


def _db(rows, actor="human", every_days=0):
    """schema 必须与真实 query_log 对得上 —— question / actor / ts 三列都用得到。

    早先这里是 `CREATE TABLE query_log (question TEXT)` 的简化 mock。结果
    加 actor 过滤后 SQL 报 no such column，被函数里那句 `except: return []`
    吞成空结果，四个用例挂了三个；而当时的 pre-commit 写
    `if ! cmd | tail -3`，管道退出码取自 tail，照样放行。
    这个 mock 越简化，越测不出真库上的毛病。

    every_days=0 时所有行落在同一天（模拟一次连续查询），
    every_days=n 时逐行拉开 n 天（模拟跨越多个日期的持续关注）。
    """
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE query_log (question TEXT, actor TEXT, ts INTEGER)")
    con.execute("CREATE TABLE open_question (question TEXT)")
    step = max(1, int(every_days)) * 86400 if every_days else 1
    con.executemany(
        "INSERT INTO query_log(question, actor, ts) VALUES(?,?,?)",
        [(q, actor, BASE_TS + i * step) for i, q in enumerate(rows)])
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
        con.executemany("INSERT INTO query_log(question, actor, ts) VALUES(?,?,?)",
                        [("安卓逆向 hook", "agent", BASE_TS + i) for i in range(22)])
        out = agenda.suggest_from_log(con, min_times=3)
        con.close()
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["n"], 3, "只应统计人问的 3 次，不是 25 次")

    def test_probe_queries_are_not_counted(self):
        """probe 是自检，次数再多也不说明有人在关心。"""
        con = _db(["检索"] * 2, actor="human")
        con.executemany("INSERT INTO query_log(question, actor, ts) VALUES(?,?,?)",
                        [("检索", "probe", BASE_TS + i) for i in range(9)])
        out = agenda.suggest_from_log(con, min_times=3)
        con.close()
        self.assertEqual(out, [], "2 次人 + 9 次 probe 不该达到阈值")

    def test_spread_over_days_outranks_one_burst(self):
        """持续关注要排在单次连续查询前面 —— 次数衡量强度，天数衡量持续。

        实测：Frida hook 32 次散在 42 天的 7 个日期里；强化学习 16 次全挤在
        11-25 04:19–04:45 的 26 分钟内。按次数排会把后者排到前面，读起来像
        「最关心强化学习」，其实那是一次没查到的连续重试。
        """
        con = _db(["强化学习"] * 16)                       # 16 次同一时刻
        con.executemany(
            "INSERT INTO query_log(question, actor, ts) VALUES(?,?,?)",
            [("Frida hook", "human", BASE_TS + i * 86400 * 6) for i in range(8)])
        out = agenda.suggest_from_log(con, min_times=3)
        con.close()
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0]["q"], "Frida hook",
                         "跨 8 个日期的 8 次应排在 1 个日期的 16 次之前")
        self.assertEqual(out[0]["n"], 8)
        self.assertEqual(out[0]["d"], 8)
        self.assertEqual(out[1]["d"], 1)


if __name__ == "__main__":
    unittest.main()
