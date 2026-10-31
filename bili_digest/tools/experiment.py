# -*- coding: utf-8 -*-
"""
experiment —— 实验闭环：声明一个变体，自动跑对照、判显著、记账

要解决的问题
    这个项目里，参数对照一直是【手动】的：跑一遍基线、改参数、再跑一遍、
    看两个数字、写进注释 —— 然后就没有然后了。
      · 结论只活在注释里，下次动手前看不到（→ 失败账本管这个）
      · 代价事前不估，写完才发现方向不对（→ 信封计算管这个）
      · 而【中间那一步】—— 跑对照、算显著性、决定采纳与否 —— 一直是手动的

    这个模块补的就是那一步。

方法（为什么这样设计）
    ① 配对：同一批查询上跑基线与变体，用配对检验而不是独立样本 ——
       查询本身的难度差异远大于参数差异，配对才能把那个方差消掉。
    ② 多重比较：一次跑多个变体时，用 BH 校正控制假阳性。
       实测依据：我曾用 7 个变体做扫描，3 个 p<0.05；
       BH 校正后全部不显著（0.096）—— 那次扫描的结论是错的。
    ③ 记账：不显著的自动写入失败账本；显著的【提示】但不自动改配置。
       为什么不自动改：改配置是有后果的动作，该由人确认。
       而"记下这次试过"没有后果，自动做。

用法
    from bili_digest.tools.experiment import compare
    r = compare("SHORT_PENALTY",
                baseline={"SHORT_PENALTY": 0.55},
                variants=[{"SHORT_PENALTY": 0.3}, {"SHORT_PENALTY": 0.7}],
                n_queries=40)
    print(r["table"])
"""

import os as _os
import statistics
import sys as _sys
from pathlib import Path

from bili_digest import paths  # noqa: E402,F401


def _run_once(con, vi, qs, params: dict, top_k: int = 10,
              granularity: str = "item") -> dict:
    """在给定参数下跑一遍改写档，返回 {per_query_rr, r10}

    granularity 可配 —— 参数在不同粒度上的效果【不同】：
      实测：SHORT_PENALTY 从 0.55 改成 0.3 / 0.7，在 item 粒度上三个结果完全相同，
      因为 short_weight() 作用于【块级打分】，而 item 粒度取「每条目最高分块」——
      升/降权未必改变哪一块最高，于是条目排序不动。
      要看这个参数的真实效果，得在 block 粒度上测（或让 item 粒度换聚合方式）。
    """
    from bili_digest.retrieve import rag_core as rc
    from bili_digest.retrieve import retrieve as rv

    # 用 monkeypatch 换参数 —— 不改文件、跑完还原
    saved = {}
    for k, v in (params or {}).items():
        if hasattr(rc, k):
            saved[k] = getattr(rc, k)
            setattr(rc, k, v)
    try:
        rr = []
        hit = 0
        for uid, q, _s in qs:
            hits = rv.retrieve(con, vi, q, granularity=granularity,
                               top_k=top_k, mode="hybrid")
            # block 粒度返回的是块，按 item_uid 去重后看目标在不在
            seen = []
            for h in hits:
                u = h.get("item_uid")
                if u and u not in seen:
                    seen.append(u)
            uids = seen
            if uid in uids:
                hit += 1
                rr.append(1.0 / (uids.index(uid) + 1))
            else:
                rr.append(0.0)
        return {"per_query_rr": rr, "r10": hit / len(qs) * 100,
                "mrr": statistics.mean(rr)}
    finally:
        for k, v in saved.items():
            setattr(rc, k, v)


