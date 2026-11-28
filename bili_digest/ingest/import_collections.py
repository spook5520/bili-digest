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

★ 搬运 UP 的合集不进库（2026-11-28）：
  合集是 UP 的整季投稿包，不是用户的收藏动作；而把整季灌进来的正是合集。
  第一版挡了全部合集，用户追问「你一刀切了吗」—— 实测库里 228 个有内容的
  合集里只有搬运 UP 的 28 个该挡（音乐 / 游戏 / 原创向的合集照常要）。
  所以只跳过【搬运 UP】的合集：判据见 source_policy.mirror_ups
  （标题「| 原频道名」占比；live 实测搬运 UP 83.3%，其他 UP 最高 1.8%）。
  用户同时收藏过的条目照常导入。

幂等：全部用 INSERT ... ON CONFLICT，重复执行不产生副本。
"""

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


import sqlite3
import sys
from pathlib import Path
from bili_digest.paths import DB as KB, SHELF_DB as SHELF, PLATFORM

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent

from bili_digest.schema.core_schema import connect, make_uid, now_sec, upsert_item
from bili_digest.ingest import source_policy as sp



def import_collections(verbose=True) -> dict:
    if not SHELF.exists():
        raise SystemExit(f"找不到 {SHELF}，先跑 bili_shelf.py sync")
    sh = sqlite3.connect(str(SHELF))
    sh.row_factory = sqlite3.Row
    kb = connect(KB)

    stat = {"folders": 0, "videos": 0, "members": 0,
            "mirror_seasons": 0, "mirror_members": 0}

    # 搬运 UP 的合集 = 要跳过的那批。合集代表 UP 取成员最多的那个
    # （合集属于创建者，理论上只有一个 mid；取多数是防脏数据）。
    mirror = sp.mirror_ups(sh)
    season_up = {}
    for fid, mid, _n in sh.execute(
            "SELECT m.folder_id, v.upper_mid, COUNT(*) AS n "
            "FROM membership m JOIN video v ON v.bvid = m.bvid "
            "WHERE m.folder_id <= ? "
            "GROUP BY m.folder_id, v.upper_mid ORDER BY n DESC",
            (sp.SEASON_ID_BASE,)):
        season_up.setdefault(fid, mid)
    mirror_seasons = {fid for fid, mid in season_up.items()
                      if mid is not None and str(mid) in mirror}

    # 1) 收藏夹
    for f in sh.execute("SELECT id,title,media_count,attr,fav_time,synced_at FROM folder"):
        # ★ 只挡搬运 UP 的合集（2026-11-28）：合集是 UP 的整季投稿包，
        #   用户没点过收藏；但音乐 / 游戏 / 原创向的合集用户要看，不能一刀切。
        if f["id"] in mirror_seasons:
            stat["mirror_seasons"] += 1
            continue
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
        # 搬运 UP 的合集成员跳过；只在合集里的视频因此也不会被建 item。
        # 用户真收藏过的条目（同时挂在收藏夹）走另一条 membership，照常导入。
        if m["folder_id"] in mirror_seasons:
            stat["mirror_members"] += 1
            continue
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
        if stat["mirror_seasons"] or stat["mirror_members"]:
            print(f"  跳过搬运 UP 的合集 {stat['mirror_seasons']} 个、"
                  f"合集来源关系 {stat['mirror_members']} 条"
                  f"（判据见 source_policy；其他合集照常导入）")
        n_mem = kb.execute("SELECT COUNT(*) FROM collection_member").fetchone()[0]
        n_item = kb.execute("SELECT COUNT(*) FROM item").fetchone()[0]
        print(f"  knowledge.db 现状：item {n_item}，collection_member {n_mem}")

    sh.close()
    kb.close()
    return stat


if __name__ == "__main__":
    print("=== shelf.db → knowledge.db ===")
    import_collections()
