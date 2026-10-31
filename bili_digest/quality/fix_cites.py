#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fix_cites —— 把 derived.cites 里的块指针修回正确的块

根因（不是「悬空」，是「错指」）
    content_block.id 是 INTEGER PRIMARY KEY，没有 AUTOINCREMENT。SQLite 分配
    rowid 时会复用被释放的号：seg_boundary 重建段落块是 DELETE + 重插
    （seg_boundary.py:_delete_blocks），删掉的 id 立刻被新块占用。于是
    derived.cites 里存的旧 block_id 往往【指向另一个块】—— 悬空只是其中
    id 恰好没被复用的那部分。指针指错比指空更危险：回查会拿到一段无关原文，
    而且看起来「查得到」。

判定（每条 cite 一个结论）
    ok         id 存在，且引文就在该块文本里
    wrong      id 存在，但引文不在该块里 —— id 被复用，错指
    dangling   id 已不存在
    unverified 旧格式（只有 id，没有 quote），无从验证也无从修复

修复
    只有【引文能唯一命中某块】时才回写。多命中一律不写：宁可留一条可疑指针，
    也不写一条可能错的 —— 错指已经让「可回查原文」这个承诺打过一次折。

不做什么
    · 不重提炼、不调 LLM
    · 不动旧格式（没有引文就没有回查依据，见文末的代价估算）
    · 不改 content_block 结构（那是 seg_boundary 的事）
