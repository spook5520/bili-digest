# -*- coding: utf-8 -*-
"""
trends —— 时间维度的问题：热点、UP 主时间线、沉寂、首发

为什么需要（用户提的三类问题，加我判断该补的）

用户提的：
  · 「这个是什么热点，最近都在讲这件事情」
      → 需要【时间窗口 + 多来源聚合】，单看一条检索结果答不了
  · 「这个 up 主，从几月几号之后的视频全部总结」
      → 需要【按作者 + 时间范围】筛，再交给合成
  · 「你不告诉我时间」
      → 检索结果此前【不带发布时间】（数据一直在，只是没取出来）

我判断还该有的：
  · 沉寂检测 —— 「这个话题多久没人提了」（热点的反面）
  · 首发 —— 「谁最早讲的」

共同点：它们都不是「找一条」而是「看一批 + 按时间排」。
检索解决前者，本模块解决后者。
"""

import json as _json
import os as _os
import sys as _sys
from collections import Counter, defaultdict

_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)
import paths  # noqa: E402,F401


def _cutoff(days: int) -> int:
    """N 天前，返回【unix 时间戳】

    ★ 库里 item.published_at 存的是 unix 时间戳（实测范围 0 ~ 1792112400），
    不是日期字符串。此前这里返回 "YYYY-MM-DD" 去和它比，
    '1792112400' >= '2026-08-18' 恒假 —— 于是 trends 永远返回 0 条，
    看起来像「最近没有热点」，其实是比较口径错了。

    写这类比较之前先看字段的实际格式，别按名字猜 —— 这一天里我已经栽了两次
    （另一次是 published_at 的显示分支，那个恰好写对了）。
    """
    import datetime as dt
    return int((dt.datetime.now() - dt.timedelta(days=days)).timestamp())


def _fmt_date(ts) -> str:
    """时间戳 → YYYY-MM-DD（库里的 published_at 是时间戳）"""
    import datetime as dt
    try:
        v = int(ts or 0)
        return dt.datetime.fromtimestamp(v).strftime("%Y-%m-%d") if v else "?"
    except Exception:
        return "?"


def _topics_of(r) -> list:
    """从 derived.topics 取主题词列表"""
    try:
        ts = _json.loads(str(r[4] or "[]"))
    except Exception:
        return []
    return [t.strip() for t in ts if isinstance(t, str) and t.strip()]


def trends(con, days: int = 7, min_items: int = 2, limit: int = 15,
           verbose: bool = False) -> list:
    """近 N 天的话题热度：被【多个条目】讲的主题

    判据三件（缺一不可，否则「热点」会退化成「最近更新」）：
      ① 时间窗口内（published_at >= 今天 - days）
      ② 按主题词聚合（derived.topics）
      ③ 至少被 min_items 个【不同条目】讲过

    排序用 (条数, 不同UP数)：只有条数会把「同一 UP 连发」当成热点，
    加上 UP 数才说明是【大家都在讲】。
    """
    since = _cutoff(days)
    rows = con.execute(
        "SELECT i.uid, i.title, i.author_name, i.published_at, d.content "
        "FROM item i JOIN derived d ON d.item_uid = i.uid "
        "WHERE d.kind = 'topics' AND i.published_at >= ?",
        (since,)).fetchall()
    by_topic = defaultdict(list)
    for r in rows:
        for t in _topics_of(r):
            by_topic[t].append(r)
    out = []
    for topic, items in by_topic.items():
        if len(items) < min_items:
            continue
        authors = {str(i[2] or "") for i in items}
        out.append({
            "topic": topic,
            "n_items": len(items),
            "n_authors": len(authors),
            "latest": _fmt_date(max(int(i[3] or 0) for i in items)),
            "earliest": _fmt_date(min(int(i[3] or 0) for i in items)),
            "sample": [(i[1], i[2], i[3]) for i in items[:5]],
        })
    out.sort(key=lambda x: (-x["n_items"], -x["n_authors"]))
    if verbose:
        print("  近 %d 天（>= %s）· %d 个话题达到 %d 条以上" % (
            days, since, len(out), min_items))
    return out[:limit]


