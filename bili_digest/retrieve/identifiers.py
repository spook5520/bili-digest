#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""identifiers —— UID / BV 这类标识符的精确查询

为什么要单独一层（2026-11-28 实测，同一个问题错了两次）：

  ① 把数字当查询词交给语义检索：
     问「收藏夹有 UID:1703875863 的视频吗」，kb_ask 返回 3 条无关视频
     （MC 光影 → 收藏夹整理工具 → QQ 登录），verdict 仍是 "yes"
     （理由是「top1 命中 3/5 个实义词」）。数字串没有语义，
     检索只能找到「碰巧共现」的块 —— 而"碰巧共现"不是"就是这个 UP"。

  ② 更早的一次答「没有」，依据是当时只有 1296 条 item 的部分索引，
     而库里其实有 2 条。**「没有」是关于全库的断言，而检索只看了一个子集。**
     所以本模块的返回值必须自带覆盖度快照（两库条数 + 同步时间），
     让「没有」永远带着边界，而不是一句无条件的结论。

两条规矩：
  · 标识符 -> 精确 SQL（item.author_uid / item.item_id，再对 shelf.db 的
    upper_mid / bvid 交叉一次），不走向量检索
  · 结论必带 coverage；检索层永远不替这里回答

边界：只有【恰好一个】标识符时才接管。含两个 BV 的对比类问题
（「BV1x 和 BV1y 有什么区别」）仍交回语义检索 —— 当成"查第一条"是另一种错答。
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path

from bili_digest import paths

# ── 标识符识别 ──
#
# 只认【有格式锚点】的写法：UID:123 / mid=123 / UP主123 / BV1xxxxxxxxx。
# 不认裸数字 —— 「2024」「第 3 集」「1703875863」在没有前缀时无法与
# 时间戳、期数区分，宁可交回语义检索，也不猜。
_UP_RE = re.compile(
    r"(?<![0-9A-Za-z])(?:UID|MID|UP主|up主)(?![0-9A-Za-z])\s*[:：=]?\s*(\d{4,12})",
    re.IGNORECASE)
_BV_RE = re.compile(
    r"(?<![0-9A-Za-z])(?:bilibili:)?[Bb][Vv]([0-9A-Za-z]{10})(?![0-9A-Za-z])")


def parse_identifier(query: str):
    """从查询里认出唯一一个标识符；认不出或认出多个都返回 None

    返回 {"kind": "up"|"video", "value": "..."}；
    "up" 的 value 是 B站 mid（字符串，保持库里 author_uid 的写法）。
    """
    s = (query or "").strip()
    if not s:
        return None

    found = []
    for m in _UP_RE.finditer(s):
        found.append((m.start(), {"kind": "up", "value": m.group(1)}))
    for m in _BV_RE.finditer(s):
        found.append((m.start(), {"kind": "video", "value": "BV" + m.group(1)}))
    if not found:
        return None

    found.sort(key=lambda x: x[0])
    uniq = []
    for _, spec in found:
        if spec not in uniq:
            uniq.append(spec)
    if len(uniq) != 1:
        # 多个不同标识符 = 对比/并列问题，不是"查这一个"
        return None
    return uniq[0]


def _fmt(ts):
    if not ts:
        return None
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _shelf_conn(shelf_path=None):
    """只读打开收藏夹同步库；不存在/打不开就返回 None（不编造覆盖度）"""
    p = Path(shelf_path) if shelf_path else Path(paths.SHELF_DB)
    if not p.exists():
        return None
    try:
        con = sqlite3.connect("file:%s?mode=ro" % p.as_posix(), uri=True,
                              timeout=5)
        con.row_factory = sqlite3.Row
        return con
    except sqlite3.Error:
        return None


def _coverage(con, scon):
    cov = {"knowledge_items": None, "knowledge_items_with_author_uid": None,
           "shelf_videos": None, "shelf_synced_at": None}
    try:
        cov["knowledge_items"] = con.execute(
            "SELECT COUNT(*) FROM item").fetchone()[0]
        cov["knowledge_items_with_author_uid"] = con.execute(
            "SELECT COUNT(*) FROM item "
            "WHERE author_uid IS NOT NULL AND author_uid<>''").fetchone()[0]
    except sqlite3.Error:
        pass
    if scon is not None:
        try:
            cov["shelf_videos"] = scon.execute(
                "SELECT COUNT(*) FROM video").fetchone()[0]
            row = scon.execute("SELECT MAX(synced_at) FROM folder").fetchone()
            cov["shelf_synced_at"] = _fmt(row[0] if row else None)
        except sqlite3.Error:
            pass
    return cov


def _kb_rows(con, spec):
    cols = ("uid,item_id,title,url,author_uid,author_name,duration_sec,"
            "saved_at,published_at,extras")
    if spec["kind"] == "up":
        return con.execute(
            "SELECT " + cols + " FROM item WHERE platform=? AND author_uid=? "
            "ORDER BY COALESCE(saved_at,0) DESC",
            (paths.PLATFORM, spec["value"])).fetchall()
    return con.execute(
        "SELECT " + cols + " FROM item WHERE platform=? AND item_id=? "
        "ORDER BY COALESCE(saved_at,0) DESC",
        (paths.PLATFORM, spec["value"])).fetchall()


def _collections(con, item_uid):
    try:
        return [(r[0], _fmt(r[1])) for r in con.execute(
            "SELECT c.name, m.added_at FROM collection_member m "
            "LEFT JOIN collection c ON c.id=m.collection_id "
            "WHERE m.item_uid=? ORDER BY m.added_at", (item_uid,))]
    except sqlite3.Error:
        return []


