# -*- coding: utf-8 -*-
"""refute —— 「这条结论错了」的永久判定，检索侧自动降权

为什么是独立表，不复用 task_event（2026-11-11）
    task_event 记【过程状态】：fetch→asr→distill 走到哪一步，
    随流程结束而失去意义。
    refute 记【结论判定】：这条 derived 产物是错的，
    永久有效、影响检索、由人或复核流程作出。
    两者生命周期与消费方都不同 —— 塞进一张表会让「过程日志」和
    「事实裁决」共用一个 type 枚举，最后哪边都不干净。

为什么指向 derived.id，不指向 item_uid
    derived 是 (item_uid, kind) 一条（本库 6066 行 / 868 条 item）。
    「这条视频的 summary 错了」和「它的 key_points 错了」是两件事。
    指到行，才能只压错的那一种产物。

★ 一个必须写清的粒度边界（实测 schema，2026-11-11）
    derived.key_points 的 content 是【一整行 JSON 数组】（实测 8 个要点），
    insights 是数组 of {claim, cites}；sync_derived 用 _render 把整个数组
    渲染成【一个】content_block 块，不是每要点一块。
    所以 refute 最细只能到「这条视频的 key_points 整行」，到不了「第 3 个要点」。
    想精确到要点，得先把 key_points 拆成多块 —— 那是另一个改动，
    本模块不假装做得到。现场信息写进 evidence 自由文本（如「第 3 点…」）。

为什么检索时查表降权，而不是在写块时标 refuted=1
    sync_derived 有幂等保护（migrate_unify_content.py:316）：内容 hash 没变
    就整块跳过。而 refute 一定是【块写完之后】才发生的，于是重跑 sync
    永远不会给已有块补上标记 —— 降权形同虚设。
    再者 content_block 是 derived 的派生视图（同文件 293 行），
    把判定状态写进派生视图，等于又造一个会与真源漂移的第二来源。
    所以：refute 表是唯一真源；检索侧读一次（表极小），即时生效、无需重导。

    ★ 读侧【绝不建表】：所有查询先看 sqlite_master，表不存在就是「还没有
      任何反驳」，返回空集。检索因此保持纯只读，不会替调用方写库或 commit。

降权不是删除
    删掉被判错的块会让「它曾被判定为错」这件事消失，
    下次重提炼又会把它原样写回来。压后但保留，才留得住这条判定。
"""

from __future__ import annotations

import argparse
import sqlite3

from bili_digest.schema.core_schema import now_sec

_DDL = """
CREATE TABLE IF NOT EXISTS refute (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    derived_id  INTEGER NOT NULL,
    reason      TEXT NOT NULL,
    evidence    TEXT,
    created_at  INTEGER NOT NULL,
    "by"        TEXT NOT NULL DEFAULT 'human'
)
"""
_IDX = [
    "CREATE INDEX IF NOT EXISTS idx_refute_derived ON refute(derived_id)",
]


def _table_exists(con: sqlite3.Connection) -> bool:
    return con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='refute'"
    ).fetchone() is not None


def ensure(con: sqlite3.Connection) -> None:
    """建表 + 索引（幂等）。只被 record() 调用 —— 写侧才允许建表。

    ★ 不 commit：由 record() 在 INSERT 之后统一提交，
      免得检索/查询路径替调用方结束一个它还不想结束的事务。
      每个写入口都自己调，不依赖外部记得调 —— core_schema.py:311 记过
      「ensure_page_table 全项目 0 个调用点」这一事实要求每个写入口都自行调用。
    """
    if _table_exists(con):
        return
    con.execute(_DDL)
    for q in _IDX:
        con.execute(q)


def record(con: sqlite3.Connection, derived_id: int, reason: str,
           evidence: str | None = None, by: str = "human") -> int:
    """记一条反驳判定。只追加，永不 UPDATE / DELETE。

    derived_id 必须真的存在 —— 指向幽灵行等于「判了但什么都没压住」，
    宁可当场抛，也不要静默留一条无效记录（与 task_event 的枚举越界即抛同理）。
    同一 derived_id 允许多条：不同时间、不同理由的判定都该留着。
    """
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("refute.reason 不能为空 —— 判定必须写明为什么")
    ensure(con)
    if con.execute("SELECT 1 FROM derived WHERE id=?", (derived_id,)).fetchone() is None:
        raise ValueError("derived_id=%r 不存在于 derived 表" % (derived_id,))
    cur = con.execute(
        'INSERT INTO refute(derived_id, reason, evidence, created_at, "by") '
        "VALUES(?,?,?,?,?)",
        (derived_id, reason, evidence, now_sec(), by))
    con.commit()
    return int(cur.lastrowid)


def refuted_pairs(con: sqlite3.Connection) -> set[tuple[str, str]]:
    """检索侧用：{(item_uid, kind)} —— 哪些提炼产物被判过错。

    用 derived_id JOIN 回 (item_uid, kind)：content_block 只认这两个字段，
    不认 derived.id（它是 sync_derived 渲染出来的派生块，IMPORT_DERIVED
    里 derived.kind 与 content_block.kind 同名）。
    表不存在 = 没有任何反驳 = 空集，这是语义正确，不是静默吞异常。
    """
    if not _table_exists(con):
        return set()
    return {
        (r[0], r[1]) for r in con.execute(
            "SELECT DISTINCT d.item_uid, d.kind FROM refute r "
            "JOIN derived d ON d.id = r.derived_id")
    }


def for_derived(con: sqlite3.Connection, derived_id: int) -> list[dict]:
    """某条 derived 的全部反驳记录（按时间序）。"""
    if not _table_exists(con):
        return []
    rows = con.execute(
        'SELECT id, derived_id, reason, evidence, created_at, "by" '
        "FROM refute WHERE derived_id=? ORDER BY id", (derived_id,)).fetchall()
    return [dict(r) for r in rows]


def all_records(con: sqlite3.Connection) -> list[dict]:
    if not _table_exists(con):
        return []
    rows = con.execute(
        'SELECT r.id, r.derived_id, d.item_uid, d.kind, r.reason, '
        'r.evidence, r.created_at, r."by" '
        "FROM refute r LEFT JOIN derived d ON d.id = r.derived_id "
        "ORDER BY r.id").fetchall()
    return [dict(r) for r in rows]


def report(con: sqlite3.Connection) -> int:
    recs = all_records(con)
    print("refute 判定 %d 条" % len(recs))
    for r in recs:
        print("  #%d  derived=%s  %s/%s  by=%s" % (
            r["id"], r["derived_id"], r["item_uid"], r["kind"], r["by"]))
        print("      reason: %s" % r["reason"])
        if r["evidence"]:
            print("      evidence: %s" % r["evidence"])
    print("检索降权命中 %d 个 (item_uid, kind) 组合" % len(refuted_pairs(con)))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="结论反驳记录（检索侧自动降权）")
    ap.add_argument("--db", default=None)
    ap.add_argument("--add", type=int, metavar="DERIVED_ID",
                    help="记一条反驳判定（写入；仅此动作会建表/写库）")
    ap.add_argument("--reason", default="", help="为什么判定它错了（必填）")
    ap.add_argument("--evidence", default=None, help="现场信息，自由文本")
    ap.add_argument("--by", default="human")
    a = ap.parse_args()

    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB
    con = connect(a.db or str(DB))
    try:
        if a.add is not None:
            rid = record(con, a.add, a.reason, a.evidence, a.by)
            print("已记录 refute #%d -> derived_id=%s" % (rid, a.add))
            return 0
        return report(con)
    finally:
        con.close()


if __name__ == "__main__":
    raise SystemExit(main())
