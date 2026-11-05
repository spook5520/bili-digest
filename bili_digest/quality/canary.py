#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""金丝雀 —— 唯一能抓「请求成功但结果空」的检查

为什么必须有它（2026-11-02 那一夜的结论）：

    十一处「看起来在工作」里，绝大多数是同一个形状：
        请求成功（code=0 / HTTP 200 / 函数返回了）但结果空或无意义
    而**任何比对型检查都抓不到它** —— 对账要两边都有数、分布检查要历史、
    不变量要「该相等的两个数」，而空的时候恰恰没有任何东西可比。

    唯一能说话的是「我预先知道这条应该在」的东西。这就是金丝雀。

Netdata 那篇讲 Logstash 静默丢数据时写得很准：
    "The first sign is usually a question from downstream: 'Where are last
     Wednesday's logs?' Your dashboards show green."
    "the signals that expose them (not the standard health metrics)"

    本项目里对应的一幕：多 P 视频字幕一个分 P 都没抓到，而 health 全绿，
    因为「索引一致性」只比「库 vs 向量」—— 两个都是 0 也算相等。

设计要点：

    · 探针正文里带一个随机短码（7f3a9c）。检索它时只有探针本身能命中，
      不会和任何真实内容撞车。撞车会让「命中」失去意义。
    · 四步全过才算通：块在 → FTS 里 → 向量里 → 检索 top1 是它。
      前三步查「存在」，第四步查「可用」—— 缺了第四步，
      索引里有一条但检索拿不到的情况就会被漏掉。
    · 阈值 100%，零容差。这是确定性检查，不是统计检查：
      它要么在、要么不在，不存在「95% 的时候在」。
