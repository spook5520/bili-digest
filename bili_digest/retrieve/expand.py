# -*- coding: utf-8 -*-
"""
expand —— 把一条命中展开成它的上下文（粗索引 → 细证据）

依据（arXiv 2608.23011, DAGC）
    "coarse representations can often suffice for locating relevant temporal
     regions, while fine-grained evidence remains important for downstream reasoning."
    "decouples a query-independent coarse retrieval index from the original
     fine-grained evidence space ... preserving mappings to the original temporal units"
    "Retrieved coarse regions are subsequently expanded back to the original chunk
     granularity for fine-grained evidence refinement."

    它做的是「粗索引定位 → 展开回细粒度」。本项目有前者（块级检索 + offset_sec），
    但没有后者：命中一个块后，看不到它前后在讲什么。

为什么用【时间】而不是 rowid 展开
    块是按导入顺序写的，rowid 相邻不代表内容相邻（同一视频的块可能分散，
    不同视频的块也可能交错）。而 offset_sec 是视频内的时间戳 ——
    按它排序才是「前后在讲什么」。
    实测：content_block 里同一个 item 的 subtitle_seg 按 offset_sec 有序，
    但全表 rowid 顺序不等于 (item_uid, offset_sec) 顺序。

边界
    · 只对【有时间戳的块】有效（subtitle_seg / subtitle / danmaku）。
      meta / summary 这类没有 offset_sec 的块，退回按 rowid 取同条目的相邻块。
    · 不跨条目展开 —— 上下文是视频内部的，跨条目就变成「相关推荐」了，那是另一件事。
"""

import os as _os
import sys as _sys

ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
from bili_digest import paths  # noqa: E402,F401


# 派生块：整条提炼的产物，每个条目一般只有一份，没有「前后文」可言
DERIVED_KINDS = {"summary", "key_points", "insights", "topics", "audience", "scores"}


def around(con, block_id: int, n: int = 2) -> dict:
    """取某个块前后各 n 块（同一 item、按 offset_sec 排序）

    返回 {uid, anchor, blocks:[{id, kind, offset_sec, text, is_anchor}]}

    ★ 派生块（summary / key_points / insights / topics …）不展开：
      它们是整条视频的提炼产物，一个条目通常只有一份，「前后文」是空的。
      实测：命中的 evidence 常常就是 insights 块，硬展开只会得到它自己。
      这种情况直接告诉调用方「这是整条提炼，不是时间轴上的一个点」。
    """
    row = con.execute(
        "SELECT id, item_uid, kind, offset_sec, text FROM content_block WHERE id = ?",
        (block_id,)).fetchone()
    if not row:
        return {"error": "块不存在", "block_id": block_id}
    uid = row[1]
    kind = row[2]
    off = row[3]
    if kind in DERIVED_KINDS:
        title = con.execute("SELECT title FROM item WHERE uid = ?", (uid,)).fetchone()
        return {"uid": uid, "title": (title[0] if title else ""),
                "anchor_id": block_id, "blocks": [],
                "note": ("这是【整条提炼】（kind=%s），不是时间轴上的一个点，"
                         "没有前后文可展开。要看内容本身请读这条派生块。" % kind)}

    if off is None:
        # 没有时间戳：按 rowid 取【同 kind】的相邻块。
        # 第一版不限 kind，结果 subtitle_seg 的上下文里混进 comment 和 danmaku，
        # 读起来是一堆互不相干的句子 —— 上下文本该是同一个来源的连续内容。
        rows = con.execute(
            "SELECT id, item_uid, kind, offset_sec, text FROM content_block "
            "WHERE item_uid = ? AND kind = ? ORDER BY id LIMIT ? OFFSET ?",
            (uid, kind, n * 2 + 1, max(0, _pos(con, uid, kind, block_id) - n))).fetchall()
        if not rows:
            # 同 kind 只有它自己时退回不限 kind（至少给点上下文）
            rows = con.execute(
                "SELECT id, item_uid, kind, offset_sec, text FROM content_block "
                "WHERE item_uid = ? ORDER BY id LIMIT ? OFFSET ?",
                (uid, n * 2 + 1, max(0, _rank(con, uid, block_id) - n))).fetchall()
    else:
        # 按时间取前后：先取 offset <= 当前 的最后 n+1 条，再取 > 当前 的 n 条
        before = con.execute(
            "SELECT id, item_uid, kind, offset_sec, text FROM content_block "
            "WHERE item_uid = ? AND kind = ? AND offset_sec IS NOT NULL "
            "AND offset_sec <= ? ORDER BY offset_sec DESC LIMIT ?",
            (uid, kind, off, n + 1)).fetchall()
        after = con.execute(
            "SELECT id, item_uid, kind, offset_sec, text FROM content_block "
            "WHERE item_uid = ? AND kind = ? AND offset_sec IS NOT NULL "
            "AND offset_sec > ? ORDER BY offset_sec ASC LIMIT ?",
            (uid, kind, off, n)).fetchall()
        rows = list(reversed(before)) + list(after)

    out = []
    for r in rows:
        out.append({
            "id": r[0], "kind": r[2], "offset_sec": r[3],
            "text": str(r[4] or ""), "is_anchor": r[0] == block_id,
        })
    title = con.execute("SELECT title FROM item WHERE uid = ?", (uid,)).fetchone()
    return {"uid": uid, "title": (title[0] if title else ""),
            "anchor_id": block_id, "blocks": out,
            "note": "按 offset_sec 取同条目上下文，不跨条目"}


