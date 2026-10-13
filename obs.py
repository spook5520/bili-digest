#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
obs —— 检索的可观测性

为什么这个模块先于「反馈回路」存在
    控制论的经典命题：**不可观测的量无法被控制**。

    上一轮我说这个系统「缺第三条回路（检索质量反馈）」。但更靠前的缺口是：
    检索质量根本【没有被观测】——
        · 不知道哪些查询返回了空
        · 不知道哪条结果被用到
        · 不知道哪类查询耗时异常

    没有观测，就没有反馈的输入；任何参数调整都是开环盲调
    （只能靠离线评测集，而评测集是合成的 —— 天生偏向字面匹配）。
    所以先解决「看得见」，再谈「闭环」。

记录什么（最小集，避免为观测而付出过多代价）
    ts          时间
    question    查询原话
    mode        检索模式（hybrid / partitioned）
    granularity 粒度（block / item / topic）
    n_hits      命中数（0 说明「查不到」—— 这是最有价值的信号）
    top_uid     最高分结果（便于后续做「这条被用到了吗」的关联）
    ms          耗时
    filt        时间过滤等参数（JSON）

怎么用（现在能做的分析）
    · 空结果率      哪些查询查不到 → 内容缺口 or 查询改写问题
    · 高频查询      反复问同一件事 → 该做成主题页
    · 慢查询        耗时分布尾部 → 索引/参数问题

    python obs.py --report
    python obs.py --empty           只看返回空的查询
"""

import argparse
import json
import sys
import time
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))


def ensure_table(con):
    con.execute("""
    CREATE TABLE IF NOT EXISTS query_log (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        ts         INTEGER NOT NULL,
        question   TEXT NOT NULL,
        mode       TEXT,
        granularity TEXT,
        n_hits     INTEGER,
        top_uid    TEXT,
        ms         REAL,
        filt       TEXT
    )""")
    con.execute("CREATE INDEX IF NOT EXISTS idx_ql_ts ON query_log(ts)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_ql_hits ON query_log(n_hits)")


def log_query(con, question: str, *, mode: str = None, granularity: str = None,
              n_hits: int = 0, top_uid: str = None, ms: float = 0.0,
              filt: dict = None, commit: bool = True):
    """记一次检索

    失败不抛异常 —— 观测不该成为主流程的失败点（这是观测的常见反模式：
    为了记日志把功能搞挂）。所以这里吞掉异常，只保证「尽力记录」。
    """
    try:
        ensure_table(con)
        con.execute(
            "INSERT INTO query_log(ts,question,mode,granularity,n_hits,top_uid,ms,filt) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (int(time.time()), question, mode, granularity, n_hits, top_uid,
             round(ms, 1), json.dumps(filt, ensure_ascii=False) if filt else None))
        if commit:
            con.commit()
    except Exception:
        pass


def report(con, only_empty: bool = False, limit: int = 25):
    ensure_table(con)
    tot = con.execute("SELECT COUNT(*) n FROM query_log").fetchone()[0]
    if not tot:
        print("  还没有查询记录（跑几次 kb.py search 就有了）")
        return
    empty = con.execute("SELECT COUNT(*) n FROM query_log WHERE n_hits=0").fetchone()[0]
    avg_ms = con.execute("SELECT AVG(ms) a FROM query_log").fetchone()[0] or 0
    slow = con.execute("""SELECT question, ms FROM query_log
                          ORDER BY ms DESC LIMIT 5""").fetchall()

    print(f"═══ 检索观测 ═══")
    print(f"  总查询 {tot} · 空结果 {empty} ({empty/tot*100:.1f}%) · 平均 {avg_ms:.0f}ms")
    print(f"\n  空结果率是这里最有价值的信号 —— 它同时指向两种问题：")
    print(f"    ① 内容缺口（库里确实没有）")
    print(f"    ② 查询改写缺失（有内容但说法不匹配）")
    print(f"  区分两者需要人工看几条，然后决定加内容还是加改写。")

    if only_empty or empty:
        print(f"\n  ── 返回空的查询（{'全部' if not only_empty else '只列这些'}）──")
        for r in con.execute("""SELECT question, granularity, ts FROM query_log
                                WHERE n_hits=0 ORDER BY ts DESC LIMIT ?""", (limit,)):
            t = time.strftime("%m-%d %H:%M", time.localtime(r["ts"]))
            print(f"    [{t}] ({r['granularity'] or '-'}) {r['question'][:50]}")

    if not only_empty:
        print(f"\n  ── 最慢的查询 ──")
        for r in slow:
            print(f"    {r['ms']:>7.0f}ms  {r['question'][:48]}")

        print(f"\n  ── 重复查询（问过多次 → 该考虑做成主题页）──")
        for r in con.execute("""SELECT question, COUNT(*) n FROM query_log
                                GROUP BY question HAVING n>=2
                                ORDER BY n DESC LIMIT 10"""):
            print(f"    {r['n']:>3}×  {r['question'][:48]}")


def main():
    ap = argparse.ArgumentParser(description="检索的可观测性")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--empty", action="store_true", help="只看返回空的查询")
    ap.add_argument("--clear", action="store_true", help="清空日志")
    a = ap.parse_args()

    from core_schema import connect
    from paths import DB
    con = connect(DB)
    con.row_factory = __import__("sqlite3").Row

    if a.clear:
        ensure_table(con)
        con.execute("DELETE FROM query_log")
        con.commit()
        print("  已清空查询日志")
    else:
        report(con, only_empty=a.empty)
    con.close()


if __name__ == "__main__":
    main()
