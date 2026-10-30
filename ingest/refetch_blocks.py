#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
refetch_blocks —— 补抓已抓到 metadata 但漏了内容的条目

问题（实测）:
  153 条声明有弹幕，实抓 0 条
  33 条声明有评论，实抓 0 条
  12 条两者都缺 —— 其中包含声明 2.3 万弹幕 / 5479 评论的视频

  原因：早期抓取时没启用 dm/reply 源（或当时静默失败但记了 ok）。
  这些条目的 meta 已在库里，所以 refine 的队列（cache 且无 derived）不会选中它们
  —— 提炼过之后就不再进队列了。

与 refine 的分工:
  refine          处理【没抓过】的条目（抓内容 + 入库 + 提炼）
  refetch_blocks  处理【抓过但内容缺失】的条目（只补抓内容 + 入库，不重复提炼）

用法:
  python refetch_blocks.py --check              看缺多少、按声明量排序
  python refetch_blocks.py --apply --limit 20   补抓（按声明量从高到低）
  python refetch_blocks.py --apply --only dm    只补弹幕
"""

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)
import paths  # noqa: E402,F401


import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent
from paths import DB  # noqa: E402

KIND_KEY = {"dm": "danmaku", "reply": "comment", "sub": "subtitle"}
DECLARED_KEY = {"dm": "danmaku_count", "reply": "reply_count"}

# 声明量阈值：低于此值的缺失不值得重抓（噪声大、风控成本高）
MIN_DECLARED = {"dm": 10, "reply": 5, "sub": 20}


def find_gaps(con, only=("dm", "reply"), min_declared=None) -> list:
    """找出「声明有内容但实抓为 0」的条目，按声明量降序"""
    min_declared = min_declared or MIN_DECLARED
    rows = con.execute(
        "SELECT uid, item_id, title, duration_sec, extras FROM item").fetchall()

    # 一次取出所有条目的块计数（避免 N+1）
    have = {}
    for r in con.execute("SELECT item_uid, kind, COUNT(*) n FROM content_block "
                         "GROUP BY item_uid, kind"):
        have.setdefault(r["item_uid"], {})[r["kind"]] = r["n"]

    gaps = []
    for r in rows:
        try:
            ex = json.loads(r["extras"] or "{}") or {}
        except (ValueError, TypeError):
            ex = {}
        h = have.get(r["uid"], {})
        missing = []
        weight = 0
        for src in only:
            kind = KIND_KEY.get(src)
            dk = DECLARED_KEY.get(src)
            if not kind or not dk:
                continue
            declared = ex.get(dk) or 0
            if declared > min_declared.get(src, 0) and h.get(kind, 0) == 0:
                missing.append(src)
                weight += declared
        if missing:
            gaps.append({
                "uid": r["uid"], "item_id": r["item_id"], "title": r["title"],
                "duration": r["duration_sec"] or 0,
                "missing": missing, "declared_weight": weight,
            })
    gaps.sort(key=lambda x: -x["declared_weight"])
    return gaps


def check(con, only, verbose=True) -> dict:
    gaps = find_gaps(con, only)
    if verbose:
        from collections import Counter
        c = Counter("+".join(g["missing"]) for g in gaps)
        print(f"  声明有内容但实抓为 0 的条目: {len(gaps)} 条")
        for k, n in c.most_common():
            print(f"    缺 {k:<12} {n:>4}")
        print(f"\n  按声明量排序（最该补的前 10）:")
        for g in gaps[:10]:
            print(f"    {g['item_id']:<14} {str(g['title'])[:30]:<32} "
                  f"缺 {','.join(g['missing']):<8} 声明量 {g['declared_weight']}")
    return {"count": len(gaps), "gaps": gaps}


def apply(con, only, limit: int, cooldown: int, verbose=True) -> dict:
    """补抓：只抓内容 + 入库，不重复提炼（提炼已做过）"""
    import refine

    gaps = find_gaps(con, only)
    if limit:
        gaps = gaps[:limit]
    if not gaps:
        if verbose:
            print("  ✓ 没有需要补抓的条目")
        return {"fetched": 0}

    print(f"  待补抓 {len(gaps)} 条，只抓 {','.join(only)}，"
          f"条目间冷却 {cooldown}s")
    t0 = time.time()
    ok = 0
    fail = 0
    for i, g in enumerate(gaps, 1):
        bvid = g["item_id"]
        print(f"\n  [{i}/{len(gaps)}] {bvid}  {str(g['title'])[:36]}")
        print(f"       缺 {','.join(g['missing'])}（声明量 {g['declared_weight']}）")
        # 先看 raw.sqlite 里有没有需要的内容 —— 有就直接入库，零网络请求。
        # 这一步很重要：step_fetch 见 raw.sqlite 已存在就跳过采集，
        # 但那个文件里可能本来就有弹幕/评论，只是当年没入库。
        # 实测踩过：某条报「已存在」，但库内 0 弹幕 0 评论。
        reused = False
        try:
            r2 = refine.step_import(con, bvid)
            if not r2.get("error") and not r2.get("skipped"):
                blocks = r2.get("blocks") or {}
                # 只统计【本次缺失的那些源】有没有补上。
                # 曾经把「任何内容块有增长」都算成功 —— 结果缺 reply 的条目
                # 因为入库拿到 4 条弹幕就跳过了重抓，评论一直缺着。
                want_kinds = {KIND_KEY[s] for s in g["missing"] if s in KIND_KEY}
                gained = sum(v for k, v in blocks.items() if k in want_kinds)
                if gained:
                    print(f"       从已有 raw.sqlite 入库 {blocks}"
                          f"（补上 {','.join(sorted(want_kinds))}）")
                    ok += 1
                    fail = 0
                    reused = True
                else:
                    have = {k: v for k, v in blocks.items() if v}
                    print(f"       已有 raw.sqlite 未含所需内容 {want_kinds}"
                          f"（仅 {have or '空'}）→ 需重抓")
        except Exception:
            pass
        if reused:
            if i < len(gaps):
                time.sleep(cooldown)
            continue

        # raw.sqlite 里没有需要的内容 → 必须重抓（force 覆盖）。
        # 不 force 的话 step_fetch 会因文件存在而跳过，永远补不上。
        try:
            ok_flag, msg = refine.step_fetch(
                bvid, sources="meta," + ",".join(g["missing"]), force=True)
        except Exception as e:
            print(f"       采集失败: {type(e).__name__}: {str(e)[:60]}")
            fail += 1
            if fail >= 3:
                print(f"\n  [!] 连续 {fail} 次失败，停止（风控）")
                break
            time.sleep(min(cooldown, 30))
            continue

        if not ok_flag:
            print(f"       采集失败: {str(msg)[:70]}")
            fail += 1
            if fail >= 3:
                print(f"\n  [!] 连续 {fail} 次失败，停止（风控）")
                break
            time.sleep(min(cooldown, 30))
            continue
        print(f"       采集 {msg}")

        # 入库（不提炼 —— 已有 derived 记录）
        try:
            r2 = refine.step_import(con, bvid)
            if r2.get("error") or r2.get("skipped"):
                print(f"       入库跳过: {r2}")
                fail += 1
            else:
                blocks = r2.get("blocks") or {}
                got = {k: v for k, v in blocks.items() if v}
                print(f"       入库 {got}")
                ok += 1
                fail = 0
        except Exception as e:
            print(f"       入库失败: {type(e).__name__}: {str(e)[:60]}")
            fail += 1

        if i < len(gaps):
            time.sleep(cooldown)

    el = time.time() - t0
    print(f"\n  ✓ 补抓 {ok} 条成功，{fail} 条失败，用时 {el/60:.1f} 分钟")
    if ok:
        print("  [!] 新增了内容块 → 建议重建索引：python build_kb_index.py")
    return {"fetched": ok, "failed": fail}


def main():
    ap = argparse.ArgumentParser(description="补抓缺失的弹幕/评论/字幕")
    ap.add_argument("--check", action="store_true", help="只看缺多少")
    ap.add_argument("--apply", action="store_true", help="执行补抓")
    ap.add_argument("--only", default="dm,reply",
                    help="只补哪些源：dm / reply / sub（逗号分隔）")
    ap.add_argument("--limit", type=int, default=0, help="最多补几条（0=不限）")
    ap.add_argument("--cooldown", type=int, default=60,
                    help="条目间冷却秒数（风控限制）")
    a = ap.parse_args()

    only = tuple(x.strip() for x in a.only.split(",") if x.strip())
    con = sqlite3.connect(str(DB))
    con.row_factory = sqlite3.Row
    try:
        if a.apply:
            apply(con, only, a.limit, a.cooldown)
        else:
            check(con, only)
    finally:
        con.close()


if __name__ == "__main__":
    main()
