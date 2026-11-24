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


def missing(con: sqlite3.Connection, known: set, limit: int = 0) -> list:
    """收藏夹里本地库没有的条目，按收藏时间倒序（新的先看）。"""
    rows = con.execute(
        "select bvid, title, upper, pubtime, duration, fav_time from video order by fav_time desc"
    ).fetchall()
    out = [
        {"bvid": b, "title": t or "", "upper": u or "", "pubtime": p, "duration": d, "fav_time": f}
        for b, t, u, p, d, f in rows if b not in known
    ]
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
        found = missing(con, known, args.limit)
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
