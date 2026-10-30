#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
import_collections —— 把 shelf.db 的收藏关系导入 knowledge.db

为什么需要：
  bili_shelf.py 写 shelf.db（收藏夹同步，独立库），
  而通用架构用 knowledge.db（item / collection / collection_member）。
  两者此前完全没打通 —— 导致分级时 saved 恒为 0，
  内容信号再强也跨不过阈值（实测 4 个视频全被误判 discarded）。

导入内容：
  shelf.db.folder       →  knowledge.db.collection
  shelf.db.video        →  knowledge.db.item（补元数据，含收藏时间）
  shelf.db.membership   →  knowledge.db.collection_member

幂等：全部用 INSERT ... ON CONFLICT，重复执行不产生副本。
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


import sqlite3
import sys
from pathlib import Path
from paths import DB as KB, SHELF_DB as SHELF, PLATFORM

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent

from core_schema import connect, make_uid, now_sec, upsert_item



def import_collections(verbose=True) -> dict:
    if not SHELF.exists():
        raise SystemExit(f"找不到 {SHELF}，先跑 bili_shelf.py sync")
    sh = sqlite3.connect(str(SHELF))
    sh.row_factory = sqlite3.Row
    kb = connect(KB)

    stat = {"folders": 0, "videos": 0, "members": 0}

    # 1) 收藏夹
    for f in sh.execute("SELECT id,title,media_count,attr,fav_time,synced_at FROM folder"):
        cid = make_uid(PLATFORM, str(f["id"]))
        kb.execute("""
            INSERT INTO collection(id,platform,name,total,extras,synced_at)
            VALUES(?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name, total=excluded.total,
                extras=excluded.extras, synced_at=excluded.synced_at
        """, (cid, PLATFORM, f["title"], f["media_count"],
              f'{{"attr":{f["attr"] or 0},"fav_time":{f["fav_time"] or 0}}}',
              f["synced_at"]))
        stat["folders"] += 1

    # 2) 视频元数据 + 收藏关系
    vids = {r["bvid"]: r for r in sh.execute(
        "SELECT bvid,title,intro,upper_mid,upper,fav_time,pubtime,duration,"
        "play,danmaku,cover,attr,type FROM video")}

    for m in sh.execute("SELECT folder_id,bvid,fav_time FROM membership"):
        v = vids.get(m["bvid"])
        if not v:
            continue
        uid = upsert_item(
            kb, platform=PLATFORM, item_id=m["bvid"],
            title=v["title"],
            url=f"https://www.bilibili.com/video/{m['bvid']}",
            author_uid=str(v["upper_mid"]) if v["upper_mid"] else None,
            author_name=v["upper"],
            published_at=v["pubtime"],
            saved_at=v["fav_time"],
            duration_sec=v["duration"],
            cover=v["cover"],
            extras={"intro": v["intro"], "play": v["play"],
                    "danmaku_count": v["danmaku"], "legacy_id": True})
        stat["videos"] += 1

        cid = make_uid(PLATFORM, str(m["folder_id"]))
        kb.execute("""
            INSERT INTO collection_member(collection_id,item_uid,added_at)
            VALUES(?,?,?)
            ON CONFLICT(collection_id,item_uid) DO UPDATE SET
                added_at=excluded.added_at
        """, (cid, uid, m["fav_time"]))
        stat["members"] += 1

    kb.commit()
    if verbose:
        print(f"  导入收藏夹 {stat['folders']} 个，视频 {stat['videos']} 个，"
              f"收藏关系 {stat['members']} 条")
        n_mem = kb.execute("SELECT COUNT(*) FROM collection_member").fetchone()[0]
        n_item = kb.execute("SELECT COUNT(*) FROM item").fetchone()[0]
        print(f"  knowledge.db 现状：item {n_item}，collection_member {n_mem}")

    sh.close()
    kb.close()
    return stat


if __name__ == "__main__":
    print("=== shelf.db → knowledge.db ===")
    import_collections()
