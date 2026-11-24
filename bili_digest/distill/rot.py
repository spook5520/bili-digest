# -*- coding: utf-8 -*-
"""
rot —— 知识腐烂检查：哪些「结论」已经被后来的资料追上甚至推翻

依据（知乎《个人知识库为什么总会腐烂》）
    它列的五个维护动作里，本项目缺最后一条：
      • 给旧资料写可靠摘要    → derive 做了
      • 把同主题内容连起来    → graph 做了
      • 发现矛盾              → 只做了两小片，都不覆盖「语义矛盾」：
                                  (a) 实体级（faithfulness.entities/materials，
                                      被 gate.py:102 用）—— 判「提炼里的数字/
                                      名词出没出现过」，是存在性不是蕴含；
                                  (b) 数值级（faithfulness.main() 里那节
                                      Consistency，faithfulness.py:206-251）——
                                      只比 summary vs key_points 的【版本号】
                                      与【时长】，且注释自己写着「语义矛盾
                                      需要理解，不在这一层」。
                                  两者都只在 CLI 里跑，不进任何生产流程
                                  （audit.py:185 把它列为「没接」的典型）。
      • 把零散结论沉淀成专题页 → 没做
      • **把旧判断用新资料校正 → 完全没做**
    「采集越来越快，维护越来越慢」—— 这正是本项目的样子。早期快照（2026-11-01，
    库 1269 条）实测约 722 个空壳、91% 无弹幕，但当时口径未注明，且在当前库
    （1296 条）按任何现行口径都复现不出（按「无可读内容块」口径仅 104 个空壳）。
    当前活数见 `python -m bili_digest.quality.task_event`，勿把 722 当实测值。

做什么
    找出「旧结论 + 后来有同主题新资料」的组合，提示该复核了。
    不去自动改结论 —— 判断「新资料是否推翻了旧判断」需要语义理解，
    自动做会制造新的腐烂。这里只做【发现】，把该看的地方指出来。

判据
    一条 conclusion 的时间 T0，与它主题词下【比它新】的条目数 N：
      N >= 2 且 距今天数 >= STALE_DAYS → 提示复核
    主题用 derived.topics 的关键词交集，不用向量（避免又一次「相似度不可分」）。
"""

import os as _os
import sys as _sys

ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
from bili_digest import paths  # noqa: E402,F401

import datetime as _dt
import json as _json

STALE_DAYS = 90          # 结论多久没复核算「该看了」
MIN_NEWER = 2            # 同主题后来至少有几条新资料才值得提示


def _topics_of(con, uid: str) -> set:
    row = con.execute(
        "SELECT content FROM derived WHERE item_uid = ? AND kind = 'topics'",
        (uid,)).fetchone()
    if not row:
        return set()
    try:
        return {str(t).strip() for t in _json.loads(str(row[0])) if str(t).strip()}
    except Exception:
        return set()


def _ts(row) -> int:
    """item 表里 published_at / saved_at 都是 unix 秒"""
    for k in ("published_at", "saved_at"):
        try:
            v = row[k]
        except Exception:
            v = None
        if v:
            return int(v)
    return 0


def stale_conclusions(con, days: int = STALE_DAYS, min_newer: int = MIN_NEWER) -> list:
    """返回 [{uid, conclusion, made_at, newer, newer_uids, topics}]

    conclusion 来自 annotation 表（kind='conclusion' 或 'note'）。
    """
    import time as _t
    now = int(_t.time())
    cutoff = now - days * 86400

    # 所有条目的主题与时间，供「后来有没有新资料」判断
    items = con.execute(
        "SELECT i.uid, i.published_at, i.saved_at, i.title FROM item i").fetchall()
    stamp = {}
    title = {}
    for it in items:
        uid = it["uid"] if hasattr(it, "keys") else it[0]
        stamp[uid] = _ts(it)
        try:
            title[uid] = str(it["title"] or "")
        except Exception:
            title[uid] = ""
    topics = {u: _topics_of(con, u) for u in stamp}

    out = []
    rows = con.execute(
        "SELECT item_uid, kind, text, created_at FROM annotation "
        "WHERE kind IN ('conclusion','note')").fetchall()
    for r in rows:
        uid = r["item_uid"]
        made = 0
        try:
            made = int(r["created_at"] or 0)
        except Exception:
            made = 0
        if not made:
            made = stamp.get(uid, 0)      # 没有自己的时间就用条目时间
        if made >= cutoff:
            continue                       # 还新，不用复核
        mine = topics.get(uid) or set()
        if not mine:
            continue
        newer = [u for u in stamp
                 if u != uid and stamp[u] > made and (topics.get(u) or set()) & mine]
        if len(newer) >= min_newer:
            out.append({
                "uid": uid,
                "title": title.get(uid, "")[:40],
                "conclusion": str(r["text"] or "")[:80],
                "made_at": made,
                "newer": len(newer),
                "newer_uids": newer[:5],
                "topics": sorted(mine)[:4],
            })
    out.sort(key=lambda x: -x["newer"])
    return out


def summary(con, days: int = STALE_DAYS) -> dict:
    rows = stale_conclusions(con, days)
    tot = con.execute(
        "SELECT COUNT(*) FROM annotation WHERE kind IN ('conclusion','note')").fetchone()[0]
    return {
        "annotations": tot,
        "need_review": len(rows),
        "rows": rows,
        "note": ("%d 条批注里 %d 条该复核 —— 它们之后出现了同主题的新资料。"
                 % (tot, len(rows))) if tot else "库里还没有批注",
    }


def main() -> int:
    import argparse
    from bili_digest import paths as _p
    _p.enable_utf8_stdout()
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB
    ap = argparse.ArgumentParser(description="知识腐烂检查：哪些结论该用新资料复核")
    ap.add_argument("--days", type=int, default=STALE_DAYS)
    ap.add_argument("--min-newer", type=int, default=MIN_NEWER)
    a = ap.parse_args()
    con = connect(DB)
    con.row_factory = __import__("sqlite3").Row
    try:
        rows = stale_conclusions(con, a.days, a.min_newer)
        if not rows:
            print("  没有需要复核的结论（%d 天内）" % a.days)
            return
        print("  该复核的 %d 条：" % len(rows))
        for r in rows[:12]:
            print("    %-14s 之后有 %d 条同主题新资料  《%s》" % (
                r["uid"].split(":")[-1], r["newer"], r["title"]))
            print("        结论: %s" % r["conclusion"])
            print("        主题: %s" % " / ".join(r["topics"]))
    finally:
        con.close()


if __name__ == "__main__":
    main()
