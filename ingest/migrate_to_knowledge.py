#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
migrate_to_knowledge —— 把旧格式数据迁入通用架构

背景：
  优化都做在 index.db（B站专用 chunks 表），而通用架构
  （core_schema/lifecycle/obsidian）挂在从未落数据的 knowledge.db 上。
  两套并行 = 架构分裂，必须合并。

映射关系：
  index.db.chunks                    →  knowledge.db.content_block
    source='danmaku'                 →    kind='danmaku'
    source='reply'                   →    kind='comment'
    source='subtitle'                →    kind='subtitle'
    source='meta'                    →    kind='meta'
  bili-digest-out/<bvid>/raw.sqlite  →  knowledge.db.item
    meta 键值表                       →    item 各字段

为什么保留 hash：
  content_block 有 (item_uid, kind, hash) 唯一索引，靠它做幂等重跑。
  重复执行迁移不会产生副本。
"""

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)
import paths  # noqa: E402,F401


import hashlib
import sqlite3
import sys
from pathlib import Path
from paths import DB as NEW_DB, DIGEST_DIR as DIGEST

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent

from core_schema import (KIND_COMMENT, KIND_DANMAKU, KIND_META, KIND_SUBTITLE,
                         add_block, add_tag, connect, make_uid, upsert_item)

OLD_DB = HERE / "index.db"

SOURCE_MAP = {
    "danmaku": KIND_DANMAKU,
    "reply": KIND_COMMENT,
    "subtitle": KIND_SUBTITLE,
    "meta": KIND_META,
}


def _int(v, default=None):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def load_item_meta(bvid: str) -> dict:
    """从 raw.sqlite 的 meta 键值表取条目元数据"""
    raw = DIGEST / bvid / "raw.sqlite"
    if not raw.exists():
        return {}
    c = sqlite3.connect(str(raw))
    try:
        md = {r[0]: r[1] for r in c.execute("SELECT k,v FROM meta")}
    except sqlite3.OperationalError:
        md = {}
    c.close()
    return md


def migrate(verbose=True) -> dict:
    if not OLD_DB.exists():
        raise SystemExit(f"找不到旧库 {OLD_DB}")

    old = sqlite3.connect(str(OLD_DB))
    old.row_factory = sqlite3.Row
    new = connect(NEW_DB)

    rows = old.execute("SELECT id,bvid,source,meta,extra,text,hash FROM chunks").fetchall()
    by_bvid = {}
    for r in rows:
        by_bvid.setdefault(r["bvid"], []).append(r)

    stat = {"items": 0, "blocks": 0, "skipped": 0, "by_kind": {}}

    for bvid, bl in sorted(by_bvid.items()):
        md = load_item_meta(bvid)
        uid = upsert_item(
            new,
            platform="bilibili",
            item_id=bvid,
            title=md.get("title"),
            url=f"https://www.bilibili.com/video/{bvid}",
            author_uid=md.get("owner_mid"),
            author_name=md.get("owner"),
            published_at=_int(md.get("pubdate")),
            duration_sec=_int(md.get("duration")),
            language="zh",
            extras={
                "aid": _int(md.get("aid")), "cid": _int(md.get("cid")),
                "tname": md.get("tname"), "desc": md.get("desc"),
                "view": _int(md.get("view")), "like": _int(md.get("like")),
                "reply_count": _int(md.get("reply")),
                "danmaku_count": _int(md.get("danmaku")),
                "legacy_id": True,
            })
        stat["items"] += 1

        # 标签
        if md.get("tags"):
            for t in str(md["tags"]).split(","):
                if t.strip():
                    add_tag(new, uid, t.strip(), kind="system", source="bilibili")

        # 内容块
        for r in bl:
            kind = SOURCE_MAP.get(r["source"])
            if not kind:
                continue
            offset = None
            if kind in (KIND_DANMAKU, KIND_SUBTITLE):
                offset = r["meta"]
            bid = add_block(new, uid, kind, r["text"] or "",
                            offset_sec=offset,
                            author=r["extra"] if kind == KIND_COMMENT else None,
                            weight=r["meta"] if kind == KIND_COMMENT else None,
                            index_fts=False)   # FTS 稍后统一重建，比逐条快
            if bid:
                stat["blocks"] += 1
                stat["by_kind"][kind] = stat["by_kind"].get(kind, 0) + 1
            else:
                stat["skipped"] += 1

    new.commit()
    if verbose:
        print(f"  迁移完成：{stat['items']} 条目，{stat['blocks']} 内容块"
              f"（跳过重复 {stat['skipped']}）")
        for k, v in sorted(stat["by_kind"].items(), key=lambda x: -x[1]):
            print(f"    {k:<10} {v}")

    old.close()
    new.close()
    return stat


if __name__ == "__main__":
    print("=== 迁移 index.db → knowledge.db ===")
    migrate()
