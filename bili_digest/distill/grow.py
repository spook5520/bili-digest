#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
grow —— 例行检查「素材增长」并跑增量提炼

解决什么
    extract_incremental 能产出「素材增长后多了哪些观点」（含 revisions：
    旧结论哪里需修正），但这个机制【不会自己触发】——
    它靠 needs_incremental 判断，而那个判断对比的是【库里的素材指纹】。
    如果没人重抓，指纹永远不变，于是永远「不需要增量」。

    视频的热度是时间的函数：发布几天后弹幕评论会持续增长。
    所以需要一个例行入口：定期（比如每周）探一遍，涨了就抓、抓了就提炼。

设计要点：用「声明的计数变化」而不是「块数与计数的差距」
    实测各条目的落库比例差距很大：
        弹幕  库 3129 / 声明 4493 (70%) …… 库 1800 / 声明 6078 (30%)
        评论  库  428 / 声明 2183 (20%) …… 库  426 / 声明 11617 (4%)
    后者不是「漏抓」，而是抓取本身有上限（弹幕分段拉取、评论分页）。
    所以「块数 < count」是常态，拿它当增长信号会把上限误判成未抓的增长。

    正确的信号是【count 自身的变化】：extras 里存了上次抓取时的
    danmaku_count / reply_count，重新探测一次（一次 view API 调用）
    就能对比。变化超过阈值才付出重抓的代价。

三段式（探测 → 重抓 → 增量）
    1. probe   只调 view 接口拿当前计数，对比 extras 里存的 —— 成本最低
    2. fetch   只有真的涨了才重抓（弹幕+评论要多次 API，成本高）
    3. grow    重抓后跑 extract_incremental，产出 diff

用法
    python grow.py                    # 只探测，列出哪些条目长了
    python grow.py --apply            # 探测 + 重抓 + 增量提炼
    python grow.py --apply --limit 5  # 只看前 5 条
    python grow.py --min-growth 50    # 自定义增长门槛（条）
    python grow.py --cooldown 8       # 每次抓取之间的间隔秒数

礼貌性
    B站有风控：实测 meta+sub 约 2~3 请求/视频安全，带上弹幕评论会到 4~5 次。
    所以这里默认只对「确实长了」的条目动手，且抓取之间有冷却。
"""
import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


import argparse
import json
import sys
import time
from pathlib import Path

# 统一走 paths 的入口 —— 它除了 UTF-8 还开了【行缓冲】。
# 这两个脚本会长时间后台跑（--loop / 分批抓取），而 Python 的 stdout 在
# 非终端下是块缓冲的：不加这个，日志文件里半天看不到内容，
# 分不清「还在跑」与「已卡死」，只能靠读文件时间戳猜。
from bili_digest.paths import enable_utf8_stdout  # noqa: E402

enable_utf8_stdout()

HERE = Path(__file__).parent


def probe(con, uid: str, meta_now: dict) -> dict:
    """对比「声明的计数」看有没有增长

    返回 {"grew": bool, "delta": {...}, "before": {...}, "after": {...}}
    """
    row = con.execute("SELECT extras FROM item WHERE uid=?", (uid,)).fetchone()
    try:
        ex = json.loads(row["extras"] or "{}") if row else {}
    except (ValueError, TypeError):
        ex = {}

    before = {"danmaku": ex.get("danmaku_count"),
              "reply": ex.get("reply_count")}
    after = {"danmaku": (meta_now.get("danmaku_count") or meta_now.get("danmaku")),
             "reply": (meta_now.get("reply_count") or meta_now.get("reply"))}

    delta = {}
    for k in ("danmaku", "reply"):
        b, a = before.get(k), after.get(k)
        if isinstance(b, int) and isinstance(a, int):
            delta[k] = a - b
    grew = any(v >= 0 for v in delta.values()) and any(
        v > 0 for v in delta.values())
    return {"grew": grew, "delta": delta, "before": before, "after": after}


def main() -> int:
    ap = argparse.ArgumentParser(description="检查素材增长并跑增量提炼")
    ap.add_argument("--apply", action="store_true", help="真的重抓与提炼")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--min-growth", type=int, default=30,
                    help="计数增长多少算「值得重抓」（默认 30 条）")
    ap.add_argument("--cooldown", type=int, default=8,
                    help="每条抓取之间的间隔秒数（风控考虑，默认 8）")
    ap.add_argument("--uid", default=None, help="只查某一条")
    a = ap.parse_args()

    from bili_digest.ingest import fetcher as bd
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB

    con = connect(DB)
    con.row_factory = __import__("sqlite3").Row

    # 只查「已提炼过」的 —— 没提炼过的条目该走常规流程，不是增量
    sql = """SELECT i.uid, i.item_id, i.title FROM item i
             WHERE EXISTS(SELECT 1 FROM derived d
                          WHERE d.item_uid=i.uid AND d.kind='summary')"""
    params = ()
    if a.uid:
        sql += " AND i.uid=?"
        params = (a.uid,)
    sql += " ORDER BY i.saved_at DESC"
    rows = con.execute(sql, params).fetchall()
    if a.limit:
        rows = rows[:a.limit]
    print(f"  检查 {len(rows)} 条已提炼条目（只调 view 接口探测计数）\n")

    ck = bd.cookie_header(bd.load_credential())
    to_grow = []
    for n, r in enumerate(rows, 1):
        try:
            m = bd.fetch_meta(r["item_id"], ck)
        except Exception as e:
            print(f"  {r['item_id']}  探测失败 {type(e).__name__}")
            time.sleep(2)
            continue
        p = probe(con, r["uid"], m)
        d = p["delta"]
        grew = sum(v for v in d.values() if v > 0)
        if grew >= a.min_growth:
            to_grow.append((r, d, p))
            print(f"  ★ {r['item_id']:<14} 弹幕 +{d.get('danmaku', 0):<5} "
                  f"评论 +{d.get('reply', 0):<5}  {str(r['title'])[:30]}")
        else:
            print(f"    {r['item_id']:<14} 增长 {grew}（未达门槛 {a.min_growth}）")
        time.sleep(1.5)

    print(f"\n  值得增量的: {len(to_grow)} 条")
    if not to_grow:
        con.close()
        return
    if not a.apply:
        print("  （加 --apply 才会真的重抓与提炼）")
        con.close()
        return

    from bili_digest.ingest import refine
    from bili_digest.distill import extract
    ok = fail = 0
    for n, (r, d, _p) in enumerate(to_grow, 1):
        print(f"\n  [{n}/{len(to_grow)}] {r['item_id']}  {str(r['title'])[:36]}")
        try:
            fok, msg = refine.step_fetch(r["item_id"], sources="meta,sub,dm,reply",
                                         force=True)
            print(f"    抓取: {fok} ({msg})")
            imp = refine.step_import(con, r["item_id"])
            print(f"    导入: {imp.get('blocks')}")
            res = extract.extract_incremental(con, r["uid"], verbose=True)
            if res:
                ok += 1
            else:
                print("    增量: 无产出（看上面的原因）")
        except Exception as e:
            print(f"    ✗ {type(e).__name__}: {str(e)[:60]}")
            fail += 1
        if n < len(to_grow):
            time.sleep(a.cooldown)

    print(f"\n  增量提炼成功 {ok} · 失败 {fail}")
    print(f"  同步索引: {refine.step_index()}")
    con.close()


if __name__ == "__main__":
    main()
