"""机制存活探针：每个机制「有没有人在用」，而不是「用得怎么样」。

## 为什么需要

今晚所有发现都是被动倒推的：等下游指标劣化，然后回头查 ——
**滞后，而且依赖有人盯着。**

而更早的信号是这个：**那个机制有没有被调用过。**

    机制              它服务的消费者       存活信号
    pick_log          加权/反馈回路        pick 的调用量（现在 3）
    kb_ask            query_log            最近 N 天的 question 数
    usage_log join    正确性权重           能 join 上的比例
    cite_edge         引用追溯             带边的条目占比（旧数据 0）

**一个机制如果没人调用，它就不是「指标低」，是「这个功能不存在」。**
而 3 行和 0 在聚合率里长得一样，在探针上不一样。

## 这是「没有」的第六种

    从来没有      未配置
    还没有        迁移没跑
    暂时没有      正在启动
    本来就没有    正常空集
    有了但坏了    故障
    从未被使用    机制存在但消费者为 0      <- 这一种，指标上看起来像「正常」

前五种都能在产出那句话的地方判出来。**第六种判不出来** ——
它要求那个机制之外的东西（调用计数、时间跨度）才看得见。
所以它必须单独探，而不是指望机制自己报。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime, timezone

from bili_digest.paths import DB

DAY = 86400


def _has(con, table: str) -> bool:
    return con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def _count(con, sql: str, args=()) -> int:
    try:
        return con.execute(sql, args).fetchone()[0] or 0
    except Exception:
        return 0


def probe(con, days: int = 7) -> list[dict]:
    """每个机制一条：存活 / 从未被使用 / 未安装。"""
    import time
    since = int(time.time()) - days * DAY
    out = []

    def add(name, serves, n, extra="", thin=20):
        # 三档，不是两档。
        #
        #   0            从未被使用   机制存在，但消费者为 0
        #   0 < n < thin 太薄         调过，但那次可能是测试 —— **3 行和 3000 行不该同一档**
        #   n >= thin    在用
        #
        # 第一版只分「有过一次 / 没有」，而 `pick_log` 3 行被标成「在用」——
        # 那让探针只回答了「有没有」，没回答「是不是真的在走」，
        # 而后者才是「这个功能存在吗」的实际含义。
        if n == 0:
            state = "unused"
        elif n < thin:
            state = "thin"
        else:
            state = "live"
        out.append({"mechanism": name, "serves": serves, "count": n,
                    "state": state, "extra": extra})

    # pick：唯一说「这条对」的信号
    if _has(con, "pick_log"):
        add("pick_log", "边权重的真值", _count(con, "SELECT COUNT(*) FROM pick_log"),
            "显式反馈 —— 需要人专门跑一条命令")
    else:
        out.append({"mechanism": "pick_log", "serves": "边权重的真值", "count": 0,
                    "state": "absent", "extra": "表不存在"})

    # kb_ask：query_log 的消费者
    n_ask = _count(con, "SELECT COUNT(*) FROM query_log WHERE mode='ask' AND ts >= ?", (since,))
    add("kb_ask", "query_log 的行", n_ask, f"最近 {days} 天的 question 数")

    # usage join：正确性权重的唯一来源
    if _has(con, "usage_log") and _has(con, "query_log"):
        n_use = _count(con, "SELECT COUNT(*) FROM usage_log WHERE kind='expand'")
        add("usage_log(expand)", "正确性权重", n_use, "隐式反馈 —— 展开即采纳")
    else:
        out.append({"mechanism": "usage_log(expand)", "serves": "正确性权重", "count": 0,
                    "state": "absent", "extra": "表不存在 —— 还没跑过任何 expand"})

    # cite_edge：引用追溯
    if _has(con, "cite_edge"):
        n_edge = _count(con, "SELECT COUNT(DISTINCT claim_block_id) FROM cite_edge")
        n_items = _count(con, "SELECT COUNT(DISTINCT item_uid) FROM content_block WHERE kind IN ('key_points','insights')")
        pct = (n_edge / n_items) if n_items else 0
        out.append({"mechanism": "cite_edge", "serves": "引用追溯", "count": n_edge,
                    "state": "live" if n_edge else "unused",
                    "extra": f"带边的条目 {n_edge}/{n_items} = {pct:.0%}（旧数据没有边）"})
    else:
        out.append({"mechanism": "cite_edge", "serves": "引用追溯", "count": 0,
                    "state": "absent", "extra": "表不存在 —— 还没跑过任何 derive"})

    return out


def cmd_probe(args) -> int:
    con = sqlite3.connect(str(DB))
    try:
        rows = probe(con, args.days)
    finally:
        con.close()
    if args.json:
        import json
        sys.stdout.buffer.write(json.dumps(rows, ensure_ascii=False).encode("utf-8"))
        sys.stdout.buffer.write(b"\n")
        return 0
    MARKS = {"live": "✓ 在用", "thin": "! 太薄", "unused": "· 从未被使用", "absent": "? 未安装"}
    thin = [r for r in rows if r["state"] in ("thin", "unused")]
    print()
    print("  ── 机制存活 ─────────────────────────────")
    print()
    for r in rows:
        print(f"  [{MARKS[r['state']]:<12}] {r['mechanism']:<20} {r['count']:>6}")
        print(f"                 服务 {r['serves']}" + (f" · {r['extra']}" if r["extra"] else ""))
    print()
    if thin:
        print(f"  {len(thin)} 个机制没被真正走到（从未使用或太薄）—— 那不是「指标低」，是功能没在用。")
        print("  它们和「正常」在聚合率里长得一样；这里才分得开。")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="kb-probe")
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_probe)
    a = p.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    raise SystemExit(main())