# -*- coding: utf-8 -*-
"""
envelope —— 信封背面计算：不用建出来，就估出各设计方案的代价

方法出处
    Jeff Dean 的主张（Stanford EE380 演讲，2010-11-10）：
      "Back-of-the-envelope calculations are estimates you create using a
       combination of thought experiments and common performance numbers
       to get a feel for which designs will meet your requirements."
      "an important skill ... is the ability to estimate the performance of
       alternative systems, using back-of-the-envelope calculations,
       without having to build them."

    他还给了「每个程序员该知道的数字」（L1 0.5ns · 内存 100ns · 磁盘寻道 10ms）。
    以及方法补充：
      "If there is an unknown variable then perhaps you could rapidly
       prototype just that part to settle the question."
      —— 已知的用表估，未知的那一处快速原型测出来，而不是整个建出来。

为什么这个模块存在
    项目里有很多「要不要做 X」的悬案（白化、多路召回、社区检索…），
    此前的做法是「先写出来再看」—— 成本高，且容易写完才发现方向不对。
    本模块是【动笔之前】的那一步：把方案拆成基本操作，用已知数字估总代价。

与 quality/latency.py 的分工
    latency.py    记录【已实现操作】的实测耗时（事后记账，用于发现量级异常）
    envelope.py   估算【未实现方案】的代价（事前决策，用于筛选设计）
    两者合起来才是完整的方法 —— 只看前者就只是记账。
"""

import os as _os
import sys as _sys

_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)
import paths  # noqa: E402,F401


# ── 本项目的操作常数（单位：纳秒）──
#
# Jeff Dean 那套是硬件常数；这里换成【本项目的操作常数】——
# 它们才是做本项目设计决策时真正会被用到的量。括号内是来源。
NS = {
    "一次向量点积(512维)": 200,
    "一次余弦排序(1万候选)": 2000000,
    # ★ 两者要分开 —— 量级差 512 倍，混用会得出错误结论。
    # 实测踩到：查询侧的「向量×矩阵」被我用「矩阵×矩阵」的数字估，
    # 得到 60ms（实际 0.1ms），于是结论与逐行明细自相矛盾。
    "矩阵乘矩阵(512x512)x(512x512)": 60000000,   # 512^3 次浮点，约 2 GFLOP/s
    "向量乘矩阵(1x512)x(512x512)": 120000,       # 512^2 次，约 0.12ms
    "SQLite 单行查询": 10000,
    "SQLite 全表扫描(13万行)": 3600000,
    "读一个 512 维向量": 300,
    # ★ 索引写回 —— 这条曾被我漏掉。
    # 白化不只「变换向量」，还要把变换后的向量【写回 usearch】重建索引；
    # 只估变换那一步会得出 154ms，而真实代价是 37 秒（实测 3641 条/秒）。
    # 依据：估算一个方案时，要把「数据从哪来、到哪里去」整条链都算上，
    #       而不是只算中间那步计算。
    "写回索引一条": 274000,            # 实测 add_many 3641 条/秒
    "一次嵌入编码": 5000000,
    "一次 B站 API": 200000000,
    "一次 LLM 调用": 20000000000,
}


def estimate(plan):
    """估算一个方案的总代价

    plan: [(操作名, 次数), ...]  名称须在 NS 里；
          或 (名称, 单次ns, 次数) 三段式（用于表里没有的量）。
    返回 {total_ms, breakdown}
    """
    total = 0.0
    rows = []
    for item in plan:
        if len(item) == 2:
            name, count = item
            unit = NS.get(name)
            if unit is None:
                rows.append((name, count, None, None))
                continue
        else:
            name, unit, count = item
        ms = unit * count / 1e6
        total += ms
        rows.append((name, count, unit, ms))
    return {"total_ms": round(total, 1), "breakdown": rows}


def render(r):
    out = ["%-28s %12s %14s %12s" % ("操作", "次数", "单次(ns)", "小计(ms)")]
    out.append("-" * 70)
    for name, count, unit, ms in r["breakdown"]:
        if unit is None:
            out.append("%-28s %12s %14s %12s" % (name, count, "(未知)", "-"))
        else:
            out.append("%-28s %12d %14d %12.1f" % (name, count, unit, ms))
    out.append("-" * 70)
    out.append("%-28s %12s %14s %12.1f" % ("合计", "", "", r["total_ms"]))
    return chr(10).join(out)


def main():
    import argparse
    import paths as _p
    _p.enable_utf8_stdout()
    ap = argparse.ArgumentParser(description="信封背面计算")
    ap.add_argument("--numbers", action="store_true", help="列出操作常数")
    ap.add_argument("--whitening", action="store_true", help="估算白化方案")
    ap.add_argument("--multirecall", action="store_true", help="估算多路召回方案")
    a = ap.parse_args()

    if not (a.whitening or a.multirecall):
        print("  本项目的操作常数（单位纳秒）")
        print("  " + "-" * 58)
        for k, v in NS.items():
            print("  %-30s %14d  ns  (~%.1f ms)" % (k, v, v / 1e6))
        print()
        print("  用法：--whitening / --multirecall 看具体方案的估算")
        return

    if a.whitening:
        N = 134476
        print("  方案：全部向量做白化（x 减均值后乘 Σ^(-1/2)），查询时同变换")
        print()
        print("  【离线：算白化矩阵 + 变换全部向量 + 写回索引】")
        print(render(estimate([
            ("矩阵乘矩阵(512x512)x(512x512)", 1),   # 特征分解，量级同一次大矩阵乘
            ("读一个 512 维向量", N),
            ("一次向量点积(512维)", N * 2),          # 每个向量过一遍白化矩阵
            ("写回索引一条", N),                     # ★ 这一步漏掉的话会少算两个数量级
        ])))
        print()
        print("  【在线：每次查询】")
        print(render(estimate([("向量乘矩阵(1x512)x(512x512)", 1)])))
        print()
        print("  判断：离线一次性约 37 秒（写回索引是大头）· 在线 0.1ms。")
        print("        → 代价上完全可做。剩下的是【有没有用】，那只能实测。")

    if a.multirecall:
        print("  方案：低命中时多路召回（换参数再取一次，求并集）")
        print()
        print(render(estimate([
            ("一次向量点积(512维)", 3 * 128),
            ("SQLite 单行查询", 3 * 128),
        ])))
        print()
        print("  判断：时间代价毫秒级，但【实测 R@10 提升为 0】——")
        print("        并集扩的是候选池不是排序，新结果进不了 top-10。")
        print("        → 代价不是问题，是【方法本身不对】。")


if __name__ == "__main__":
    main()