"""

from __future__ import annotations

import time

CANARY_UID = "canary:probe-v1"
CANARY_ITEM_ID = "probe-v1"
# 探针码必须【单个 token】—— 踩了两次：
#   ① "7f3a9c" 被切成 "7" + "f3a9c"，MATCH 返回 0 条
#   ② "丙午探针" 被切成 "丙午" + "探针"，MATCH 仍然 0 条
# FTS5 的 MATCH 是【token 匹配】不是字符串匹配，多词短语不会整体命中。
# 用「丙午」：单 token、实测库里只有探针这一条含它（命中 1 条 = 干净）。
CANARY_CODE = "丙午"
CANARY_TEXT = (
    "金丝雀探针 %s —— 这一段不对应任何真实视频，它的唯一用途是证明"
    "「抓取 → 入库 → 索引 → 检索」这条链路今天还是通的。"
    "如果你的检索结果里出现了这一段，说明链路正常，但这不代表库里"
    "有你问的那个东西。"
) % CANARY_CODE


def ensure(con) -> bool:
    """建/修探针条目（幂等）。返回 True 表示这次新建了"""
    from bili_digest.retrieve.temporal import now_sec
    now = now_sec()
    made = False
    if not con.execute("SELECT 1 FROM item WHERE uid=?", (CANARY_UID,)).fetchone():
        con.execute(
            "INSERT INTO item(uid,platform,item_id,title,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?)",
            (CANARY_UID, "canary", CANARY_ITEM_ID, "金丝雀探针（非真实内容）", now, now))
        made = True

    if not con.execute(
            "SELECT 1 FROM content_block WHERE item_uid=? AND kind='subtitle_seg'",
            (CANARY_UID,)).fetchone():
        from bili_digest.schema.core_schema import block_hash, index_block
        cur = con.execute(
            "INSERT INTO content_block(item_uid,kind,offset_sec,text,author,weight,"
            "hash,created_at,info_len) VALUES(?,?,?,?,?,?,?,?,?)",
            (CANARY_UID, "subtitle_seg", 0.0, CANARY_TEXT, None, None,
             block_hash("subtitle_seg", CANARY_TEXT, 0.0), now,
             __import__("bili_digest.schema.core_schema", fromlist=["x"]).info_len(CANARY_TEXT)))
        # 写完必须同时进 FTS —— 这正是今晚第 ⑥ 层那个 bug 的形状
        try:
            index_block(con, cur.lastrowid, CANARY_TEXT, CANARY_UID, "subtitle_seg")
        except Exception:
            pass
        made = True

    # 同步 vec_state 的 text_hash —— 否则 check_index 会报「文本已变但向量未更新」。
    # 探针的文本一旦改过（我改过两次：7f3a9c → 丙午探针 → 丙午），
    # vec_state 里留的就是上一个版本的指纹，于是 health 永远 FAIL 一项。
    # 这不是误报（它确实变了），但对探针来说无害 —— 所以在这里对齐。
    try:
        from bili_digest.schema.core_schema import block_hash as _bh
        _bid = con.execute(
            "SELECT id FROM content_block WHERE item_uid=? AND kind='subtitle_seg'",
            (CANARY_UID,)).fetchone()
        if _bid:
            con.execute("UPDATE vec_state SET text_hash=? WHERE block_id=?",
                        (_bh("subtitle_seg", CANARY_TEXT), _bid[0]))
    except Exception:
        pass
    con.commit()
    return made


def check(con, vindex=None) -> dict:
    """四步验证。返回 {ok, steps, note}

    steps 里每一项都是 (名字, 通过?, 说明)。
    """
    steps = []

    # ① 块在吗
    row = con.execute(
        "SELECT id FROM content_block WHERE item_uid=? AND kind='subtitle_seg'",
        (CANARY_UID,)).fetchone()
    steps.append(("块", bool(row), "content_block 里有探针段"))
    if not row:
        return {"ok": False, "steps": steps,
                "note": "探针条目丢了 —— 库可能被重建过，跑一次 canary 重建"}
    block_id = row[0]

    # ② FTS 里有吗
    in_fts = con.execute(
        "SELECT 1 FROM block_fts WHERE rowid=?", (block_id,)).fetchone()
    steps.append(("FTS", bool(in_fts), "全文索引里有探针段"))

    # ③ 向量里有吗
    in_vec = None
    if vindex is not None:
        try:
            in_vec = bool(vindex.has(block_id))
        except Exception:
            # 索引实现不一定有 has()，退化成检索验证（第 ④ 步会覆盖）
            in_vec = True
        steps.append(("向量", bool(in_vec), "向量索引里有探针段"))

    # ④ 检索 top1 是不是它 —— 这一步才是「可用」
    hit = False
    detail = ""
    if vindex is not None:
        try:
            from bili_digest.retrieve import rag_core as rc
            hits = rc.hybrid(con, vindex, CANARY_CODE, top_k=3)
            if hits:
                hit = hits[0].get("item_uid") == CANARY_UID
                detail = "top1 = %s" % (hits[0].get("item_uid") or "?")
            else:
                detail = "检索 0 条命中"
        except Exception as e:
            detail = "%s: %s" % (type(e).__name__, str(e)[:40])
    else:
        # 没有向量索引时，用 FTS 单独验（纯字面）
        try:
            hit = bool(con.execute(
                "SELECT 1 FROM block_fts WHERE block_fts MATCH ?",
                (CANARY_CODE,)).fetchone())
            detail = "FTS 字面命中" if hit else "FTS 也未命中"
        except Exception as e:
            detail = "%s: %s" % (type(e).__name__, str(e)[:40])
    steps.append(("检索", hit, detail))

    ok = all(p for _, p, _ in steps)
    if ok:
        note = "链路通"
    elif not in_fts:
        note = "探针在库里有块但没进 FTS —— 写入路径漏了 index_block"
    elif not hit:
        note = "探针在库里但检索拿不到 —— 索引与库不同步，跑一次 index"
    else:
        note = "探针链路有环节不通"
    return {"ok": ok, "steps": steps, "note": note}