def _block_count(con, item_uid):
    try:
        return con.execute(
            "SELECT COUNT(*) FROM content_block WHERE item_uid=?",
            (item_uid,)).fetchone()[0]
    except sqlite3.Error:
        return 0


def _play(extras):
    try:
        return json.loads(extras or "{}").get("play")
    except (TypeError, ValueError):
        return None


def _kb_item(con, r):
    uid = r[0]
    return {
        "item_uid": uid,
        "item_id": r[1],
        "title": r[2],
        "url": r[3],
        "author_uid": r[4],
        "author": r[5],
        "duration_sec": r[6],
        "saved_at": _fmt(r[7]),
        "published_at": _fmt(r[8]),
        "play": _play(r[9]),
        "collections": [{"name": n, "added_at": t}
                        for n, t in _collections(con, uid)],
        "blocks": _block_count(con, uid),
    }


def _shelf_rows(scon, spec):
    if scon is None:
        return []
    cols = "bvid,title,upper,upper_mid,fav_time,pubtime,duration,play"
    try:
        if spec["kind"] == "up":
            return scon.execute(
                "SELECT " + cols + " FROM video WHERE upper_mid=? "
                "ORDER BY COALESCE(fav_time,0) DESC",
                (int(spec["value"]),)).fetchall()
        return scon.execute(
            "SELECT " + cols + " FROM video WHERE bvid=?",
            (spec["value"],)).fetchall()
    except (sqlite3.Error, ValueError):
        return []


def _shelf_folders(scon, bvid):
    try:
        return [r[0] for r in scon.execute(
            "SELECT f.title FROM membership m "
            "LEFT JOIN folder f ON f.id=m.folder_id WHERE m.bvid=?",
            (bvid,))]
    except sqlite3.Error:
        return []


def lookup(con, spec, shelf_path=None):
    """精确查一个标识符：knowledge.db 为主，shelf.db 只读交叉

    返回 {"items": [...], "shelf_only": [...], "coverage": {...}, ...}
    items 是知识库里的条目（含字幕块数/收藏夹归属）；
    shelf_only 是「在收藏夹里、但还没入库」的 —— 这两种情况的回答不一样，
    混在一起说会让人以为库里已经有它的内容。
    """
    scon = _shelf_conn(shelf_path)
    try:
        rows = _kb_rows(con, spec)
        items = [_kb_item(con, r) for r in rows]
        have = {it["item_id"] for it in items}

        shelf_only = []
        for r in _shelf_rows(scon, spec):
            if r[0] in have:
                continue
            shelf_only.append({
                "bvid": r[0],
                "title": r[1],
                "author": r[2],
                "author_uid": str(r[3]) if r[3] is not None else None,
                "fav_time": _fmt(r[4]),
                "pubtime": _fmt(r[5]),
                "duration_sec": r[6],
                "play": r[7],
                "folders": _shelf_folders(scon, r[0]),
            })

        return {"items": items, "shelf_only": shelf_only,
                "coverage": _coverage(con, scon)}
    finally:
        if scon is not None:
            scon.close()


def _describe(spec, res):
    """一句话结论 —— 状态机而不是模板填空，和 kb_ask 的 next 同一个位置"""
    n = len(res["items"])
    sho = res["shelf_only"]
    cov = res["coverage"]
    label = "UID" if spec["kind"] == "up" else "BV号"
    if cov.get("shelf_videos") is None:
        shelf_txt = "收藏夹同步库不可用（未同步或文件不存在）"
    else:
        shelf_txt = "收藏夹同步库 %s 条（同步于 %s）" % (
            cov["shelf_videos"], cov.get("shelf_synced_at") or "未知")
    bound = ("覆盖范围：知识库 %s 条（有 author_uid 的 %s 条）+ %s。"
             "同步之后新增的不在这次判断内。"
             % (cov.get("knowledge_items"),
                cov.get("knowledge_items_with_author_uid"), shelf_txt))

    if n:
        who = res["items"][0].get("author") or ""
        if spec["kind"] == "up":
            head = "有：%d 条，作者「%s」(UID %s)。" % (n, who, spec["value"])
        else:
            head = "有：%s「%s」，作者「%s」。%d 条。" % (
                spec["value"], res["items"][0].get("title"), who, n)
        tail = "全部列在 items 里，未截断。"
        if sho:
            tail += "另有 %d 条只在收藏夹同步库里、尚未入库。" % len(sho)
        return head + tail + bound

    if sho:
        return ("知识库里没有 %s %s，但收藏夹同步库里有 %d 条（尚未入库，没有正文可查）。"
                % (label, spec["value"], len(sho)) + bound)

    return ("没有：%s %s 在知识库与收藏夹同步库里都没有命中。"
            % (label, spec["value"]) + bound)


def answer(con, question: str, shelf_path=None):
    """标识符问题 -> 直接可返回的结构；不是标识符问题返回 None

    entry 的位置：kb_ask / kb_search 在【任何检索之前】调用它 ——
    标识符必须走精确匹配，一旦交给向量检索就必然产出「碰巧共现」的块。
    """
    spec = parse_identifier(question)
    if not spec:
        return None
    res = lookup(con, spec, shelf_path=shelf_path)
    state = "found" if (res["items"] or res["shelf_only"]) else "absent"
    return {
        "question": question,
        "intent": "identifier",
        "identifier": spec,
        "state": state,
        "coverage": res["coverage"],
        "total_items": len(res["items"]),
        "items": res["items"],
        "shelf_only": res["shelf_only"],
        "next": _describe(spec, res),
        "note": ("标识符查询走精确匹配（author_uid / item_id），"
                 "不是语义检索 —— 数字没有语义，检索会返回碰巧共现的块。"),
    }
