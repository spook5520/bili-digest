#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""收藏夹对齐检查 —— 回答「收藏夹里有什么是本地库还没有的」

分工：
  · 联网同步收藏夹到 shelf.db 由 bili_shelf.do_folders 负责（带自适应节流）
  · 本模块只做**比对**：shelf.db 有、knowledge.db 没有的，就是落后于收藏夹的部分

用法：
  python -m bili_digest.ingest.shelf_cli new            # 只比对，不联网
  python -m bili_digest.ingest.shelf_cli new --sync     # 先同步再比对（慢，要节流）
"""
import argparse
import json
import sqlite3
import sys


def _utf8() -> None:
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")


def _kb_ids(kb_path) -> set:
    """本地库认识的 bvid。item.item_id 是 bvid，platform 区分来源。"""
    con = sqlite3.connect(str(kb_path))
    try:
        return {r[0] for r in con.execute("select item_id from item where platform='bilibili'")}
    finally:
        con.close()


def shelf_ids(con: sqlite3.Connection) -> set:
    return {r[0] for r in con.execute("select bvid from video")}


def missing(con: sqlite3.Connection, known: set, limit: int = 0, rules: dict | None = None) -> list:
    """收藏夹里本地库没有的条目，按收藏时间倒序（新的先看）。

    ★ 必须过滤 blocklist（2026-11-25 实测）：
      `purge --up` 只删本地，不取消 B站收藏。删完之后收藏夹里还在，
      于是这里判定「本地没有」→ 每一轮都当新增报出来 —— 删过的东西会一直回来。
      blocklist 是唯一能表达「这条我知道，但我不要」的地方。
      实测：删掉杀马特benben 的 7 条后，shelf-watch 一轮报了 7 条「收藏夹新增」。

    用 is_blocked 而不是自己比字符串：它已经处理了 video / up / partition /
    keyword / tag 五类规则，自己写一遍只会漏掉其中几类。
    """
    rows = con.execute(
        "select bvid, title, upper, pubtime, duration, fav_time, upper_mid from video"
        " order by fav_time desc"
    ).fetchall()
    out = []
    for b, t, u, p, d, f, mid in rows:
        if b in known:
            continue
        if rules:
            from bili_digest.schema.core_schema import is_blocked
            hit, _why = is_blocked(rules, item_id=b, author_uid=str(mid or ""))
            if hit:
                continue
        out.append({"bvid": b, "title": t or "", "upper": u or "",
                    "pubtime": p, "duration": d, "fav_time": f})
    return out[:limit] if limit else out


def cmd_new(args) -> int:
    from bili_digest.ingest import bili_shelf as bs
    from bili_digest import paths

    if args.sync:
        # do_folders 会打印进度（"共 N 个收藏夹…"）。stdout 是 JSON 通道，任何打印都会
        # 让调用方解析失败（实测：shelf_cli stdout is not JSON）。进度改走 stderr。
        import contextlib
        import sys as _sys
        cred = bs.load_credential()
        with contextlib.redirect_stdout(_sys.stderr):
            bs.do_folders(cred)

    con = bs.connect()
    try:
        known = _kb_ids(paths.HERE / "knowledge.db")
        # 屏蔽规则从 knowledge.db 读（shelf.db 里没有这张表）
        rules = None
        try:
            from bili_digest.schema.core_schema import load_blocklist
            _kb = sqlite3.connect(str(paths.HERE / "knowledge.db"))
            try:
                rules = load_blocklist(_kb)
            finally:
                _kb.close()
        except Exception:
            rules = None
        found = missing(con, known, args.limit, rules)
        total = con.execute("select count(*) from video").fetchone()[0]
    finally:
        con.close()
    print(json.dumps({
        "shelf": total,
        "known": len(known),
        "missing": len(found),
        "items": found,
        "synced": bool(args.sync),
    }, ensure_ascii=False))
    return 0


def main() -> int:
    _utf8()
    ap = argparse.ArgumentParser(description="Is the local library behind the Bilibili shelf?")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("new", help="shelf entries the local library does not have")
    p.add_argument("--sync", action="store_true", help="refresh shelf.db first (slow: throttled)")
    p.add_argument("--limit", type=int, default=0)
    p.set_defaults(func=cmd_new)
    a = ap.parse_args()
    return a.func(a) or 0


if __name__ == "__main__":
    sys.exit(main())