def _pos(con, uid: str, kind: str, block_id: int) -> int:
    """该块在同条目【同 kind】里的序位"""
    r = con.execute(
        "SELECT COUNT(*) FROM content_block WHERE item_uid = ? AND kind = ? AND id <= ?",
        (uid, kind, block_id)).fetchone()
    return int(r[0] or 1) - 1


def _rank(con, uid: str, block_id: int) -> int:
    """该块在同条目里的 rowid 序位（无时间戳时用）"""
    r = con.execute(
        "SELECT COUNT(*) FROM content_block WHERE item_uid = ? AND id <= ?",
        (uid, block_id)).fetchone()
    return int(r[0] or 1) - 1


def context_of_hit(con, hit: dict, n: int = 2) -> dict:
    """从 retrieve 的一条结果展开 —— 用它的 evidence 块"""
    ev = hit.get("evidence") or {}
    bid = ev.get("id")
    if bid is None:
        # evidence 里可能只带 text 没带 id，退而在该条目里找同样的文本
        uid = hit.get("item_uid")
        txt = str(ev.get("text") or "")[:80]
        row = con.execute(
            "SELECT id FROM content_block WHERE item_uid = ? AND substr(text,1,80) = ? "
            "LIMIT 1", (uid, txt)).fetchone()
        bid = row[0] if row else None
    if bid is None:
        return {"error": "这条结果没带可展开的块"}
    return around(con, int(bid), n)


def render(result: dict) -> list:
    """把 around() 的结果渲染成文本行 —— CLI 与直接跑模块共用这一份

    为什么抽出来：此前 `kb.py expand` 与 `python retrieve/expand.py` 各写一遍，
    而 kb.py 那份遇到 note 就 return，于是 `kb.py expand` 从不显示上下文，
    同一个功能两种行为。note 是附注，不是「跳过」的信号。
    """
    if result.get("error"):
        return ["  %s" % result["error"]]
    lines = ["  《%s》  %s" % ((result.get("title") or "")[:44],
                             (result.get("uid") or "").split(":")[-1])]
    if result.get("note"):
        lines.append("  %s" % result["note"])
    blocks = result.get("blocks") or []
    if blocks:
        lines.append("")
    for b in blocks:
        t = b.get("offset_sec")
        stamp = ("%02d:%02d" % (int(t) // 60, int(t) % 60)
                 if t is not None else "--:--")
        lines.append("  %s [%s] %s" % ("▶" if b.get("is_anchor") else " ",
                                       stamp, str(b.get("text") or "")[:110]))
    return lines


def main() -> int:
    import argparse
    from bili_digest import paths as _p
    _p.enable_utf8_stdout()
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB
    ap = argparse.ArgumentParser(description="展开一个块的上下文（粗索引→细证据）")
    ap.add_argument("block_id", type=int, help="content_block.id")
    ap.add_argument("--n", type=int, default=2, help="前后各取几块（默认 2）")
    a = ap.parse_args()
    con = connect(DB)
    try:
        for line in render(around(con, a.block_id, a.n)):
            print(line)
    finally:
        con.close()


if __name__ == "__main__":
    main()
