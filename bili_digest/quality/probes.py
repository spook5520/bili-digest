"""机制存活探针：报速率，不报次数。

## 为什么不是次数

第一版报 `pick_log: 3` 与 `kb_ask: 47`，然后用一个绝对阈值分档 —— **那是错的，
而错的地方不在阈值取多少，在拿次数当可比的量：**

    pick_log   3 次 / 全部历史（可能三个月）   -> 0.03 次/天
    kb_ask    47 次 / 最近 7 天               -> 6.7 次/天

**差 200 倍，而 3 和 47 看起来只差 15 倍。** 用绝对计数比较两个不同时间跨度的东西，
和「把 5 个返回块全记成用过了」是同一种错：**用一个尺度去量两个不同分母的量。**

## 也不打「太薄」标签

这个库没有基线，任何人定的阈值都是猜。**速率 + 时间跨度本身就够读了** ——
0.03/天 和 6.7/天 摆在一起，不需要标签告诉你哪个薄。

## 同一个 0，两个处理

这是第六种「没有」内部还要再分的地方：

    表不存在 + 从没 derive 过   还没有（功能建了，还没触发）   等它自然发生
    表存在 + 有行               在用
    表存在 + 零行               从未被使用                     要改交互

`cite_edge` 现在是第一种 —— 等下次提炼自然长出来。
而 `pick_log` 是第三种 —— **它要改的是 pick 的成本，不是等。**
**同一个 0，处方相反；所以探针必须把它们分开报，否则那行字不告诉你下一步做什么。**
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time

from bili_digest.paths import DB

DAY = 86400


def _has(con, table: str) -> bool:
    return con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def _count(con, sql: str, args=()):
    """数行。**失败返回 None，不是 0。**

    OneUptime 那篇讲 Prometheus 的文章有这一句，它正好打在这里：

      > A numeric zero inserted by a query fallback does not supply that evidence.
      > Define the state of the observation before displaying the business value.

    而「健康零」需要两个证据：**② instrumentation 在跑（这张表真的能查），
    ② 有足够的历史算速率。** 一个被 except 吞掉、返回 0 的查询，两样都不给 ——
    而它在界面上看起来和「确实是零」一模一样。

    所以失败返回 None，由调用方报 `unknown`：**观测失败本身就是一种状态。**
    """
    try:
        row = con.execute(sql, args).fetchone()
        return (row[0] or 0) if row else 0
    except Exception:
        return None


def _span(con, sql: str) -> float:
    """第一次到最后一次之间有多少天。少于一天按一天算 —— 否则速率会无穷大。"""
    try:
        lo, hi = con.execute(sql).fetchone()
    except Exception:
        return 0.0
    if not lo:
        return 0.0
    return max((hi or lo) - lo, DAY) / DAY


def probe(con) -> list[dict]:
    now = int(time.time())
    out = []

    def add(name, serves, n, span, state, note=""):
        if n is None:
            # 查询失败 —— 那不是零，是「不知道」
            out.append({"mechanism": name, "serves": serves, "count": None,
                        "span_days": None, "rate_per_day": None,
                        "state": "unknown", "note": note or "查询失败 —— 观测不到，不是零"})
            return
        rate = (n / span) if span else None
        out.append({"mechanism": name, "serves": serves, "count": n,
                    "span_days": round(span, 1), "rate_per_day": (round(rate, 3) if rate is not None else None),
                    "state": state, "note": note})

    # pick：唯一说「这条对」的信号
    if _has(con, "pick_log"):
        n = _count(con, "SELECT COUNT(*) FROM pick_log")
        span = _span(con, "SELECT MIN(ts), MAX(ts) FROM pick_log")
        # 实测：三条记录跨 685 秒 —— 那是【一次性记录】，不是持续使用。
        # 而 `_span` 把不足一天按一天算，于是速率读作 3/天而不是 378/天 ——
        # **保守，但不沉默**。而「跨 0.0 天」这个数本身就在说「只在一批里出现过」。
        note = "显式反馈；需要人专门跑一条命令"
        if 0 < n and span <= 1.0:
            note += " —— 而它只跨了不到一天：那是【一次性记录】，不是持续使用"
        add("pick_log", "边权重的真值", n, span, "unused" if n == 0 else "live", note)
    else:
        add("pick_log", "边权重的真值", 0, 0.0, "absent", "表不存在")

    # kb_ask
    n = _count(con, "SELECT COUNT(*) FROM query_log WHERE mode='ask'")
    span = _span(con, "SELECT MIN(ts), MAX(ts) FROM query_log WHERE mode='ask'")
    add("kb_ask", "query_log 的行", n, span, "unused" if n == 0 else "live")

    # usage_log(expand)
    if _has(con, "usage_log"):
        n = _count(con, "SELECT COUNT(*) FROM usage_log WHERE kind='expand'")
        span = _span(con, "SELECT MIN(at), MAX(at) FROM usage_log WHERE kind='expand'")
        add("usage_log(expand)", "正确性权重", n, span, "unused" if n == 0 else "live", "隐式反馈；展开即采纳")
    else:
        add("usage_log(expand)", "正确性权重", 0, 0.0, "absent", "表不存在 —— 还没跑过任何 expand")

    # cite_edge：同一个 0 要分两种
    n_items = _count(con, "SELECT COUNT(DISTINCT item_uid) FROM content_block WHERE kind IN ('key_points','insights')")
    if not _has(con, "cite_edge"):
        add("cite_edge", "引用追溯", 0, 0.0, "not-yet",
            "还没有：功能建了、还没触发 —— 下次提炼会自然长出来，不用管")
    else:
        n = _count(con, "SELECT COUNT(DISTINCT claim_block_id) FROM cite_edge")
        if n == 0:
            add("cite_edge", "引用追溯", 0, 0.0, "unused",
                "从未被使用：表在、有 {0} 个条目可写边，而一条都没有 —— 要查 derive 有没有接上".format(n_items))
        else:
            add("cite_edge", "引用追溯", n, 0.0, "live", f"{n}/{n_items} 个条目带边")

    return out


def cmd_probe(args) -> int:
    con = sqlite3.connect(str(DB))
    try:
        rows = probe(con)
    finally:
        con.close()
    if args.json:
        sys.stdout.buffer.write(json.dumps(rows, ensure_ascii=False).encode("utf-8"))
        sys.stdout.buffer.write(b"\n")
        return 0
    MARKS = {"live": "✓ 在用", "unused": "· 从未被使用", "not-yet": "○ 还没有",
             "absent": "? 未安装", "unknown": "⚠ 观测不到"}
    print()
    print("  ── 机制存活 ──────────────────────────────────────")
    print()
    for r in rows:
        rate = f"{r['rate_per_day']}/天" if r["rate_per_day"] is not None else "—"
        span = f"跨 {r['span_days']} 天" if r["span_days"] else "无跨度"
        cnt = f"{r['count']:>5}" if r["count"] is not None else "    ?"
        print(f"  [{MARKS[r['state']]:<12}] {r['mechanism']:<20} {cnt} 次 · {rate:>8} · {span}")
        if r["note"]:
            print(f"                  {r['note']}")
    print()
    print("  比较看速率，不看次数 —— 不同机制的时间跨度差几个数量级。")
    print("  而同一个 0 分两种：○ 还没有（等它自然发生）· · 从未被使用（要改交互）。")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="kb-probe")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_probe)
    a = p.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    raise SystemExit(main())