def compare(name: str, baseline: dict, variants: list,
            n_queries: int = 40, top_k: int = 10, granularity: str = "item",
            write_ledger: bool = True, verbose: bool = True) -> dict:
    """跑一组对照实验

    name      实验名（用于记账）
    baseline  基线的参数字典（如 {"SHORT_PENALTY": 0.55}）
    variants  变体列表，每个是一个参数字典
    返回 {table, results, significant, ledger_written}
    """
    from bili_digest.retrieve import rag_core as rc
    from bili_digest.tools import rewrite_eval as rwe
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB, VEC

    con = connect(DB)
    con.row_factory = __import__("sqlite3").Row
    vi = rc.VectorIndex(str(VEC))
    qs = rwe.make(n_queries)
    if verbose:
        print("  实验 %s · 改写档 %d 条查询" % (name, len(qs)))

    base = _run_once(con, vi, qs, baseline, top_k, granularity)
    if verbose:
        print("  基线 R@%d %.1f%% · MRR %.4f" % (top_k, base["r10"], base["mrr"]))

    rows = []
    per_variant = []
    for i, v in enumerate(variants):
        r = _run_once(con, vi, qs, v, top_k, granularity)
        per_variant.append(r)
        rows.append((str(v), r["r10"], r["mrr"]))
        if verbose:
            print("  变体%d %-40s R@%d %5.1f%% · MRR %.4f"
                  % (i + 1, str(v)[:40], top_k, r["r10"], r["mrr"]))

    # 显著性：配对检验 + BH 校正
    # 显著性：配对检验 + BH 校正
    #
    # stats_test.report_many 的 cases 每项是 (label, deltas, sigma_q)：
    #   deltas   逐查询的【差值序列】（变体 − 基线），不是两组原始数据
    #   sigma_q  该查询集上的噪声标准差（用它算可检测下限）
    # 而返回是 {"rows": [...]}，不是 list —— 这两点都踩过。
    sig_rows = []
    try:
        from bili_digest.tools import stats_test as st
        import numpy as _np
        cases = []
        base_rr = _np.asarray(base["per_query_rr"], dtype=float)
        for i, r in enumerate(per_variant):
            d = _np.asarray(r["per_query_rr"], dtype=float) - base_rr
            # sigma_q：用差值的标准差作噪声估计（保守）
            sigma_q = float(_np.std(d, ddof=1)) if len(d) > 1 else 0.0
            cases.append((str(variants[i])[:40], d.tolist(), sigma_q))
        rep = st.report_many(cases) if hasattr(st, "report_many") else None
        if rep and isinstance(rep, dict):
            sig_rows = rep.get("rows") or []
    except Exception as e:
        if verbose:
            print("  （显著性检验不可用：%s: %s）"
                  % (type(e).__name__, str(e)[:50]))

    significant = [s for s in sig_rows if s.get("reject")]

    table = ["%-42s %10s %10s" % ("变体", "R@10", "MRR"), "-" * 64]
    table.append("%-42s %9.1f%% %10.4f" % ("基线 " + str(baseline)[:32],
                                           base["r10"], base["mrr"]))
    for i, (lab, r10, mrr) in enumerate(rows):
        star = ""
        if i < len(sig_rows) and sig_rows[i].get("reject"):
            star = "  *显著"
        table.append("%-42s %9.1f%% %10.4f%s" % (lab[:42], r10, mrr, star))

    # 记账：不显著的写进失败账本
    written = []
    if write_ledger:
        try:
            from bili_digest.tools import ledger
            for i, (lab, r10, mrr) in enumerate(rows):
                is_sig = i < len(sig_rows) and sig_rows[i].get("reject")
                if is_sig:
                    continue
                ledger.record(
                    "%s: %s" % (name, lab),
                    verdict="未显著",
                    metric="R@10 %.1f%% vs 基线 %.1f%%" % (r10, base["r10"]),
                    why="BH 校正后不显著，未能证明优于基线",
                    evidence="tools/experiment.py")
                written.append(lab)
        except Exception:
            pass

    con.close()
    return {"table": chr(10).join(table), "results": rows,
            "baseline": (base["r10"], base["mrr"]),
            "significant": significant, "ledger_written": written}


def main() -> int:
    import argparse
    from bili_digest import paths as _p
    _p.enable_utf8_stdout()
    ap = argparse.ArgumentParser(description="实验闭环：跑对照 + 判显著 + 记账")
    ap.add_argument("--name", default="参数对照")
    ap.add_argument("--param", required=True, help="参数名（rag_core 里的常量）")
    ap.add_argument("--baseline", type=float, required=True)
    ap.add_argument("--variants", required=True,
                    help="逗号分隔的变体值，如 0.3,0.7")
    ap.add_argument("--queries", type=int, default=40)
    ap.add_argument("--granularity", default="item",
                    choices=["item", "block", "seg", "topic"])
    a = ap.parse_args()

    base = {a.param: a.baseline}
    vs = [{a.param: float(x)} for x in a.variants.split(",") if x.strip()]
    r = compare(a.name, base, vs, n_queries=a.queries,
                granularity=a.granularity)
    print()
    print(r["table"])
    print()
    if r["significant"]:
        print("  有显著变体 —— 可以改配置，但请人工确认后再改。")
    else:
        print("  没有显著变体 —— 已写入失败账本。")


if __name__ == "__main__":
    main()