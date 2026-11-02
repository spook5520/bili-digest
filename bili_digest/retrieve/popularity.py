# -*- coding: utf-8 -*-
"""
popularity —— 用库里已有的热度数据（播放/点赞/弹幕数）排序和筛选

为什么需要：盘家底时发现 item.extras 里躺着这些字段，而【检索完全不看】。
当时的覆盖（补抓之前，留作背景）：
    play / view    366 + 293 + 107 条有
    like            73 条有
    reply_count     73 条有
    danmaku_count  366 条有
现覆盖（1271 条实测）：play 1271 · danmaku 1189 · reply 96 · like 62。
play 已是全量，所以它适合当默认排序键；like / reply 仍只有个位数百分比，
按它们排出来的「top」实际是「有该项数据的那几十条里的 top」。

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

from bili_digest import paths  # noqa: E402,F401


def _parse_extras(raw) -> dict:
    """从一段 extras JSON 取热度指标（缺值给 None，不填 0）

    抽成独立函数是为了让 top() 能复用：top 要扫全库，若逐条走 stats_of
    会打 1271 次 SQL；改成一次取回 extras、本地解析，只打一次。
    """
    import json as _json
    try:
        ex = _json.loads(raw or "{}")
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

    # 不再返回 tags —— 它是死字段。
    #
    #   实测：1288 条里只有 39 条（3%）的 extras 写过 tags，
    #   而这里写成 ex.get("tags") or None → 97% 的返回是 null。
    #
    #   关键区别：play/like/reply/danmaku 的 None 表示「没这项数据」（数值语义清楚），
    #   而 tags 的 None 会被读成「这条没有标签」，实际是「没抓过标签」——
    #   同一个 null 表达了两种意思，调用方分不出来。
    #
    #   补抓要 1288 次 B站请求，不值得；留着 null 只会误导。去掉。
    return {"play": _int("play", "view"),
            "like": _int("like"),
            "reply": _int("reply_count", "reply"),
            "danmaku": _int("danmaku_count", "danmaku")}


def stats_of(con, uid: str) -> dict:
    """取一个条目的热度指标（缺值返回 None，不填 0）"""
    r = con.execute("SELECT extras FROM item WHERE uid = ?", (uid,)).fetchone()
    if not r:
        return {}
    return _parse_extras(r[0] if not hasattr(r, "keys") else r["extras"])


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


def top(con, by: str = "play", n: int = 20) -> list:
    """全库按热度排前 n —— 回答「哪些视频值得看」

    与 rank 的分工：
      rank  在【给定的这批 uid】里排 —— 跟着搜索结果走
      top   在【整个库】里排       —— 独立提问「家底里哪些值得看」

    数据源是同一份 item.extras，只是形态不同，所以共用 _parse_extras。

    缺值一律排最后、不参与比较 —— 与 rank 同一条规矩：
    没有播放量不等于播放量为 0（填 0 会让「没数据」和「真的很低」长得一样）。

    实测覆盖（1271 条）：play 1271 · danmaku 1189 · reply 96 · like 62。
    play 是全的，适合当默认排序键；like/reply 只覆盖个位数百分比，
    按它们排出来的「top」实际是「有该项数据的那几十条里的 top」。
    """
    rows = con.execute("SELECT uid, title, extras FROM item").fetchall()
    out = []
    for r in rows:
        out.append({"uid": r[0], "title": r[1] or "", **_parse_extras(r[2])})
    out.sort(key=lambda x: (x.get(by) is None, -(x.get(by) or 0)))
    return out[:n] if n and n > 0 else out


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


def main() -> int:
    import argparse
    from bili_digest import paths as _p
    _p.enable_utf8_stdout()
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB
    ap = argparse.ArgumentParser(description="热度：用库里的播放/点赞/弹幕数排序")
    ap.add_argument("uids", nargs="+", help="条目 uid 或 BV 号")
    ap.add_argument("--by", default="play", choices=["play", "like", "reply", "danmaku"])
    a = ap.parse_args()

    con = connect(DB)
    try:
        from bili_digest.paths import bili_uid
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