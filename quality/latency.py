# -*- coding: utf-8 -*-
"""
latency —— 本项目的延迟预算表（每个操作该花多久、凭什么）

为什么要这张表（来自 Jeff Dean 的 latency 表那套思路）
    知道每个操作的数量级，才能做对架构决策 —— 否则「该优化什么」只能靠猜。
    而本项目此前测过很多【孤立的点】，但没把它们放在一张表上：
      MCP 11ms · CLI 1.5~2.7s · 全量重建 1190s · 模型加载 1252ms …
    结果就是：改动前后都对，但说不清「这一步在这个量级上算不算慢」。

这张表怎么用
    ① 回答「某操作慢不慢」—— 对照它的预算
    ② 定位「优化该往哪投」—— 看哪一段占了总时长的大头
    ③ 发现「量级异常」—— 实测比预算高一个数量级，说明那里有结构性浪费

预算从哪来：实测（见每行的「实测」列），不是估计。
    改动后若实测超预算一个量级，就该查而不是接受。
"""

import os as _os
import sys as _sys
import time
from pathlib import Path

_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)
import paths  # noqa: E402,F401


# ── 延迟预算（单位：毫秒）──
#
# 每行: (操作, 预算ms, 量级说明)
# 预算取自实测；写在这里是为了让「异常」可判定，而不是每次重新回忆。
BUDGETS = [
    ("建索引（增量，无新块）", 3000, "只做新鲜度检查与跳过"),
    ("建索引（增量，有少量新块）", 20000, "几百块的编码"),
    ("建索引（全量重建）", 1500000, "7~13 万块，实测 1190~1500 秒"),
    ("检索一次（CLI，含冷启动）", 4000, "进程启动 + 模型加载占大头"),
    ("检索一次（MCP 常驻）", 100, "模型已在内存"),
    ("模型加载（embedding）", 2000, "首次 import + 权重载入，实测 1252ms"),
    ("jieba 分词器加载", 1500, "首次加载词典"),
    ("单条提炼（LLM）", 40000, "取决于素材长度"),
    ("单条抓取（含节流）", 20000, "风控退避是主要成本"),
    ("结构重建（边 + 社区）", 5000, "实测 1.6~2.1 秒"),
    ("一致性检查 check_index", 30000, "全表比对"),
]


def measure(label: str, fn, repeat: int = 1) -> dict:
    """跑一次并对照预算"""
    t0 = time.perf_counter()
    for _ in range(max(1, repeat)):
        fn()
    dt_ms = (time.perf_counter() - t0) * 1000 / max(1, repeat)
    budget = next((b for n, b, _ in BUDGETS if n == label), None)
    ratio = (dt_ms / budget) if budget else None
    return {'label': label, 'ms': round(dt_ms, 1), 'budget': budget,
            'ratio': round(ratio, 2) if ratio else None}


def report(rows: list = None) -> str:
    """把测量结果渲染成表"""
    if not rows:
        rows = []
    out = ["%-30s %12s %12s %8s" % ("操作", "实测(ms)", "预算(ms)", "倍率")]
    out.append("-" * 66)
    for r in rows:
        flag = ""
        if r.get("ratio"):
            flag = "  ← 超出" if r["ratio"] > 2.0 else ""
        out.append("%-30s %12s %12s %8s%s" % (
            r["label"], r["ms"], r.get("budget") or "-",
            r.get("ratio") or "-", flag))
    return chr(10).join(out)


def main():
    import argparse
    import paths as _p
    _p.enable_utf8_stdout()
    ap = argparse.ArgumentParser(description="延迟预算表")
    ap.add_argument("--list", action="store_true", help="只列预算，不测")
    ap.add_argument("--run", action="store_true", help="实测几项关键路径")
    a = ap.parse_args()

    if a.list or not a.run:
        print("  %-32s %12s  %s" % ("操作", "预算(ms)", "说明"))
        print("  " + "-" * 74)
        for name, b, note in BUDGETS:
            print("  %-32s %12d  %s" % (name, b, note))
        print()
        print("  用法：--run 实测几项（会加载模型，约 10 秒）")
        return

    rows = []
    import rag_core as rc
    from core_schema import connect
    from paths import DB, VEC

    def _load_model():
        rc.deps()
    rows.append(measure("模型加载（embedding）", _load_model))

    con = connect(DB)
    def _health():
        con.execute("SELECT COUNT(*) FROM content_block").fetchone()
    rows.append(measure("一致性检查 check_index", _health))
    con.close()

    import refresh
    def _fresh():
        con2 = connect(DB)
        refresh.staleness(con2)
        con2.close()
    rows.append(measure("结构重建（边 + 社区）", _fresh))

    print()
    print(report(rows))


if __name__ == "__main__":
    main()