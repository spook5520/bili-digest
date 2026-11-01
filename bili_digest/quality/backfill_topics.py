#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
backfill_topics —— 给「有 tags 但没 topics」的条目补主题词

为什么只做这一小类
    实测（2026-11-01）：没 topics 的 514 条里
      A 空壳（无内容无提炼）  487   ← 不是 topics 问题，是没抓内容
      D 有内容无要点           22   ← 只有 meta/comment/danmaku，没有字幕
      C 有 tags 无 topics       5   ← 只有这一类是「该有却漏了」
      B 有要点但 topics 空       0   ← 提炼流程从不会漏 topics

    D 类不补：它的内容是观众评论与简介，从那里抽主题词等于把「观众说的」
    当成「视频讲什么」，那会污染 topic_member 与 MOC。宁可让它留在孤儿里。

为什么零 token
    tags 已经是人工/平台给出的分类，直接映射成 topics 即可，不调模型。
    （tags 里的作者名如 any_austin 会被过滤 —— 那不是主题。）

用法
    python -m bili_digest.quality.backfill_topics            # 只读，报告
    python -m bili_digest.quality.backfill_topics --apply    # 写回
"""

import json

# 作者名当 tag 的情况：单段、全小写+下划线、且在全库 item.author_name 里出现过
_MIN_LEN = 2


def _norm(x: str) -> str:
    """归一化：去空格、下划线、连字符，转小写
    'Any Austin' / 'any_austin' / 'Any-Austin' 是同一个作者的三种写法。
    """
    return "".join(ch for ch in (x or "").lower() if ch.isalnum())


# 带下划线的纯小写串基本是 ID / UP 主名（any_austin），不是主题词。
# 主题词里几乎不会出现下划线；大写缩写（MOD/GTA/VR）也不匹配这条。
_ID_LIKE = __import__("re").compile(r"^[a-z0-9]+(_[a-z0-9]+)+$")


def _is_author_tag(name: str, authors: set) -> bool:
    if _norm(name) in authors:
        return True
    return bool(_ID_LIKE.match((name or "").strip()))


def plan(con) -> list:
    """找出「有 tags、没 topics、且不是空壳」的条目"""
    DER = ("summary", "key_points", "insights", "topics", "audience", "scores", "seg_summary")
    ph = ",".join("?" * len(DER))
    authors = {_norm(r[0]) for r in con.execute(
        "SELECT DISTINCT author_name FROM item WHERE author_name IS NOT NULL")}
    out = []
    rows = con.execute(
        "SELECT i.uid FROM item i WHERE NOT EXISTS "
        "(SELECT 1 FROM derived d WHERE d.item_uid=i.uid AND d.kind='topics') "
        "AND EXISTS (SELECT 1 FROM tag t WHERE t.item_uid=i.uid) "
        "AND EXISTS (SELECT 1 FROM content_block cb WHERE cb.item_uid=i.uid "
        "            AND cb.kind NOT IN (" + ph + "))", DER).fetchall()
    for (uid,) in rows:
        tags = [r[0] for r in con.execute(
            "SELECT name FROM tag WHERE item_uid=? ORDER BY name", (uid,))]
        keep = [t for t in tags
                if len(t) >= _MIN_LEN and not _is_author_tag(t, authors)]
        if keep:
            out.append({"uid": uid, "tags": tags, "topics": keep})
    return out


def apply(con, dry_run: bool = True) -> dict:
    items = plan(con)
    if not dry_run:
        for it in items:
            con.execute(
                "INSERT INTO derived(item_uid, kind, content) VALUES(?,?,?)",
                (it["uid"], "topics", json.dumps(it["topics"], ensure_ascii=False)))
        con.commit()
    return {"found": len(items), "applied": 0 if dry_run else len(items), "items": items}


def main() -> int:
    import argparse
    from bili_digest.paths import DB
    from bili_digest.schema.core_schema import connect
    ap = argparse.ArgumentParser(description="给有 tags 无 topics 的条目补 topics（默认只读）")
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    con = connect(a.db)
    con.row_factory = __import__("sqlite3").Row
    r = apply(con, dry_run=not a.apply)
    print("  可补 %d 条，已写 %d 条" % (r["found"], r["applied"]))
    for it in r["items"]:
        print("    %s  tags=%s -> topics=%s" % (
            it["uid"].split(":")[-1], ",".join(it["tags"])[:40], ",".join(it["topics"])[:40]))
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
