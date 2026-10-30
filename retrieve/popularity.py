# -*- coding: utf-8 -*-
"""
popularity —— 用库里已有的热度数据（播放/点赞/弹幕数）排序和筛选

为什么需要：盘家底时发现 item.extras 里躺着这些字段，而【检索完全不看】：
    play / view    366 + 293 + 107 条有
    like            73 条有
    reply_count     73 条有
    danmaku_count  366 条有

于是「哪个视频讲这个讲得最好」只能按语义相似度排 ——
而相似度和「值不值得看」是两件事：一条弹幕讲得再贴切，
也不如一个 50 万播放的完整讲解答得清楚。

设计取舍
    ① 不合并成一个「总分」：三个指标的信息不同 ——
       播放量说明「有多少人觉得值得点开」，
       点赞说明「点开的人里有多少觉得好」，
       弹幕说明「有多少人边看边说」。
       合成一个数会把这些差别抹掉，所以留给调用方自己组合。
    ② 缺值时【不猜】：没有 play 就给 None，而不是填 0 ——
       填 0 会让「没数据」和「播放量真的很低」长得一样。
"""

import os as _os
import sys as _sys

_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)
import paths  # noqa: E402,F401


def stats_of(con, uid: str) -> dict:
    """取一个条目的热度指标（缺值返回 None，不填 0）"""
    import json as _json
    r = con.execute("SELECT extras FROM item WHERE uid = ?", (uid,)).fetchone()
    if not r:
        return {}
    try:
        ex = _json.loads((r[0] if not hasattr(r, "keys") else r["extras"]) or "{}")
    except Exception:
        return {}

    def _int(*names):
        for n in names:
            v = ex.get(n)
            if v is None:
                continue
            if isinstance(v, str) and v.strip().isdigit():
                return int(v)
            if isinstance(v, (int, float)):
                return int(v)
        return None

    return {"play": _int("play", "view"),
            "like": _int("like"),
            "reply": _int("reply_count", "reply"),
            "danmaku": _int("danmaku_count", "danmaku"),
            "tags": ex.get("tags") or None}


def rank(con, uids: list, by: str = "play") -> list:
    """把一批 uid 按热度排 —— 缺值的排在最后（而不是当 0）

    返回 [(uid, value), ...]，value 可能为 None。
    """
    rows = []
    for u in uids:
        s = stats_of(con, u)
        rows.append((u, s.get(by)))
    rows.sort(key=lambda x: (x[1] is None, -(x[1] or 0)))
    return rows


def boosted_score(base: float, stats: dict, weight: float = 0.3) -> float:
    """把热度揉进检索分数 —— 可选，默认不启用

    用 log 而不是线性：播放量是长尾分布（17 到 750 万），
    线性会让头部完全支配排序；log 之后「1 万 vs 10 万」的差别才合理。
    """
    import math
    p = stats.get("play")
    if not p or p <= 0:
        return base
    return base * (1.0 + weight * math.log10(1 + p) / 6.0)


def summary(con, uids: list) -> dict:
    """一批条目的热度概览 —— 回答「这批里哪个最热」"""
    rows = [dict(uid=u, **stats_of(con, u)) for u in uids]
    have = [r for r in rows if r.get("play") is not None]
    out = {"n": len(rows), "n_with_play": len(have)}
    if have:
        have.sort(key=lambda r: -(r["play"] or 0))
        out["top"] = have[:5]
        out["median_play"] = sorted(r["play"] for r in have)[len(have) // 2]
    if len(have) < len(rows):
        out["note"] = ("%d 条没有播放量数据 —— 早先抓的条目没记这些字段，"
                       "缺失不等于播放量为 0")
    return out


def main():
    import argparse
    import paths as _p
    _p.enable_utf8_stdout()
    from core_schema import connect
    from paths import DB
    ap = argparse.ArgumentParser(description="热度：用库里的播放/点赞/弹幕数排序")
    ap.add_argument("uids", nargs="+", help="条目 uid 或 BV 号")
    ap.add_argument("--by", default="play", choices=["play", "like", "reply", "danmaku"])
    a = ap.parse_args()

    con = connect(DB)
    try:
        from paths import bili_uid
        uids = [u if ":" in u else bili_uid(u) for u in a.uids]
        for u, v in rank(con, uids, by=a.by):
            s = stats_of(con, u)
            print("  %-22s %s=%s  播放=%s 点赞=%s 弹幕=%s" % (
                u.split(":")[-1], a.by, v, s.get("play"), s.get("like"),
                s.get("danmaku")))
        print()
        s = summary(con, uids)
        print("  概览:", {k: v for k, v in s.items() if k != "top"})
        if s.get("top"):
            for t in s["top"]:
                print("    最热: %s  播放 %s" % (t["uid"].split(":")[-1], t["play"]))
    finally:
        con.close()


if __name__ == "__main__":
    main()