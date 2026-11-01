#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
cite_channel —— 引用作为检索通道：句级的「按原话找」

为什么需要它（以及为什么它必须很窄）
    现有检索是词级 + 语义级：literal_boost 看查询词是否出现在块里，向量看语义相近。
    但存在第三种查询：「我记得那句话，原话大概是……」—— 这类查询的正确入口不是相似度，
    是【引用本身】。本项目里每条要点/洞察都带 cites.quote（原文片段），
    那是写下来的关联（Bush 的 code space、ZK 的 Verweis 同源），只是从未被检索用过。

    为什么必须窄：literal_boost 已经在做词级重合，这条路若也参与普通查询，
    两者会互相干扰。所以触发条件只认「成句引文」：
      长度 >= 12 字 · 不含疑问词与问号 · 含标点或足够长
    正常问句（短、含疑问词）一律不触发，与现有链路完全隔离。

实测（120 条从 cites 抽的 quote，原样当查询）
    bonus 0.0（纯向量）  top-1 85.0%  top-5 100.0%
    bonus 0.2           top-1 100.0%  top-5 100.0%
    → 收益全在 top-1（+15pt）；top-5 本来就满，没有提升空间。

开关走 weights.toml 的 cite_bonus（默认 0 = 关闭），与其它权重共用 weights.py 的
前值留档 / 指纹 / revert —— 不另造一套开关。
"""

import json
import re

LEN_MIN = 12
LEN_PLAIN = 15
_Q = re.compile(r"[?？]")
_ASK = re.compile(r"怎么|为什么|为啥|如何|哪个|哪里|什么|多少|是不是|有没有|吗")
_PUNCT = re.compile(r"[，。；！,;!]")

_CACHE = {}


def is_quote_like(q: str) -> bool:
    """这句话像不像「引用原文」——窄到只认成句陈述

    排除问句与疑问词，是因为它们走正常检索；一旦这类查询也被加分，
    就等于给「正常查询」加了一个偏置，那正是「修一个坏两个」。
    """
    s = (q or "").strip()
    if len(s) < LEN_MIN:
        return False
    if _Q.search(s) or _ASK.search(s):
        return False
    if _PUNCT.search(s):
        return True
    # 无标点时更严：长度够长 **且** 不像关键词串（空格少）
    return len(s) >= LEN_PLAIN and s.count(" ") <= 1


def index(con) -> dict:
    """(quote -> block_id) 索引；按库状态缓存

    只收【能回查到原文】的引用：quote 必须真的在该块文本里。
    否则这条通道会把读者带到一个对不上的块上 —— 那比不指路更糟。
    """
    try:
        st = con.execute("SELECT COUNT(*), COALESCE(MAX(updated_at),0) FROM item").fetchone()
        key = (id(con), int(st[0]), int(st[1] or 0))
    except Exception:
        key = None
    if key is not None and key in _CACHE:
        return _CACHE[key]
    from bili_digest.quality import fix_cites as fc
    out = {}
    for r in con.execute("SELECT item_uid,content FROM derived "
                         "WHERE kind IN ('key_points','insights')"):
        try:
            arr = json.loads(r[1])
        except Exception:
            continue
        blocks = {b["id"]: (b["text"] or "") for b in con.execute(
            "SELECT id,text FROM content_block WHERE item_uid=?", (r[0],))}
        for it in arr:
            if not isinstance(it, dict):
                continue
            for c in (it.get("cites") or []):
                u, cid = fc._quote_of(c), fc._id_of(c)
                t = blocks.get(cid)
                if u and len(u) >= LEN_MIN and t is not None and u in t:
                    out.setdefault(u.strip(), cid)
    if key is not None:
        _CACHE.clear()
        _CACHE[key] = out
    return out


def lookup(con, query: str):
    """查询里若含某条引文（或本身就是某条引文的一部分），返回它指向的块 id"""
    if not is_quote_like(query):
        return None
    q = query.strip()
    idx = index(con)
    for quote, bid in idx.items():
        if quote in q or (len(q) >= LEN_MIN and q in quote):
            return bid
    return None


def apply(con, hits: list, query: str, bonus: float) -> list:
    """给引用命中的块加分并重排；未命中或未触发时原样返回"""
    if not hits or not bonus:
        return hits
    tgt = lookup(con, query)
    if tgt is None:
        return hits
    out = []
    for h in hits:
        h2 = dict(h)
        h2["_score"] = (h.get("score") or 0) + (bonus if h.get("block_id") == tgt else 0.0)
        out.append(h2)
    out.sort(key=lambda x: -(x.get("_score") or 0))
    for h in out:
        h.pop("_score", None)
    return out
