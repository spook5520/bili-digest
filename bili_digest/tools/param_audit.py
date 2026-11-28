# -*- coding: utf-8 -*-
"""常数审计：把写死在检索里的四个数放到块级判据下量一遍

为什么要有这个工具
    KIND_WEIGHT / LITERAL_BOOST / SHORT_PENALTY / auto_top_k 都是写死的，
    而它们的依据要么是推导（LITERAL_BOOST），要么是「保留现状，未证实」
    （KIND_WEIGHT / SHORT_PENALTY）。块级判据（context precision + evidence）
    出现之后，第一次可以在【块】这一层回答「该留、该调、还是该删」。

    ★ 判定缓存必须复用：重建判定会让同一系统的 CP 自己漂 0.058~0.194
      （见 block_criterion）。本工具的每个比较都用同一份 judge_cache，
      所以 A/B 差值是逐查询固定判定下的差，可复现。

审计结论（2026-11-01 · fragment 档 238 条查询 · CP@10 rel>=2 · 基线 0.9104）
    comment = 0.85    单峰曲线，峰在 0.85：
                      0.50 -3.04pt · 0.60 -2.79pt · 0.70 -1.28pt · 0.80 -0.26pt
                      0.90 -0.25pt · 0.95 -0.65pt · 1.00 -3.70pt
                      0.50/0.60/1.00 经 BH 后显著；0.80/0.90 在噪声内。
                      → 留。可接受区间 [0.80, 0.90]，峰值就在现值上。
    danmaku = 0.45    平坦曲线：0.20~0.55 与现值【逐查询零差】，0.65 +0.01pt，
                      0.75 -0.12pt，0.85 -0.10pt，1.00 -1.05pt（幅度<下限 1.38）。
                      即 [0.20, 0.65] 内取任何值，块级结果完全相同。
                      但短查询档 top-1 弹幕率：0.45 → 0%，0.70 → 3%，1.00 → 48%。
                      → 留，但【这个数值不可辩】：可辩的是「显著低于 comment」，
                        不是 0.45 本身。
    合并 comment=danmaku=v（按「少一个概念」的提案实测）：
                      v=0.45 -2.92pt · v=0.55 -2.92pt（均超下限）· v=0.65 -1.98pt
                      v=0.75 -0.47pt · v=0.85 -0.10pt（在噪声内）
                      但 top-1 弹幕率一律升到 15%~21%（现值 0%）。
                      → 不可合并：低值赔 CP，高值赔首屏。两个需求要的区间不相交
                        （comment 需 >=0.80，danmaku 需 <=0.65）。
    SHORT_PENALTY=.55 CP 上惰性：0.30 与 0.55 逐查询零差，关掉仅 +0.18pt（测不动）。
                      但 top-1 短块率：0.55 → 1%，0.60 → 3%，0.80 → 33%，关掉 → 72%。
                      → 留。可接受区间 <=0.60；0.55 与 0.30 完全等价。
    LITERAL_BOOST=2.0 不是调参结果，是 RRF 支配阈值的解析值（双路 rank1 / 单路 rank1
                      = 0.03279/0.01639 = 2.0）。实测 2.0 与 3.0 逐查询零差，
                      1.5 只差 1/237 条 → 数值本身没有信息量，只有开/关。
                      关掉 +1.28pt（σ 0.092，下限 1.68，测不动）。
                      → 留原值（它是饱和点），但别把它当超参数调。
    auto_top_k         它不改排序，只改返回条数，所以 CP@k 不可跨 k 比。
                      能测的是边际：第 1~4 位强相关 42.2%，9~24 位 5.5~9.1%；
                      弱相关在第 5 位之后稳定在 33~39%；每加一个槽位约 +0.56 个新条目。
                      → 不可证伪也不可证有益；它服务浏览，不服务证据。

方法上的三条口径
    ① 作用面决定 n：局部过滤类改动 σ(D) 小（本档 0.005~0.03），全局重排类大
       （0.09~0.15）。表里逐项报 σ(D) 与下限，超过下限才算有方向。
    ② Wilcoxon p 与可检测下限可以打架：0.95 与 1.00 两档都是 p 显著但 |Δ| 小于下限
       （0.65pt vs 1.83pt；1.05pt vs 1.38pt）—— 非线性尺度上「方向一致但幅度低于
       分辨率」，按项目口径记「测不动」。
    ③ BH 校正在此是必需的：25 个配置同批比较，未校正的 p<0.05 有一批，
       校正后仍显著的集中在 comment 的两端与 danmaku 平权。

用法
    python -m bili_digest.tools.param_audit            # 全部三节
    python -m bili_digest.tools.param_audit --marginal # 只看边际曲线
"""
import argparse
import statistics

from bili_digest import paths  # noqa: E402,F401

