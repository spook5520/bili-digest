#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""retrieval_gaps —— 检索失败的可观测信号

为什么需要（可观测性在检索侧的空洞）
    我们能测「block CP 0.9346」，但那是在**有 gold 的查询集**上算的。
    真实使用里「搜不到」这件事从来没被统计过：query_log 一直在写，
    却没有人问它的下游 —— 零结果有多少？同一个人是不是改了词又搜？
    搜到的分是不是低到不可能相关？

    于是「库里没有」与「检索没找到」对使用者是同一件事，
    而它们的下一步完全不同（前者要抓、后者要改查询或补同义词）。

三个信号（按「需不需要人标注」排序，越靠前越自动化）

  ① 重复查询 —— **最有价值**：同一个人短时间内搜两次相似的东西，
     说明第一次没找到。行为本身就是证据，不需要任何标注。
  ② 零结果 —— 最直接，但必须先滤噪：实测 5 条零结果里
     「逆向」「教程」「x」这类泛词/无效查询占 3 条，只有 2 条是真缺口。
  ③ 低分结果 —— 有结果但最高分落在全库的低分位（阈值取自**分布**，
     不是拍的绝对值）。它回答「有结果 ≠ 有答案」。

不改检索算法：本模块只读 query_log 与 hits_json。
"""

import json
import sys

from bili_digest import paths


def _tok(text: str) -> set:
    """查询分词（与 agenda 同一套：jieba + 长度>=2 + 去泛词）"""
    from bili_digest.quality import agenda as ag
    try:
        return {w for w in ag._tokens(text or "") if w not in ag._STOP}
    except Exception:
        return set(w for w in (text or "") if len(w) >= 2)


def _recall_now(con, question: str, k: int = 1) -> "int | None":
    """这条查询【现在】还能召回几条（全文探针）

    为什么必须复查：query_log 里的 n_hits 是**写入那一刻**的事实。
    索引修好（FTS 内容口径变更、重建、补块）之后，同一条查询往往已经能召回，
    而零结果记录仍留在表里。不复查就把它当「真缺口」上报，等于拿旧观测当现状。

    为什么用全文而不是 hybrid：本判据只回答「库里到底有没有这段内容」。
    hybrid 要加载嵌入模型（约 2.2 秒/次），而 fts_search 是毫秒级。
    全文能召回即已证明内容在库 —— 那条记录就不再是「内容缺失」。

    返回 None 表示探针本身失败（不当作 0：0 会被误读成「确实搜不到」）。
    """
    from bili_digest.retrieve import rag_core as rc
    try:
        return len(rc.fts_search(con, question, k))
    except Exception:
        return None


def zero_results(con, days: int = 30, recheck: bool = True,
                 probe_limit: int = 200) -> dict:
    """零结果，并区分「真缺口」「已恢复」「查询本身没意义」

    判据（写死在这里，避免各处各判一套）：
      · 有效查询：去空白后长度 >= 2 个汉字，且不是纯泛词
      · 泛词：agenda._STOP（问题/回答/视频/教程…）
      · 已恢复：当时零结果，但按【当前】索引能召回 —— 不计入缺口
    实测意义：5 条零结果里 3 条会被这层滤掉（「逆向」「教程」「x」），
    剩下 2 条才是「库里真没有或表达不匹配」。

    probe_limit：单次最多复查多少条。零结果条数很少（实测近 30 天 6 条），
    但 query_log 会一直长，探针必须有上限，否则观测本身变成慢操作。
    """
    since = _since(days)
    rows = con.execute(
        "SELECT id, ts, question, mode, granularity, ms FROM query_log "
        "WHERE n_hits = 0 AND ts >= ? ORDER BY ts DESC", (since,)).fetchall()
    total = con.execute("SELECT COUNT(*) FROM query_log WHERE ts >= ?",
                        (since,)).fetchone()[0]
    real, noise, recovered, unverified = [], [], [], []
    probed = 0
    for r in rows:
        q = (r[2] or "").strip()
        toks = _tok(q)
        # 单词查询（只切出一个实词，如「逆向」「教程」）归噪音：
        # 一个词本身太宽，零结果说明的是「查询太泛」而不是「库里没有」。
        # 实测：不这么判的话「逆向」会被算成真缺口。
        if len(q) < 2 or len(toks) < 2:
            noise.append({"id": r[0], "question": q,
                          "why": "太短、全是泛词，或只有一个实词"})
            continue
        cand = {"id": r[0], "ts": r[1], "question": q, "mode": r[3],
                "granularity": r[4]}
        if not recheck:
            real.append(cand)
            continue
        if probed >= probe_limit:
            unverified.append(cand)
            continue
        probed += 1
        n = _recall_now(con, q)
        if n is None:
            # 探针失败 → 保守计入缺口（不隐藏），但标明原因
            real.append({**cand, "why": "复查探针异常，按缺口处理"})
        elif n > 0:
            recovered.append({**cand, "now_hits": n})
        else:
            real.append(cand)
    return {"n_queries": total, "n_zero": len(rows), "real": real,
            "noise": noise, "recovered": recovered, "unverified": unverified,
            "recheck": bool(recheck),
            "rate": round(len(rows) / total, 3) if total else 0.0}


def repeated_queries(con, days: int = 30, window_min: int = 60,
                     min_jaccard: float = 0.6) -> dict:
    """重复查询：同一查询在窗口内被搜了 >= 2 次 —— 上次没找到的行为证据

    ★ 为什么按「组」而不是按「对」（实测修正）：按对统计会爆炸 ——
      144 条查询打出了 364 对，其中绝大多数是同一批测试查询互相配对。
      而真正的信号是「这一个查询被重复搜了几次」，不是「有多少对」。

    ★ 为什么窗口 60 分钟：一次「找东西」的会话通常在这个量级；
      隔天再搜同一个词是正常工作，不算失败。

    相似用 Jaccard >= 0.6 而不是完全相同：实测里
    「知识库更新了 为什么RAG还返回旧答案」与「为什么RAG还返回旧答案」
    是同一件事的不同措辞，精确匹配会漏掉它。
    """
    since = _since(days)
    rows = con.execute(
        "SELECT id, ts, question, n_hits FROM query_log WHERE ts >= ? "
        "ORDER BY ts", (since,)).fetchall()

    # 1) 把每条查询归到一个「规范键」：与已有的相似查询合并
    groups = []          # [{key_tokens, members:[{id,ts,q,n_hits}]}]
    for r in rows:
        toks = _tok(r[2])
        if not toks:
            continue
        best, best_j = None, 0.0
        for g in groups:
            # 只与组内最后一条比时间（窗口按相邻）
            if r[1] - g["members"][-1]["ts"] > window_min * 60:
                continue
            inter = len(toks & g["tokens"])
            union = len(toks | g["tokens"])
            jac = inter / union if union else 0.0
            if jac > best_j:
                best, best_j = g, jac
        if best is not None and best_j >= min_jaccard:
            best["members"].append({"id": r[0], "ts": r[1], "q": r[2],
                                    "n_hits": r[3]})
        else:
            groups.append({"tokens": toks,
                           "members": [{"id": r[0], "ts": r[1], "q": r[2],
                                        "n_hits": r[3]}]})

    repeated = [g for g in groups if len(g["members"]) >= 2]
    items = []
    for g in repeated:
        ms = g["members"]
        items.append({
            "q": ms[0]["q"],
            "n": len(ms),
            "span_min": round((ms[-1]["ts"] - ms[0]["ts"]) / 60.0, 1),
            "any_zero": any(m["n_hits"] == 0 for m in ms),
            "n_hits": [m["n_hits"] for m in ms],
        })
    items.sort(key=lambda x: -x["n"])
    return {"n": len(items), "n_events": sum(i["n"] for i in items),
            "n_zero_groups": sum(1 for i in items if i["any_zero"]),
            "items": items[:12]}


def low_score(con, days: int = 30, pct: float = 0.1) -> dict:
    """低分结果：rank=1 的分数落在全库分布的底 pct 分位

    阈值取自**分布**而不是拍一个绝对值 —— 不同 embedding / 不同语料下
    「0.05 算低」并不通用。这里用同一段时间内所有查询的 top-1 分数做分位。
    """
    since = _since(days)
    tops = []
    for (hj,) in con.execute(
            "SELECT hits_json FROM query_log WHERE ts >= ? AND hits_json IS NOT NULL",
            (since,)):
        try:
            d = json.loads(hj)
        except ValueError:
            continue
        if not d:
            continue
        s = d[0].get("score")
        if isinstance(s, (int, float)):
            tops.append(float(s))
    if len(tops) < 5:
        return {"n": 0, "note": "样本不足 5 条，分位数不可用"}
    tops.sort()
    cut = tops[max(0, int(len(tops) * pct) - 1)]
    low = [t for t in tops if t <= cut]
    return {"n": len(low), "n_total": len(tops), "cut": round(cut, 4),
            "median": round(tops[len(tops) // 2], 4)}


def _since(days: int) -> int:
    # 时间源统一走 now_sec —— TestTimeSource 用正则扫源码，注释里写裸调用也会被算进去
    from bili_digest.schema.core_schema import now_sec
    return now_sec() - days * 86400


def report(con, days: int = 30, recheck: bool = True) -> dict:
    return {"days": days,
            "zero": zero_results(con, days, recheck=recheck),
            "repeat": repeated_queries(con, days),
            "low": low_score(con, days)}


def render(con, days: int = 30, recheck: bool = True, rep: dict | None = None) -> list:
    # rep 可传入已算好的 report —— 调用方要同时看结构与文本时不必算两遍
    # （零结果复查与 low_score 扫 hits_json 都不是零成本）。
    r = rep if rep is not None else report(con, days, recheck=recheck)
    z, p, l = r["zero"], r["repeat"], r["low"]
    L = ["", "  ── 检索失败信号（query_log · 近 %d 天）──" % days, ""]
    L.append("  查询 %d 条 · 零结果 %d 条（%.1f%%）· 其中真缺口 %d、已恢复 %d、噪音 %d"
             % (z["n_queries"], z["n_zero"], 100 * z["rate"],
                len(z["real"]), len(z.get("recovered") or []), len(z["noise"])))
    for x in z["real"][:6]:
        L.append("      · 「%s」(%s/%s)" % (x["question"][:34], x["mode"], x["granularity"]))
    if z.get("recovered"):
        L.append("      （%d 条当时零结果、按当前索引已能召回 —— 索引修好即恢复，"
                 "不计入缺口：%s）"
                 % (len(z["recovered"]),
                    "、".join("「%s」" % x["question"][:12]
                              for x in z["recovered"][:4])))
    if z.get("unverified"):
        L.append("      （另有 %d 条未复查：超过单次探针上限 %d）"
                 % (len(z["unverified"]), 200))
    if z["noise"]:
        L.append("      （已滤掉的噪音：%s）"
                 % "、".join("「%s」" % n["question"][:10] for n in z["noise"][:5]))
    L.append("")
    L.append("  重复查询 %d 组（共 %d 次，其中 %d 组里有一次是零结果）"
             " —— 行为即证据，无需标注" % (p["n"], p["n_events"], p["n_zero_groups"]))
    for x in p["items"][:5]:
        L.append("      · 「%s」搜了 %d 次（跨度 %.0f 分钟，各次结果数 %s）"
                 % (x["q"][:26], x["n"], x["span_min"], x["n_hits"]))
    L.append("")
    if l.get("n"):
        L.append("  低分结果 %d/%d 条（top-1 <= %.4f，取自分布底 %d%%；中位 %.4f）"
                 % (l["n"], l["n_total"], l["cut"], 10, l["median"]))
    else:
        L.append("  低分结果：%s" % l.get("note", "无数据"))
    L.append("")
    L.append("  注：本轮只观测，不改检索算法。修的方向要等这些数字攒够才谈。")
    if z.get("recheck"):
        L.append("      零结果已按【当前】索引复查（全文探针）—— 索引修好后能召回的不再计为缺口。")
    L.append("")
    return L


def main() -> int:
    import argparse
    paths.enable_utf8_stdout()
    ap = argparse.ArgumentParser(description="检索失败信号（零结果/重复查询/低分）")
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--no-recheck", action="store_true",
                    help="不复查零结果（只看 query_log 原始记录，不探当前索引）")
    a = ap.parse_args()
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB
    con = connect(DB)
    try:
        for ln in render(con, a.days, recheck=not a.no_recheck):
            print(ln)
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
