#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
import_collections —— 把 shelf.db 的收藏关系导入 knowledge.db

为什么需要：
  bili_shelf.py 写 shelf.db（收藏夹同步，独立库），
  而通用架构用 knowledge.db（item / collection / collection_member）。
  两者此前完全没打通 —— 导致分级时 saved 恒为 0，
  内容信号再强也跨不过阈值（实测 4 个视频全被误判 discarded）。

导入内容（用户规则 2026-11-28）：

  收藏夹（folder_id > 0）    → collection + item + collection_member
  稍后再看 / 专栏 / 私信      → item + collection_member
  订阅合集（season）          → 只建 collection 一行，记「作者 + 粗略类型」，
                               不建 item、不建 member

  「全部合集只保留我自己订阅的合集」：shelf 里不再是订阅的合集行
  （历史上按 UP 全量同步进来的那批）连同 knowledge.db 里对应的 collection
  与 collection_member 一起清掉，item 本身不动 —— 已提炼的内容不因合集失效
  而消失，只是不再声称「它属于某个合集」。

幂等：upsert 全部用 INSERT ... ON CONFLICT；清理是「不在保留集合里才删」，
重复执行不产生副本、也不会越删越多。
"""

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


import json
import sqlite3
import sys
from pathlib import Path
from bili_digest.paths import DB as KB, SHELF_DB as SHELF, PLATFORM
from bili_digest.ingest import bili_shelf as bs
from bili_digest.ingest import source_policy as sp

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent

from bili_digest.schema.core_schema import connect, make_uid, upsert_item


def _collection_id(folder_id) -> str:
    return make_uid(PLATFORM, str(folder_id))


def _folder_numeric_id(cid):
    """collection.id（'bilibili:-1000123'）→ 数字 folder id；解析不了返回 None。"""
    text = str(cid or "")
    if ":" not in text:
        return None
    try:
        return int(text.split(":", 1)[1])
    except (TypeError, ValueError):
        return None


def _existing_collections(kb) -> dict:
    """knowledge.db 里 bilibili 的 collection：{collection_id: folder_id}。"""
    out = {}
    for (cid,) in kb.execute("SELECT id FROM collection WHERE platform=?",
                             (PLATFORM,)):
        fid = _folder_numeric_id(cid)
        if fid is not None:
            out[cid] = fid
    return out


def import_collections(verbose: bool = True, dry_run: bool = False) -> dict:
    """shelf.db → knowledge.db。

    dry_run=True 时只统计「会导入 / 会清理多少」，不写任何一行。
    """
    if not SHELF.exists():
        raise SystemExit(f"找不到 {SHELF}，先跑 bili_shelf.py sync")
    sh = sqlite3.connect(str(SHELF))
    sh.row_factory = sqlite3.Row
    bs.ensure_schema(sh)
    kb = connect(KB)

    stat = {"folders": 0, "seasons": 0, "videos": 0, "members": 0,
            "removed_seasons": 0, "removed_members": 0,
            "prune_skipped": False, "dry_run": bool(dry_run)}

    rows = sh.execute(
        "SELECT id,title,media_count,attr,fav_time,synced_at,upper_mid,"
        "upper_name,kind,mtime,subscribed,sub_account FROM folder").fetchall()

    keep_seasons: dict[int, dict] = {}
    favorite_folders: list[sqlite3.Row] = []
    for f in rows:
        if sp.is_season_folder(f["id"]):
            if int(f["subscribed"] or 0):
                keep_seasons[int(f["id"])] = f
            continue
        favorite_folders.append(f)

    # 1) 收藏夹：照常导成 collection（extras 保留原有字段）
    for f in favorite_folders:
        cid = _collection_id(f["id"])
        extras = json.dumps({"attr": f["attr"] or 0,
                             "fav_time": f["fav_time"] or 0},
                            ensure_ascii=False)
        if not dry_run:
            kb.execute("""
                INSERT INTO collection(id,platform,name,total,extras,synced_at)
                VALUES(?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET
                    name=excluded.name, total=excluded.total,
                    extras=excluded.extras, synced_at=excluded.synced_at
            """, (cid, PLATFORM, f["title"], f["media_count"], extras,
                  f["synced_at"]))
        stat["folders"] += 1

    # 2) 订阅合集：只建一行、只留必要信息（作者 / 粗略类型）
    for fid, f in keep_seasons.items():
        cid = _collection_id(fid)
        extras = json.dumps({
            "subscribed": True,
            "author_mid": f["upper_mid"],
            "author_name": f["upper_name"] or "",
            "kind": f["kind"] or "其他",
            "last_updated": f["mtime"] or 0,
            "account": f["sub_account"] or "",
        }, ensure_ascii=False)
        if not dry_run:
            kb.execute("""
                INSERT INTO collection(id,platform,name,total,extras,synced_at)
                VALUES(?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET
                    name=excluded.name, total=excluded.total,
                    extras=excluded.extras, synced_at=excluded.synced_at
            """, (cid, PLATFORM, f["title"], f["media_count"], extras,
                  f["synced_at"]))
        stat["seasons"] += 1

    # 3) 清理：不在保留集合里的合集 collection + 所有合集成员关系。
    #
    #    shelf 里一条订阅都没有时【不清理】—— 否则「还没跑订阅同步」
    #    会被误判成「我没有任何订阅」，把库里所有合集行一次删光。
    keep_ids = {_collection_id(fid) for fid in keep_seasons}
    existing = _existing_collections(kb)
    stale = [(cid, fid) for cid, fid in existing.items()
             if sp.is_season_folder(fid) and cid not in keep_ids]
    if not keep_seasons:
        stat["prune_skipped"] = True
    else:
        for cid, _fid in stale:
            n = kb.execute("SELECT COUNT(*) FROM collection_member "
                           "WHERE collection_id=?", (cid,)).fetchone()[0]
            stat["removed_seasons"] += 1
            stat["removed_members"] += int(n or 0)
            if not dry_run:
                kb.execute("DELETE FROM collection_member WHERE collection_id=?",
                           (cid,))
                kb.execute("DELETE FROM collection WHERE id=?", (cid,))
        # 订阅合集本身也清空成员 —— 合集不装视频，只做更新提醒。
        for cid in keep_ids:
            n = kb.execute("SELECT COUNT(*) FROM collection_member "
                           "WHERE collection_id=?", (cid,)).fetchone()[0]
            stat["removed_members"] += int(n or 0)
            if not dry_run:
                kb.execute("DELETE FROM collection_member WHERE collection_id=?",
                           (cid,))

    # 4) 视频元数据 + 收藏关系（只走允许进库的来源）
    vids = {r["bvid"]: r for r in sh.execute(
        "SELECT bvid,title,intro,upper_mid,upper,fav_time,pubtime,duration,"
        "play,danmaku,cover,attr,type FROM video")}

    for m in sh.execute("SELECT folder_id,bvid,fav_time FROM membership"):
        if sp.is_season_folder(m["folder_id"]):
            continue          # 合集成员不进库（订阅合集不再整季拉取）
        if not sp.is_ingest_source(m["folder_id"]):
            continue
        v = vids.get(m["bvid"])
        if not v:
            continue
        if dry_run:
            stat["videos"] += 1
            stat["members"] += 1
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

        cid = _collection_id(m["folder_id"])
        kb.execute("""
            INSERT INTO collection_member(collection_id,item_uid,added_at)
            VALUES(?,?,?)
            ON CONFLICT(collection_id,item_uid) DO UPDATE SET
                added_at=excluded.added_at
        """, (cid, uid, m["fav_time"]))
        stat["members"] += 1

    if not dry_run:
        kb.commit()
    if verbose:
        prefix = "（演练，不写库）" if dry_run else ""
        print(f"  导入收藏夹 {stat['folders']} 个、订阅合集 {stat['seasons']} 个"
              f"（只留作者/类型）、视频 {stat['videos']} 个、"
              f"收藏关系 {stat['members']} 条{prefix}")
        if stat["prune_skipped"]:
            print("  [!] shelf 里没有订阅合集行，跳过合集清理"
                  "（先跑 python -m bili_digest.ingest.subscriptions --sync）")
        elif stat["removed_seasons"]:
            print(f"  清理非订阅合集 {stat['removed_seasons']} 个、"
                  f"合集成员关系 {stat['removed_members']} 条{prefix}")
        n_mem = kb.execute("SELECT COUNT(*) FROM collection_member").fetchone()[0]
        n_item = kb.execute("SELECT COUNT(*) FROM item").fetchone()[0]
        print(f"  knowledge.db 现状：item {n_item}，collection_member {n_mem}")

    sh.close()
    kb.close()
    return stat


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="shelf.db → knowledge.db（合集只留订阅）")
    ap.add_argument("--dry-run", action="store_true",
                    help="只统计会导入/清理多少，不写库")
    a = ap.parse_args()
    print("=== shelf.db → knowledge.db ===")
    import_collections(dry_run=a.dry_run)