def author_timeline(con, author: str, since: str = None, until: str = None,
                    verbose: bool = False) -> dict:
    """某 UP 在时间范围内的视频 —— 供「从某月某号之后全部总结」用

    返回 {author, n, first, last, items, span_days, cadence_days}
    cadence_days = 平均更新间隔，回答「他多久更一次」。
    """
    sql = ("SELECT uid, title, published_at, duration_sec FROM item "
           "WHERE author_name LIKE ?")
    args = ["%" + author + "%"]
    # 对外用 YYYY-MM-DD（人写起来方便），对内转时间戳（库里的实际格式）
    def _ts(day: str, end: bool = False) -> int:
        import datetime as dt
        d = dt.date.fromisoformat(str(day)[:10])
        if end:
            d = d + dt.timedelta(days=1)
        return int(dt.datetime(d.year, d.month, d.day).timestamp()) - (1 if end else 0)
    if since:
        sql += " AND published_at >= ?"
        args.append(_ts(since))
    if until:
        sql += " AND published_at <= ?"
        args.append(_ts(until, end=True))
    sql += " ORDER BY published_at"
    rows = con.execute(sql, args).fetchall()
    if not rows:
        return {"author": author, "n": 0, "items": [],
                "note": "该 UP 在这个时间范围内没有条目（名字要匹配得上）"}
    # 库里的 published_at 是时间戳，转成日期字符串再排（人读得懂，且比较正确）
    import datetime as _dt
    dates = [_dt.datetime.fromtimestamp(int(r[2])).strftime("%Y-%m-%d")
             for r in rows if r[2]]
    span = cadence = None
    if len(dates) >= 2:
        import datetime as dt
        try:
            d0 = dt.date.fromisoformat(min(dates))
            d1 = dt.date.fromisoformat(max(dates))
            span = (d1 - d0).days
            cadence = round(span / (len(dates) - 1), 1)
        except Exception:
            pass
    if verbose:
        print("  %s · %d 条 · %s ~ %s%s" % (
            author, len(rows), min(dates) if dates else "?",
            max(dates) if dates else "?",
            ("  · 平均 %.0f 天更一次" % cadence) if cadence else ""))
    return {"author": author, "n": len(rows),
            "first": min(dates) if dates else None,
            "last": max(dates) if dates else None,
            "span_days": span, "cadence_days": cadence,
            "items": [{"uid": r[0], "title": r[1],
                       "date": _dt.datetime.fromtimestamp(int(r[2])).strftime("%Y-%m-%d")
                       if r[2] else None,
                       "duration_sec": r[3]} for r in rows]}


def dormant_topics(con, quiet_days: int = 90, min_items: int = 3,
                   limit: int = 15) -> list:
    """沉寂话题：以前讲得多，近来没人提 —— 热点的反面

    用途：发现「这个方向是不是已经过时了」「我关注的东西停了没有」。
    """
    cut = _cutoff(quiet_days)
    rows = con.execute(
        "SELECT i.uid, i.published_at, d.content "
        "FROM item i JOIN derived d ON d.item_uid = i.uid "
        "WHERE d.kind = 'topics'").fetchall()
    total, recent = Counter(), Counter()
    for uid, pub, content in rows:
        try:
            ts = _json.loads(str(content or "[]"))
        except Exception:
            continue
        for t in ts:
            if not (isinstance(t, str) and t.strip()):
                continue
            t = t.strip()
            total[t] += 1
            if int(pub or 0) >= cut:      # 两边都是时间戳
                recent[t] += 1
    out = [{"topic": t, "total": n, "recent": 0}
           for t, n in total.items()
           if n >= min_items and recent.get(t, 0) == 0]
    out.sort(key=lambda x: -x["total"])
    return out[:limit]


def first_mention(con, keyword: str, limit: int = 5) -> list:
    """谁最早讲了这个 —— 按时间排，找首发。用途：「这波是从哪儿起来的」。"""
    rows = con.execute(
        "SELECT uid, title, author_name, published_at FROM item "
        "WHERE title LIKE ? OR uid IN (SELECT item_uid FROM content_block "
        "WHERE text LIKE ?) ORDER BY published_at LIMIT ?",
        ("%" + keyword + "%", "%" + keyword + "%", limit)).fetchall()
    return [{"uid": r[0], "title": r[1], "author": r[2],
             "date": _fmt_date(r[3])} for r in rows]


def main():
    import argparse
    import paths as _p
    _p.enable_utf8_stdout()
    from core_schema import connect
    from paths import DB
    ap = argparse.ArgumentParser(description="时间维度：热点 / UP 主 / 沉寂 / 首发")
    ap.add_argument("--hot", type=int, metavar="DAYS", help="近 N 天的热点")
    ap.add_argument("--author", help="某 UP 的视频时间线")
    ap.add_argument("--since", help="起始日期 YYYY-MM-DD")
    ap.add_argument("--until", help="截止日期 YYYY-MM-DD")
    ap.add_argument("--dormant", type=int, metavar="DAYS", help="沉寂话题")
    ap.add_argument("--first", help="谁最早讲了某关键词")
    ap.add_argument("--min-items", type=int, default=2)
    a = ap.parse_args()

    con = connect(DB)
    con.row_factory = __import__("sqlite3").Row
    try:
        if a.hot:
            for t in trends(con, days=a.hot, min_items=a.min_items, verbose=True):
                print("    %-22s %2d 条 · %d 个 UP · %s ~ %s" % (
                    t["topic"][:22], t["n_items"], t["n_authors"],
                    t["earliest"][:10], t["latest"][:10]))
        elif a.author:
            r = author_timeline(con, a.author, a.since, a.until, verbose=True)
            for it in r["items"][:20]:
                print("    %s  %s" % (it["date"], str(it["title"])[:56]))
            if r["n"] > 20:
                print("    …还有 %d 条" % (r["n"] - 20))
        elif a.dormant:
            for t in dormant_topics(con, quiet_days=a.dormant):
                print("    %-24s 共 %2d 条 · 近 %d 天 0 条" % (
                    t["topic"][:24], t["total"], a.dormant))
        elif a.first:
            for it in first_mention(con, a.first):
                print("    %s  %-40s UP:%s" % (
                    it["date"], str(it["title"])[:40], str(it["author"])[:12]))
        else:
            ap.print_help()
    finally:
        con.close()


if __name__ == "__main__":
    main()