"""

import json

# 允许被引用的块类型：派生物块（summary / key_points / insights …）不该进 cites
SRC_KINDS = ("subtitle", "subtitle_seg", "danmaku", "comment", "meta")
MIN_QUOTE = 6


def _blocks(con, uid: str) -> list:
    return [dict(r) for r in con.execute(
        "SELECT id,kind,offset_sec,text FROM content_block WHERE item_uid=?", (uid,))]


def _match(blocks: list, quote: str):
    """按引文文本回查块 → (块, 命中数)

    先试「块文本包含引文」（引文是原文片段，正常情况），再试反方向
    （块比引文短，说明引文跨块拼接过）。取重合最长的那个作为首选，
    命中数用于决定能不能安全回写。
    """
    q = (quote or "").strip()
    if len(q) < MIN_QUOTE:
        return None, 0
    hits = []
    for b in blocks:
        if b.get("kind") not in SRC_KINDS:
            continue
        t = (b.get("text") or "").strip()
        if len(t) < MIN_QUOTE:
            continue
        if q in t:
            # 同样包含整句引文时，取【最短】的那个块：段落块常 1~5 分钟，
            # 取最长块会把时间戳退回到段首，几十秒到几分钟的偏差
            hits.append((len(q), len(t), b))
        elif t in q:
            # 块比引文短（引文跨块拼接过），块越长覆盖越接近原文
            hits.append((len(t), -len(t), b))
    if not hits:
        return None, 0
    hits.sort(key=lambda x: (-x[0], x[1]))
    return hits[0][2], len(hits)


def _quote_of(c) -> str:
    if isinstance(c, dict):
        return str(c.get("q") or c.get("quote") or "").strip()
    return ""


def _id_of(c):
    if isinstance(c, dict):
        return c.get("id", c.get("i"))
    return c


def audit(con) -> dict:
    """只读对账：每条引用的指针状态

    返回 {"cites": 计数, "items": 按条目分布, "detail": [(uid, kind, idx, 结论)]}
    明细留给 --verbose 打印用，默认不占内存 —— 8923 条的明细打印出来没人看。
    """
    st = {"total": 0, "ok": 0, "wrong": 0, "dangling": 0, "unverified": 0,
          "fixable": 0, "fixable_unique": 0, "ambiguous": 0, "unrecoverable": 0}
    per_item = {"items": 0, "all_ok": 0, "part_bad": 0, "all_bad": 0}
    detail = []
    rows = con.execute("SELECT item_uid,kind,content FROM derived "
                       "WHERE kind IN ('key_points','insights')").fetchall()
    for r in rows:
        try:
            arr = json.loads(r["content"])
        except Exception:
            continue
        if not isinstance(arr, list):
            continue
        uid = r["item_uid"]
        blocks = _blocks(con, uid)
        by_id = {b["id"]: b for b in blocks}
        bad = tot = 0
        for idx, it in enumerate(arr):
            if not isinstance(it, dict):
                continue
            cites = it.get("cites")
            if not isinstance(cites, list):
                continue
            for c in cites:
                st["total"] += 1
                tot += 1
                cid, q = _id_of(c), _quote_of(c)
                b = by_id.get(cid)
                if not q:
                    st["unverified"] += 1
                    st["unrecoverable"] += 1
                    detail.append((uid, r["kind"], idx, "unverified"))
                    continue
                if b is not None and q in (b["text"] or ""):
                    st["ok"] += 1
                    continue
                bad += 1
                if b is None:
                    st["dangling"] += 1
                    verdict = "dangling"
                else:
                    st["wrong"] += 1
                    verdict = "wrong"
                nb, n = _match(blocks, q)
                if nb is not None:
                    st["fixable"] += 1
                    if n == 1:
                        st["fixable_unique"] += 1
                    else:
                        st["ambiguous"] += 1
                else:
                    st["unrecoverable"] += 1
                detail.append((uid, r["kind"], idx, verdict))
        if tot:
            per_item["items"] += 1
            if bad == 0:
                per_item["all_ok"] += 1
            elif bad == tot:
                per_item["all_bad"] += 1
            else:
                per_item["part_bad"] += 1
    return {"cites": st, "items": per_item, "detail": detail}


def repair(con, dry_run: bool = False, verbose: bool = False) -> dict:
    """把能唯一回查的引用改成正确块 id

    只改 cites 里的 id，quote 原样保留 —— quote 是回查依据，也是下一轮
    重建后还能再修一次的凭据。
    """
    st = {"items_scanned": 0, "items_changed": 0, "cites_fixed": 0,
          "ambiguous": 0, "unrecoverable": 0, "dry_run": dry_run}
    rows = con.execute("SELECT rowid AS rid,item_uid,kind,content FROM derived "
                       "WHERE kind IN ('key_points','insights')").fetchall()
    for r in rows:
        try:
            arr = json.loads(r["content"])
        except Exception:
            continue
        if not isinstance(arr, list):
            continue
        st["items_scanned"] += 1
        blocks = _blocks(con, r["item_uid"])
        by_id = {b["id"]: b for b in blocks}
        changed = 0
        for it in arr:
            if not isinstance(it, dict):
                continue
            cites = it.get("cites")
            if not isinstance(cites, list):
                continue
            for c in cites:
                cid, q = _id_of(c), _quote_of(c)
                if not q:
                    st["unrecoverable"] += 1
                    continue
                b = by_id.get(cid)
                if b is not None and q in (b["text"] or ""):
                    continue
                nb, n = _match(blocks, q)
                if nb is None:
                    st["unrecoverable"] += 1
                    continue
                if n != 1:
                    st["ambiguous"] += 1
                    continue
                if nb["id"] != cid:
                    if isinstance(c, dict):
                        c["id"] = nb["id"]
                    changed += 1
        if changed:
            st["items_changed"] += 1
            st["cites_fixed"] += changed
            if verbose:
                print("  %s 修复 %d 条" % (r["item_uid"], changed))
            if not dry_run:
                con.execute("UPDATE derived SET content=? WHERE rowid=?",
                            (json.dumps(arr, ensure_ascii=False), r["rid"]))
    if not dry_run:
        con.commit()
    return st


def main() -> int:
    import argparse
    from bili_digest import paths as _p
    _p.enable_utf8_stdout()
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB

    ap = argparse.ArgumentParser(description="修复 cites 的块指针（按引文回查）")
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--apply", action="store_true", help="真的写回（默认只对账）")
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args()

    con = connect(a.db)
    con.row_factory = __import__("sqlite3").Row
    if not a.apply:
        r = audit(con)
        s = r["cites"]
        print("  引用总数 %d" % s["total"])
        print("    指向正确   %d" % s["ok"])
        print("    错指       %d  （id 存在但引文不在该块）" % s["wrong"])
        print("    悬空       %d  （id 已不存在）" % s["dangling"])
        print("    旧格式     %d  （无引文，无从验证/修复）" % s["unverified"])
        print("    可回查修复 %d  （唯一命中 %d / 多命中 %d）" % (
            s["fixable"], s["fixable_unique"], s["ambiguous"]))
        print("    无法恢复   %d" % s["unrecoverable"])
        print("  按条目 %s" % r["items"])
    else:
        r = repair(con, dry_run=False, verbose=a.verbose)
        print("  扫描 %d 条 derived，改动 %d 条，修复 %d 处引用" % (
            r["items_scanned"], r["items_changed"], r["cites_fixed"]))
        print("  多命中跳过 %d，无法回查 %d" % (r["ambiguous"], r["unrecoverable"]))
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
