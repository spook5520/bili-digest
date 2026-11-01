#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
realign —— 把「对不上原文」的引用重新对齐到块里真实存在的片段

为什么只修两类
    实测（5705 条带 quote 的引用，2026-11-01）：
      ok                4811  84.3%
      A quote 写错        80   1.4%   id 对、引文与块重合 >=0.6 —— 能从块里截回真句子
      B id 错、唯一命中    50   0.9%   全库只有一个块与引文高度重合 —— 可以改指过去
      B 多命中           227   4.0%   多个块都像 —— 按铁律跳过，不猜
      C 都对不上         537   9.4%   块里也没有这句话 —— 修不了，只能标

    对不上的总数 894：可修 130（14.5%），不可修 537（60%），其余模糊跳过。
    「两者都错占大头」这个前提成立，所以修复只做那 14.5%，剩下的继续标 ⚠。

三条铁律
    1 只写唯一命中：多块重合就跳过
    2 不碰人写的东西：只改 derived.cites，不碰 annotation 段
    3 可复算：plan() 与 apply() 走同一套判定，同样的库跑出同样的数

修过的一定要看得出来
    修完的引用会带 "realign": "A"|"B" 字段，渲染时标 ↻ —— 
    否则「系统猜的引用」会被读成「原文如此」，那比不修更糟。
"""

import difflib
import json

MIN_OVERLAP = 0.6      # 与块的最小重合度（低于此不算「同一句话」）
MIN_QUOTE = 6


def _overlap(a, b):
    """重合度：最长公共子串 / 引文长度"""
    a = (a or "").strip()
    b = (b or "").strip()
    if not a or not b:
        return 0.0
    m = difflib.SequenceMatcher(None, a, b).find_longest_match(0, len(a), 0, len(b))
    return m.size / max(len(a), 1)


def _slice_from_block(block_text, quote):
    """从块里截一段「真的存在于块中」的引文

    用最长公共子串定位，再按原引文长度向两侧扩，保证返回的串是块的真子串 ——
    只做子串截取、不改一个字，避免「看起来像原文但其实被重写过」。
    """
    t = (block_text or "").strip()
    q = (quote or "").strip()
    if not t or not q:
        return ""
    m = difflib.SequenceMatcher(None, q, t).find_longest_match(0, len(q), 0, len(t))
    if m.size < MIN_QUOTE:
        return ""
    start = max(0, m.b - m.a)
    end = min(len(t), start + len(q))
    out = t[start:end].strip()
    return out if len(out) >= MIN_QUOTE else ""


def _blocks(con, uid):
    return [dict(r) for r in con.execute(
        "SELECT id,kind,offset_sec,text FROM content_block WHERE item_uid=?", (uid,))]


def classify(con) -> dict:
    """逐条引用分级，返回 {counts, items}（只读）"""
    from bili_digest.quality import fix_cites as fc
    counts = {"ok": 0, "A": 0, "B": 0, "B_ambiguous": 0, "C": 0, "no_quote": 0}
    items = []
    rows = con.execute("SELECT rowid AS rid,item_uid,content FROM derived "
                       "WHERE kind IN ('key_points','insights')").fetchall()
    for r in rows:
        try:
            arr = json.loads(r["content"])
        except Exception:
            continue
        bl = _blocks(con, r["item_uid"])
        by_id = {b["id"]: b for b in bl}
        for idx, it in enumerate(arr):
            if not isinstance(it, dict):
                continue
            for j, c in enumerate(it.get("cites") or []):
                q, cid = fc._quote_of(c), fc._id_of(c)
                if not q:
                    counts["no_quote"] += 1
                    continue
                b = by_id.get(cid)
                if b is not None and q in (b["text"] or ""):
                    counts["ok"] += 1
                    continue
                # A：id 对、引文与块高度重合 → 从块里截真句子
                if b is not None and _overlap(q, b["text"]) >= MIN_OVERLAP:
                    fix = _slice_from_block(b["text"], q)
                    if fix:
                        counts["A"] += 1
                        items.append({"rid": r["rid"], "uid": r["item_uid"],
                                      "idx": idx, "j": j, "kind": "A",
                                      "block": b["id"], "old": q, "new": fix})
                        continue
                # B：全库找唯一命中
                hits = []
                for cand in bl:
                    t = cand["text"] or ""
                    if q in t or _overlap(q, t) >= MIN_OVERLAP:
                        hits.append(cand)
                if len(hits) == 1:
                    nb = hits[0]
                    fix = q if q in (nb["text"] or "") else _slice_from_block(nb["text"], q)
                    if fix:
                        counts["B"] += 1
                        items.append({"rid": r["rid"], "uid": r["item_uid"],
                                      "idx": idx, "j": j, "kind": "B",
                                      "block": nb["id"], "old": q, "new": fix})
                        continue
                if len(hits) > 1:
                    counts["B_ambiguous"] += 1
                    continue
                counts["C"] += 1
    return {"counts": counts, "items": items}


def plan(con) -> dict:
    """只读方案：分类 + 可修清单"""
    r = classify(con)
    c = r["counts"]
    bad = c["A"] + c["B"] + c["B_ambiguous"] + c["C"]
    return {"counts": c, "fixable": len(r["items"]), "broken": bad,
            "fixable_share": (len(r["items"]) / bad) if bad else 0.0,
            "items": r["items"]}


def apply(con, dry_run: bool = False) -> dict:
    """把可修的对齐结果写回 derived.cites，并给该 cite 打 realign 标记

    标记字段是修复的唯一凭据：渲染时靠它标 ↻，
    没有它就无法区分「原文如此」与「系统重新对齐过」。
    """
    r = classify(con)
    if dry_run:
        return {"dry_run": True, "fixable": len(r["items"]), "applied": 0,
                "counts": r["counts"]}
    by_rid = {}
    for it in r["items"]:
        by_rid.setdefault(it["rid"], []).append(it)
    applied = 0
    for rid, group in by_rid.items():
        row = con.execute("SELECT content FROM derived WHERE rowid=?", (rid,)).fetchone()
        try:
            arr = json.loads(row[0])
        except Exception:
            continue
        changed = False
        for it in group:
            try:
                c = arr[it["idx"]]["cites"][it["j"]]
            except Exception:
                continue
            if not isinstance(c, dict):
                continue
            c["id"] = it["block"]
            c["quote"] = it["new"]
            c["realign"] = it["kind"]      # A / B —— 渲染时据此标 ↻
            changed = True
            applied += 1
        if changed:
            con.execute("UPDATE derived SET content=? WHERE rowid=?",
                        (json.dumps(arr, ensure_ascii=False), rid))
    con.commit()
    return {"dry_run": False, "fixable": len(r["items"]), "applied": applied,
            "counts": r["counts"]}


def main() -> int:
    import argparse
    from bili_digest import paths as _p
    _p.enable_utf8_stdout()
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB
    ap = argparse.ArgumentParser(description="引用重新对齐（默认只读）")
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    con = connect(a.db)
    con.row_factory = __import__("sqlite3").Row
    if a.apply:
        res = apply(con, dry_run=False)
        print("  已写回 %d 处（可修 %d）" % (res["applied"], res["fixable"]))
    else:
        res = plan(con)
        c = res["counts"]
        print("  ok %d · A %d · B %d · B多命中 %d · C %d · 无引文 %d" % (
            c["ok"], c["A"], c["B"], c["B_ambiguous"], c["C"], c["no_quote"]))
        print("  对不上 %d 处，可修 %d（%.1f%%）" % (
            res["broken"], res["fixable"], 100.0 * res["fixable_share"]))
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
