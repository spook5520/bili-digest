# -*- coding: utf-8 -*-
"""
flips —— 升级后哪些原本对的查询变错了

依据 RAGFlip（arXiv 2610.07266）
    "Retriever upgrades are typically evaluated using aggregate metrics,
     which can hide regressions on queries the previous retriever already served
     correctly. We study these regressions as negative flips."
    "All replacements improve overall retrieval coverage. Negative flips occur
     in every setting and vary substantially by corpus, retriever, and depth."
    "At k=1, 8.6-37.5% of BM25 successes are lost."

    它建议：用【查询级兼容性】配合聚合质量一起评估。

为什么本项目特别需要
    本项目的实验一直只报平均值。实测踩过：
      SHORT_PENALTY 0.55 → 0.3/0.7，报「零差 30/40」——
      但那是净差，从未检查过「有没有 5 条变好 + 5 条变差」互相抵消。
    平均一样，行为可能完全不同；用户按顺序看结果，变差的就是变差了。

用法
    在 tools/experiment.py 的对照结果上调用，或在任何「两版逐查询 RR」上调用：

      from bili_digest.tools.flips import compare
      compare(base_rr, new_rr, names=[...])
"""

import os as _os
import sys as _sys

ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
from bili_digest import paths  # noqa: E402,F401


def compare(base_rr: list, new_rr: list, names: list | None = None,
            verbose: bool = True) -> dict:
    """base_rr / new_rr 是逐查询的 reciprocal rank（命中为 1/rank，未命中为 0）

    返回 {gained, lost, net, n, lost_idx, gained_idx, note}
    """
    n = min(len(base_rr), len(new_rr))
    gained, lost = [], []
    for i in range(n):
        b, x = float(base_rr[i]), float(new_rr[i])
        if b > 0 and x == 0:
            lost.append(i)
        elif b == 0 and x > 0:
            gained.append(i)

    # 「净差为零」不等于「没有变化」——这正是本模块存在的理由
    net_zero_but_flipped = (not gained and not lost) is False and len(gained) == len(lost)

    out = {
        "n": n,
        "gained": len(gained),
        "lost": len(lost),
        "net": len(gained) - len(lost),
        "gained_idx": gained,
        "lost_idx": lost,
        "masked": net_zero_but_flipped,
        "note": ("净差为零，但 %d 条变好 / %d 条变差互相抵消 —— 只看平均会漏掉"
                 % (len(gained), len(lost))) if net_zero_but_flipped else None,
    }
    if verbose:
        print("  查询级兼容性（%d 条）" % n)
        print("    变好 %2d 条 · 变差 %2d 条 · 净 %+d" % (
            out["gained"], out["lost"], out["net"]))
        if out["masked"]:
            print("    ⚠ %s" % out["note"])
        if lost and names:
            print("    变差的查询：")
            for i in lost[:6]:
                print("      - %s" % str(names[i])[:70])
    return out


def main() -> int:
    import argparse
    from bili_digest import paths as _p
    _p.enable_utf8_stdout()
    ap = argparse.ArgumentParser(description="查询级兼容性：升级后哪些原本对的变错了")
    ap.add_argument("--demo", action="store_true", help="用内置样例说明「净差为零」的陷阱")
    a = ap.parse_args()
    if a.demo:
        # 净差为 0，但 3 条变好 + 3 条变差
        base = [1.0, 0.5, 0.0, 1.0, 0.0, 0.5, 0.0, 0.0]
        new = [0.0, 0.5, 1.0, 0.0, 0.5, 0.0, 1.0, 0.0]
        names = ["q%d" % i for i in range(len(base))]
        print("  样例：两版平均完全相同")
        compare(base, new, names)
    else:
        print("  用法：在你的实验里 import，或用 --demo 看示例")

if __name__ == "__main__":
    main()
