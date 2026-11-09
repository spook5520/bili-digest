# -*- coding: utf-8 -*-
"""item 级阶段轨迹 —— 每条内容卡在哪一步，可查

为什么要有这一层（2026-11-10）
    在此之前，「进度」只有两种记录，都不回答「这条走到哪了」：

      job_log      按一次 run 记「这趟 batch_refine 跑了、done 403 条」
                   —— run 级，不是 item 级
      budget 租约  只是锁，不是状态机

    实测踩到的形状（batch_refine.py:193 的注释）：

      done 记了 403 条、failed 记 0 条，而库里 538 条空壳一条没少

    「403 条已完成」是假的 —— 而没有任何一张表能让人回答
    「那 403 条各自停在哪一步、为什么没进库」。

设计
    身份复用 item.uid，不新造编号。
    一条 item 一阶段一行，只追加不更新 —— 阶段轨迹的价值在【时序】，
    原地更新会让「它曾经失败过一次、后来成功了」这件事消失。
    表与 job_log 并存：job_log 管 run，task_event 管 item，各一层。

阶段
    fetch     抓详情/字幕/弹幕/评论
    asr       本地转写（没字幕时）
    distill   LLM 提炼
    index     进全文/向量索引
    publish   落成 vault 笔记

类型
    claimed   开始做这一步
    completed 这一步做成了
    failed    这一步失败（下一轮会再试）
    rejected  这一步被规则拒绝（重试也不会变好，如字幕错配）
    aborted   调用方中途放弃（不记失败，也不记成功）
"""

from __future__ import annotations

import sqlite3

STAGES = ("fetch", "asr", "distill", "index", "publish")
TYPES = ("claimed", "completed", "failed", "rejected", "aborted")

_DDL = """
CREATE TABLE IF NOT EXISTS task_event (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    item_uid  TEXT NOT NULL,
    stage     TEXT NOT NULL,
    type      TEXT NOT NULL,
    ts        INTEGER NOT NULL,
    detail    TEXT
)
"""
_IDX = [
    "CREATE INDEX IF NOT EXISTS idx_task_event_uid ON task_event(item_uid, ts)",
    "CREATE INDEX IF NOT EXISTS idx_task_event_stage ON task_event(stage, type, ts)",
]


def ensure(con: sqlite3.Connection) -> None:
    """建表（幂等）。不写在 core_schema 的 CREATE 大串里 —— 那是历史包袱，
    这里走各自的 ensure，加表不必动那个巨型 DDL。"""
    con.execute(_DDL)
    for q in _IDX:
        con.execute(q)
    con.commit()


def record(con: sqlite3.Connection, item_uid: str, stage: str, type: str,
           detail: str | None = None, ts: int | None = None,
           commit: bool = True) -> None:
    """记一条阶段事件。stage/type 不在枚举里就抛 —— 静默接受拼写错误，
    等于让 analytics 永远少一档却看不出来。"""
    if stage not in STAGES:
        raise ValueError("未知 stage：%r（可选 %s）" % (stage, "/".join(STAGES)))
    if type not in TYPES:
        raise ValueError("未知 type：%r（可选 %s）" % (type, "/".join(TYPES)))
    if ts is None:
        from bili_digest.retrieve.temporal import now_sec as _now
        ts = int(_now())
    ensure(con)
    con.execute(
        "INSERT INTO task_event(item_uid, stage, type, ts, detail) VALUES(?,?,?,?,?)",
        (item_uid, stage, type, int(ts), detail))
    if commit:
        con.commit()


def latest(con: sqlite3.Connection, item_uid: str) -> dict | None:
    """这条 item 最后一个阶段事件 —— 「它现在停在哪」。"""
    try:
        row = con.execute(
            "SELECT stage, type, ts, detail FROM task_event "
            "WHERE item_uid=? ORDER BY ts DESC, id DESC LIMIT 1",
            (item_uid,)).fetchone()
    except sqlite3.OperationalError:
        return None
    if not row:
        return None
    return {"stage": row[0], "type": row[1], "ts": row[2], "detail": row[3]}


def _table_exists(con: sqlite3.Connection) -> bool:
    try:
        return con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_event'"
        ).fetchone() is not None
    except sqlite3.OperationalError:
        return False


def stuck_by_stage(con: sqlite3.Connection, only_empty: bool = True) -> dict:
    """按「最后停在哪个阶段」给条目分桶 —— analytics 反推的核心查询。

    only_empty=True 时只统计「当前仍是空壳」的条目。

    口径（2026-11-10 实测，全库 1296 条共五种，别混用）：

        完全无块                     92
        无 subtitle/comment/danmaku 104   ← 本函数用的这个
        无任何 derived              428   （「待提炼」，不是空壳）
        无 summary                  428
        无 subtitle                 261

    「722 空壳」是 rot.py 注释里的历史数（当时库 1269 条），已过期 ——
    那个数出自另一次统计上下文，按现在的库复现不出来，不该再引用。

    为什么取 104 而不是 92：只有 meta 块（标题/时长/封面）的条目，
    读者点开同样拿不到任何内容，和「完全无块」一样是空壳。

    返回 {"<stage>/<type>": [item_uid, ...]}，外加特殊桶：
      "no_event"  —— 从未被记录过任何阶段事件（最可能是没跑过）
      "in_library"—— 仅 only_empty=False 时出现：已有可读内容块，已落成、不算空壳
    """
    if not _table_exists(con):
        return {"no_event": []}
    if only_empty:
        rows = con.execute("""
            SELECT i.uid FROM item i
            WHERE NOT EXISTS (SELECT 1 FROM content_block b
                              WHERE b.item_uid = i.uid
                                AND b.kind IN ('subtitle','comment','danmaku'))
        """).fetchall()
    else:
        rows = con.execute("SELECT uid FROM item").fetchall()
    out: dict = {}
    for (uid,) in rows:
        if not only_empty and _has_readable_blocks(con, uid):
            key = "in_library"
        else:
            ev = latest(con, uid)
            key = "%s/%s" % (ev["stage"], ev["type"]) if ev else "no_event"
        out.setdefault(key, []).append(uid)
    return out


def _has_readable_blocks(con: sqlite3.Connection, uid: str) -> bool:
    """条目是否有可读内容块（subtitle/comment/danmaku）；有即不算空壳。"""
    return con.execute(
        "SELECT 1 FROM content_block b WHERE b.item_uid=? "
        "AND b.kind IN ('subtitle','comment','danmaku') LIMIT 1", (uid,)
    ).fetchone() is not None


def report(con: sqlite3.Connection) -> int:
    """CLI：把空壳按卡住的阶段分桶打印。返回 0。"""
    import sys
    if sys.platform == "win32":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    ensure(con)
    buckets = stuck_by_stage(con, only_empty=True)
    total = sum(len(v) for v in buckets.values())
    print("空壳 %d 条，按最后阶段分桶：" % total)
    for k in sorted(buckets, key=lambda x: -len(buckets[x])):
        v = buckets[k]
        print("  %-22s %4d" % (k, len(v)))
        for uid in v[:3]:
            print("      " + uid)
        if len(v) > 3:
            print("      … 另 %d 条" % (len(v) - 3))
    return 0


def main() -> int:
    import argparse
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB
    ap = argparse.ArgumentParser(description="空壳按卡住的阶段分桶")
    ap.add_argument("--db", default=str(DB))
    a = ap.parse_args()
    con = connect(a.db)
    try:
        return report(con)
    finally:
        con.close()


if __name__ == "__main__":
    raise SystemExit(main())
