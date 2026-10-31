# -*- coding: utf-8 -*-
"""
bor —— Bits-over-Random：给 R@k 做机会校正

依据 arXiv 2605.24660《How Many Tools Should an LLM Agent See?》
    "no standard metric exists to evaluate whether that size was appropriate."
    "Bits-over-Random (BoR), a chance-corrected metric that asks whether success
     at a given depth is better than what random selection would achieve at that
     same depth."

为什么要它
    R@k 会随候选池变小而虚高：如果候选池只有 10 条、k=10，随机也能全中，
    此时 R@10 = 100% 说明不了任何事。本项目踩过同型的坑 ——
    11.5 的换模型实验把候选池限定在 230 块，那个 62.5% 与「全库 70.0%」
    不是一回事，当时没有指标能表达这个差别。

公式
    rand  = min(k / N, 1)          随机在 top-k 里命中目标的概率
    BoR   = (hit - rand) / (1-rand) 归一化到「相对完美」的比例

    取值含义：
      0     = 与随机等价（这个 k 下什么都没证明）
      1     = 完美（每次都中）
      负值  = 比随机还差（检索把人往错的方向带，是有意义的信号）

边界
    · N 必须是【该次检索真实的候选池大小】，不是「库里条目总数」。
      item 粒度的 N = 有内容的条目数；block 粒度的 N = 块数。
      用错 N 会让校正失真（用大了 → rand 偏小 → BoR 偏乐观）。
    · 这是「相对随机」的校正，不解决「样本量小、置信区间宽」的问题。
      后者看 stats_test 的可检测下限。
"""

import os as _os
import sys as _sys

ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
from bili_digest import paths  # noqa: E402,F401


def bits_over_random(hit_rate: float, k: int, n_candidates: int) -> float:
    """hit_rate 用 0~1；返回 BoR（0=与随机等价，1=完美）"""
    if n_candidates <= 0:
        return float("nan")
    rand = min(float(k) / float(n_candidates), 1.0)
    if rand >= 1.0:
        return 0.0
    return (hit_rate - rand) / (1.0 - rand)


def candidates_of(con, granularity: str = "item") -> int:
    """该粒度下真实的候选池大小"""
    if granularity == "item":
        return con.execute(
            "SELECT COUNT(*) FROM item WHERE uid IN "
            "(SELECT DISTINCT item_uid FROM content_block)").fetchone()[0]
    if granularity == "block":
        return con.execute("SELECT COUNT(*) FROM content_block").fetchone()[0]
    if granularity == "topic":
        return con.execute("SELECT COUNT(*) FROM derived WHERE kind = 'topics'").fetchone()[0]
    raise ValueError("未知粒度: %r" % granularity)


def report(hit_rate: float, k: int, n: int, label: str = "") -> dict:
    bor = bits_over_random(hit_rate, k, n)
    rand = min(float(k) / max(n, 1), 1.0)
    out = {
        "hit_rate": round(hit_rate, 4),
        "k": k,
        "n_candidates": n,
        "random_rate": round(rand, 6),
        "bor": round(bor, 4),
        "label": label,
    }
    print("  %-22s R@%d %.1f%%  随机 %.3f%%  BoR %.3f  (N=%d)" % (
        label, k, hit_rate * 100, rand * 100, bor, n))
    return out


def main() -> int:
    import argparse
    from bili_digest import paths as _p
    _p.enable_utf8_stdout()
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB
    ap = argparse.ArgumentParser(
        description="BoR：给 R@k 做机会校正（候选池越小，R@k 越虚高）")
    ap.add_argument("--hit", type=float, required=True, help="命中率，0~1 或 0~100")
    ap.add_argument("--k", type=int, default=10)
    ap.add_argument("--n", type=int, default=None, help="候选池大小（默认按 item 粒度查库）")
    ap.add_argument("--granularity", default="item", choices=["item", "block", "topic"])
    a = ap.parse_args()
    con = connect(DB)
    try:
        n = a.n if a.n else candidates_of(con, a.granularity)
        hit = a.hit / 100.0 if a.hit > 1 else a.hit
        report(hit, a.k, n, "输入")
        print()
        print("  注：N 必须与「那次实验的真实候选池」一致。用大了会让 BoR 偏乐观。")
    finally:
        con.close()


if __name__ == "__main__":
    main()