# (标签, hybrid 关键字参数, 模块常量 patch)
CFGS = (
    [("comment=%.2f" % v, {}, {"kind": ("comment", v)})
     for v in (0.50, 0.60, 0.70, 0.80, 0.90, 0.95, 1.00)]
    + [("danmaku=%.2f" % v, {}, {"kind": ("danmaku", v)})
       for v in (0.20, 0.30, 0.55, 0.65, 0.75, 0.85, 1.00)]
    + [("合并=%.2f" % v, {}, {"merged": v}) for v in (0.45, 0.55, 0.65, 0.75, 0.85)]
    + [("short=%.2f" % v, {}, {"penalty": v}) for v in (0.30, 0.80, 1.00)]
    + [("literal=%.1f" % v, {}, {"literal": v}) for v in (1.0, 1.5, 3.0)]
)

TOP1_CFGS = [
    ("default 0.85/0.45", None, None),
    ("short=1.00 关掉", None, {"penalty": 1.00}),
    ("short=0.60", None, {"penalty": 0.60}),
    ("short=0.30 加强", None, {"penalty": 0.30}),
    ("danmaku=1.00 平权", None, {"kind": ("danmaku", 1.00)}),
    ("danmaku=0.70", None, {"kind": ("danmaku", 0.70)}),
    ("合并=0.45", None, {"merged": 0.45}),
    ("合并=0.65", None, {"merged": 0.65}),
    ("合并=0.85", None, {"merged": 0.85}),
]


def _apply(patch):
    """把 patch 落到 rag_core 的模块常量上；返回还原函数"""
    from bili_digest.retrieve import rag_core as rc
    saved = {}
    if patch:
        if "kind" in patch:
            field, val = patch["kind"]
            saved["KIND_WEIGHT"] = dict(rc.KIND_WEIGHT)
            kw = dict(rc.KIND_WEIGHT)
            kw[field] = val
            rc.KIND_WEIGHT = kw
        if "penalty" in patch:
            saved["SHORT_PENALTY"] = rc.SHORT_PENALTY
            rc.SHORT_PENALTY = patch["penalty"]
        if "literal" in patch:
            saved["LITERAL_BOOST"] = rc.LITERAL_BOOST
            rc.LITERAL_BOOST = patch["literal"]
        if "merged" in patch:
            saved["KIND_WEIGHT"] = dict(rc.KIND_WEIGHT)
            kw = dict(rc.KIND_WEIGHT)
            kw["comment"] = kw["danmaku"] = patch["merged"]
            rc.KIND_WEIGHT = kw

    def restore():
        for k, v in saved.items():
            setattr(rc, k, v)
    return restore


def hits_of(con, vindex, query, kw=None, patch=None, top_k=10):
    """跑一次检索（带常量 patch），返回 hits；用完立刻还原"""
    from bili_digest.retrieve import rag_core as rc
    restore = _apply(patch)
    try:
        return rc.hybrid(con, vindex, query, top_k=top_k, **(kw or {}))
    finally:
        restore()


def labeled_hits(con, vindex, queries, kw=None, patch=None, top_k=10, cache=None):
    """取命中 + 判定；判定缺失的查询整条丢弃（保守口径，不补判定）"""
    from bili_digest.tools import eval_retrieval as ev
    cache = ev._cache_load() if cache is None else cache
    out = []
    for q in queries:
        hits = hits_of(con, vindex, q, kw, patch, top_k)
        gains = [cache.get(ev._ckey(q, h.get("text") or "")) for h in hits]
        if hits and all(g is not None for g in gains):
            out.append((hits, gains))
    return out


def verdict_of(delta, floor, reject):
    """判定口径：**先看可检测下限，再看 p**

    为什么这个顺序不能反：0.95 与 danmaku=1.00 两档都是 p 显著、但幅度低于下限。
    p 值回答「方向是否一致」，下限回答「这套评估集能不能分辨这么大的差」。
    项目口径取后者 —— 小于下限一律记「测不动」，哪怕 p=0.0008。
    """
    if abs(delta) <= floor:
        return "测不动"
    return "显著" if reject else "超下限未校正"


def sweep(con, vindex, queries, cfgs=None, top_k=10, rel=2):
    """逐配置算 CP@10，配对差值 + BH 校正"""
    from bili_digest.tools import block_criterion as bc
    from bili_digest.tools import stats_test as st

    base = [bc.context_precision(g, top_k, rel)
            for _h, g in labeled_hits(con, vindex, queries, top_k=top_k)]
    rows = []
    for label, kw, patch in (cfgs or CFGS):
        cps = [bc.context_precision(g, top_k, rel)
               for _h, g in labeled_hits(con, vindex, queries, kw, patch, top_k)]
        n = min(len(cps), len(base))
        d = [cps[i] - base[i] for i in range(n)]
        rows.append({"label": label, "n": n, "cp": statistics.mean(cps),
                     "delta": statistics.mean(d), "sigma": statistics.pstdev(d),
                     # 显式传线性功效系数：bc 的默认值 2.8 与 st 的 8.0
                     # 是同一常数（2.8016 / 7.8489）的两种取整，差 1.0%。
                     "floor": bc.detectable_delta(n, statistics.pstdev(d),
                                                  power_factor=st.POWER_COEF),
                     "p": st.wilcoxon_signed_rank(d)["p"]})
    bh = st.benjamini_hochberg([r["p"] for r in rows])
    for r, pa, rej in zip(rows, bh["p_adj"], bh["reject"]):
        r["p_adj"] = pa
        r["reject"] = rej
        r["verdict"] = verdict_of(r["delta"], r["floor"], rej)
    return {"base": statistics.mean(base), "n_base": len(base), "rows": rows,
            "sig_raw": sum(1 for r in rows if r["p"] <= 0.05),
            "sig_adj": sum(1 for r in rows if r["reject"])}


