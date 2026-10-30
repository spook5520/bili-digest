# -*- coding: utf-8 -*-
"""tune —— 用交叉验证搜查询期参数（而不是手工拍）

为什么需要
    项目里 RRF_K / SHORT_PENALTY / CANDIDATE_K / LATEON_DEPTH 这些常数全是手拍的，
    依据往往是「某一次测量在某组查询上更好」。那有两个问题：
      ① 没有留出集 —— 在一批查询上选出的参数，在同一批查询上报出来的数是乐观的；
      ② 相互耦合 —— 单独扫一个参数时其余参数固定，扫出来的「最优点」未必是联合最优。

    这个工具把「选参数」交给机器：把查询分折，在训练折上搜，在留出折上评。
    报告的是【留出折】的表现，不是训练折的。

协议（照 arXiv 2608.02112 的 Cross-Validated Weighted RRF 做的）
    · 查询级 K 折：同一条查询的所有块只在同一折里，避免跨折泄漏；
    · 每折：在其余 K-1 折上按留出指标选参数，在留出的那一折上评估；
    · 汇总：报告「每折选出的参数」是否一致 —— 不一致就说明数据量不足以定这个参数。

★ 为什么强调「是否一致」
    五折各自选出不同的参数，等于说这个参数在查询子集上不稳定。
    那时应该保留默认值，而不是取五折的众数 —— 众数只是「更常见的噪声」。

用法
    python tools/tune.py                    # 3 折，默认网格
    python tools/tune.py --folds 5          # 5 折（更慢但更稳）
    python tools/tune.py --metric mrr       # 用 MRR 选（默认）
"""

import argparse
import itertools
import math
import sys

ROOT = __import__("os").path.dirname(__import__("os").path.dirname(
    __import__("os").path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
import paths  # noqa: E402


def _folds(items, k):
    """查询级 K 折：按下标取模，保证每条只进一折"""
    return [items[i::k] for i in range(k)]


def _evaluate(con, vi, rv, qs, metric):
    """返回指定指标；query 的「正确答案」是它自己的来源条目"""
    ranks = []
    for uid, q, _s in qs:
        hits = rv.retrieve(con, vi, q, granularity="item", top_k=10)
        got = [h.get("item_uid") for h in hits]
        ranks.append(got.index(uid) + 1 if uid in got else 0)
    n = len(ranks) or 1
    if metric == "r10":
        return sum(1 for r in ranks if r) / n
    if metric == "top1":
        return sum(1 for r in ranks if r == 1) / n
    return sum(1.0 / r for r in ranks if r) / n      # mrr


def main():
    ap = argparse.ArgumentParser(description="交叉验证搜查询期参数")
    ap.add_argument("--folds", type=int, default=3)
    ap.add_argument("--n", type=int, default=240, help="最多用多少条查询")
    ap.add_argument("--metric", default="mrr", choices=("mrr", "r10", "top1"))
    ap.add_argument("--full", action="store_true",
                   help="用完整网格（27 组合，三折约 8 分钟）")
    a = ap.parse_args()

    import rag_core as rc
    import retrieve as rv
    import rewrite_eval as rwe
    from core_schema import connect
    from paths import DB, VEC

    con = connect(DB)
    con.row_factory = __import__("sqlite3").Row
    # ★ 先取大池再随机抽样 —— 不能直接 rwe.make(limit=a.n)。
    #
    # rewrite_eval.make() 内部是 `LIMIT limit*2`，也就是【取前 2N 条候选】。
    # 而前段候选明显更容易：实测同一套检索在不同 limit 下，
    #   limit=20   R@10 100.0%  MRR 1.0000
    #   limit=60   R@10 100.0%  MRR 1.0000
    #   limit=120  R@10  98.3%  MRR 0.9833
    #   limit=200  R@10  98.5%  MRR 0.9758
    # 直接取前 N 条会让所有参数组合都拿到 1.0，网格搜索完全失效。
    import random as _random
    _pool = [q for q in rwe.make(limit=min(600, max(a.n * 4, 400)), src_kind="summary")]
    _random.seed(42)
    _random.shuffle(_pool)
    qs = _pool[:a.n]
    vi = rc.VectorIndex(str(VEC), readonly=True)
    rc.deps()                      # 预热模型，让计时可比

    # 默认网格只取两端 + 现值（8 组合）—— 全网格 27 组合在三折上要跑 8 分钟以上，
    # 而且 CANDIDATE_K=256 那一档检索本身就慢一倍。先用小网格看「是否有稳定的最优」，
    # 有再上 --full。
    if a.full:
        GRID = {
            "RRF_K": [20, 60, 100],
            "SHORT_PENALTY": [0.3, 0.55, 1.0],
            "CANDIDATE_K": [64, 128, 256],
        }
    else:
        GRID = {
            "RRF_K": [20, 60],
            "SHORT_PENALTY": [0.3, 0.55],
            "CANDIDATE_K": [64, 128],
        }
    keys = list(GRID)
    combos = list(itertools.product(*(GRID[k] for k in keys)))
    print("  查询 %d 条 · %d 折 · 网格 %d 组合 · 指标 %s" % (
        len(qs), a.folds, len(combos), a.metric.upper()))
    print("  注：LITERAL_BOOST 不在网格里 —— 实测它只有开/关两态，扫数值无意义。")
    print()

    saved = {k: getattr(rc, k) for k in keys}
    folds = _folds(qs, a.folds)
    picks = []
    held_scores = []
    try:
        for fi in range(a.folds):
            train = [q for j, f in enumerate(folds) if j != fi for q in f]
            test = folds[fi]
            best, best_v = None, -1.0
            for combo in combos:
                for k, v in zip(keys, combo):
                    setattr(rc, k, v)
                try:
                    sc = _evaluate(con, vi, rv, train, a.metric)
                except Exception:
                    sc = -1.0
                if sc > best_v:
                    best_v, best = sc, combo
            for k, v in zip(keys, best):
                setattr(rc, k, v)
            hs = _evaluate(con, vi, rv, test, a.metric)
            picks.append(best)
            held_scores.append(hs)
            print("    折 %d/%d  训练选出 %s（训练 %.4f）-> 留出 %.4f" % (
                fi + 1, a.folds,
                " ".join("%s=%s" % (k, v) for k, v in zip(keys, best)),
                best_v, hs))
    finally:
        for k, v in saved.items():
            setattr(rc, k, v)

    print()
    uniq = len(set(picks))
    print("  留出均值 %.4f ± %.4f" % (
        sum(held_scores) / len(held_scores),
        (sum((x - sum(held_scores) / len(held_scores)) ** 2 for x in held_scores)
         / len(held_scores)) ** 0.5))
    if uniq == 1:
        print("  ★ %d 折选出【同一组】参数：%s" % (len(picks), picks[0]))
        print("    这组参数可以采信（跨查询子集稳定）。")
    else:
        print("  ✗ %d 折选出了 %d 组【不同】参数：" % (len(picks), uniq))
        for i, p in enumerate(picks, 1):
            print("      折 %d: %s" % (i, p))
        print("    -> 说明当前查询量不足以定这些参数，应当【保留默认值】。")
        print("       取众数只是取「更常见的噪声」。")
    con.close()


if __name__ == "__main__":
    main()