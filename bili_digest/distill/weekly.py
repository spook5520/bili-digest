# -*- coding: utf-8 -*-
"""
weekly —— 每周简报：把「该看什么」主动送到眼前

为什么需要
    本项目所有输出都要用户提问才产生。能力都在（trends / rot / coverage），
    但没人主动跑 —— 缺的是触发方式。

    依据（知乎《收藏了200条再也没打开？》的 CODE-K 四步法）：它列的四项能力里，
    前三项（打标签 / 双链图谱 / 带引用检索）本项目都有，唯独「每周推荐主题」没有。
    原文把它列为「最有复利的一步」：「收藏不等于拥有，整理不等于掌握」。

★ 第一版做错了：我按「本周热点」的形态做，结果两个板块常年为空。
  实测数据：saved_at 覆盖 2021-07 ~ 2026-10，有 derived 的 597 条里
  近 7 天 0 条、7~30 天 7 条、30~90 天 21 条、**90 天以上 569 条**。
  这个库不是「持续流入的流」，是「几年攒下来的堆」——所以「本周新增/热点」
  几乎永远空，而「该复核」需要新资料涌入，也空。

  换成匹配数据形态的问题才成立：**这些收藏，多久没被碰过。**
  那正是「收藏夹是坟场」的实证 —— query_log 只有 83 条记录，
  而库里有 1269 条，意味着绝大多数条目从没出现在任何一次检索结果里。

三个板块（都由已有数据算出，不新增 LLM 调用）
    1. 从没被查过 —— 按收藏时长排序，越久越该处理
    2. 空壳       —— 收藏了但没内容的
    3. 提议       —— 从上面挑三条「这周可以做」

边界
    · 不生成文章、不写初稿（那要 LLM 调用，本项目不做生成）
    · 「碰过」的判据是 query_log.hits_json 里出现过，不是「被点开过」——后者没记录
"""

import os as _os
import sys as _sys

ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
from bili_digest import paths  # noqa: E402,F401

import json as _json
import time as _time


def touched_uids(con) -> set:
    """出现在任何一次检索结果里的条目 uid（从 hits_json 解析）"""
    out = set()
    for r in con.execute("SELECT hits_json FROM query_log WHERE hits_json IS NOT NULL"):
        try:
            for h in _json.loads(str(r[0])):
                u = h.get("uid")
                if u:
                    out.add(u)
        except Exception:
            continue
    return out


def never_touched(con, top: int = 8) -> dict:
    """从没被查过的条目，按收藏时长降序"""
    seen = touched_uids(con)
    rows = con.execute(
        "SELECT uid, title, saved_at, duration_sec FROM item "
        "WHERE saved_at > 0 ORDER BY saved_at ASC").fetchall()
    now = int(_time.time())
    cold = []
    for r in rows:
        if r[0] in seen:
            continue
        age = (now - int(r[2])) // 86400
        cold.append({"uid": r[0], "title": str(r[1] or ""),
                     "days": age, "duration_sec": r[3]})
    total = len(cold)
    cold.sort(key=lambda x: -x["days"])
    return {"total": total, "sample": cold[:top],
            "touched": len(seen), "items": len(rows)}


def shells(con, top: int = 5) -> dict:
    """收藏了但没内容"""
    rows = con.execute(
        "SELECT i.uid, i.title, i.duration_sec FROM item i "
        "WHERE NOT EXISTS (SELECT 1 FROM content_block b WHERE b.item_uid = i.uid) "
        "ORDER BY i.duration_sec DESC LIMIT ?", (top,)).fetchall()
    total = con.execute(
        "SELECT COUNT(*) FROM item i WHERE NOT EXISTS "
        "(SELECT 1 FROM content_block b WHERE b.item_uid = i.uid)").fetchone()[0]
    return {"total": total, "sample": [
        {"uid": r[0], "title": str(r[1] or ""), "duration_sec": r[2]} for r in rows]}


def build(con) -> dict:
    return {"cold": never_touched(con), "shells": shells(con)}


def proposals(data: dict) -> list:
    """挑三条「这周可以做」—— 只挑，不生成"""
    out = []
    c = data["cold"]
    if c["sample"]:
        b = c["sample"][0]
        out.append("回看：%s（%s，%d 天前收的，从没被查过）" % (
            b["title"][:28], b["uid"].split(":")[-1], b["days"]))
    s = data["shells"]
    if s["sample"]:
        b = s["sample"][0]
        out.append("补抓：%s（%s，%d 分钟）—— 收藏了但没内容" % (
            b["title"][:28], b["uid"].split(":")[-1], (b["duration_sec"] or 0) // 60))
    if len(c["sample"]) > 3:
        b = c["sample"][3]
        out.append("回看：%s（%s，%d 天前）" % (
            b["title"][:28], b["uid"].split(":")[-1], b["days"]))
    return out[:3]


def main() -> int:
    import argparse
    from bili_digest import paths as _p
    _p.enable_utf8_stdout()
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB
    ap = argparse.ArgumentParser(description="每周简报：把「该看什么」主动送到眼前")
    ap.add_argument("--top", type=int, default=8, help="每节列几条（默认 8）")
    a = ap.parse_args()
    con = connect(DB)
    con.row_factory = __import__("sqlite3").Row
    try:
        d = build(con)
        c, s = d["cold"], d["shells"]
        print("  ── 本周简报 ─────────────────────────────")
        print()
        print("  从没被查过   %d / %d 条" % (c["total"], c["items"]))
        print("  （有检索记录的只有 %d 条，其余从没在任何结果里出现过）" % c["touched"])
        for b in c["sample"][:a.top]:
            print("    %4d 天  %-14s %s" % (b["days"], b["uid"].split(":")[-1], b["title"][:44]))
        print()
        print("  空  壳       %d 条（收藏了但没内容）" % s["total"])
        for b in s["sample"][:3]:
            print("    %4d 分  %-14s %s" % ((b["duration_sec"] or 0) // 60,
                                           b["uid"].split(":")[-1], b["title"][:44]))
        print()
        ps = proposals(d)
        if ps:
            print("  这周可以做")
            for i, p in enumerate(ps, 1):
                print("    %d. %s" % (i, p))
    finally:
        con.close()


if __name__ == "__main__":
    main()