def marginal(con, vindex, queries, k=24, band=4, rel=2):
    """位置带的相关率：回答「多返回的结果值不值」"""
    from bili_digest.tools import eval_retrieval as ev
    jc = ev._cache_load()
    rows = []
    for q in queries:
        hits = hits_of(con, vindex, q, top_k=k)
        gains = [jc.get(ev._ckey(q, h.get("text") or "")) for h in hits]
        if hits and all(g is not None for g in gains):
            rows.append((hits, gains))
    out = []
    for lo in range(0, k, band):
        win = [(h, g) for hits, gs in rows
               for h, g in list(zip(hits, gs))[lo:lo + band]]
        if not win:
            continue
        n = len(win)
        out.append({
            "band": (lo + 1, lo + band),
            "strong": sum(1 for _h, g in win if g >= 2) / n,
            "weak": sum(1 for _h, g in win if g >= 1) / n,
            "zero": sum(1 for _h, g in win if g == 0) / n,
            "n": n,
        })
    return out


def top1_quality(con, vindex, queries, cfgs=None):
    """top-1 的构成：短块率 / 弹幕率 / 0 分率

    为什么需要它：短惩罚与弹幕权重保护的是「首屏第一条别是无信息块」，
    而这类块在 CP 的判定里是 1 分（相关但不作答），CP 完全看不见。
    """
    from bili_digest.tools import eval_retrieval as ev
    jc = ev._cache_load()
    out = []
    for label, kw, patch in (cfgs or TOP1_CFGS):
        n = short = dan = zero = 0
        for q in queries:
            hits = hits_of(con, vindex, q, kw, patch, 10)
            if not hits:
                continue
            n += 1
            h0 = hits[0]
            if len((h0.get("text") or "").strip()) < 12:
                short += 1
            if h0["kind"] == "danmaku":
                dan += 1
            if jc.get(ev._ckey(q, h0.get("text") or "")) == 0:
                zero += 1
        out.append({"label": label, "n": n, "short": short / max(n, 1),
                    "danmaku": dan / max(n, 1), "zero": zero / max(n, 1)})
    return out


def main():
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB, VEC
    from bili_digest.retrieve import rag_core as rc
    from bili_digest.tools import eval_retrieval as ev

    ap = argparse.ArgumentParser()
    ap.add_argument("--marginal", action="store_true", help="只看边际曲线")
    a = ap.parse_args()

    con = connect(DB)
    con.row_factory = __import__("sqlite3").Row
    vi = rc.VectorIndex(str(VEC))
    frag = [q for _u, q in ev.build_queries(con, "fragment", 100000)]
    short = [r[0] for r in con.execute(
        "SELECT term FROM keyword WHERE length(term) BETWEEN 2 AND 5 "
        "AND n_blocks BETWEEN 8 AND 400 ORDER BY n_blocks DESC LIMIT 100")]

    if not a.marginal:
        print("═══ ① 块级扫描（fragment 档 %d 条）═══" % len(frag))
        r = sweep(con, vi, frag)
        print("  基线 CP@10 %.4f · n=%d · 未校正 p<0.05 %d 个 · BH 后仍显著 %d 个"
              % (r["base"], r["n_base"], r["sig_raw"], r["sig_adj"]))
        print("  %-13s %8s %8s %8s %8s %7s %7s" %
              ("配置", "ΔCP", "σ(D)", "下限", "p", "BH后", "判定"))
        for x in r["rows"]:
            print("  %-13s %+8.4f %8.4f %8.4f %8.4f %7.4f   %s"
                  % (x["label"], x["delta"], x["sigma"], x["floor"],
                     x["p"], x["p_adj"], x["verdict"]))

        print("\n═══ ② 短查询档的 top-1 质量（n=%d）═══" % len(short))
        for x in top1_quality(con, vi, short):
            print("  %-18s n=%d  top1 短块 %.3f · top1 弹幕 %.3f · top1 无关 %.3f"
                  % (x["label"], x["n"], x["short"], x["danmaku"], x["zero"]))

    print("\n═══ ③ 多返回一条值不值（fragment 档，top-24）═══")
    for b in marginal(con, vi, frag):
        lo, hi = b["band"]
        print("  第 %2d~%2d 位  强相关 %.3f  弱相关 %.3f  无关 %.3f  n=%d"
              % (lo, hi, b["strong"], b["weak"], b["zero"], b["n"]))
    con.close()


if __name__ == "__main__":
    main()
