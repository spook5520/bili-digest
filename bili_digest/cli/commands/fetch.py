#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""采集与导入：单条抓取、旧产物导入、线索展开、重跑提炼"""

import argparse
import json
import sqlite3
import sys
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass


# 必须先导入 paths：模块分目录后，是它把 8 个子目录挂上 sys.path 的。
# 少了这一行，下面的 `import core_schema` 之类的短名导入会解析不到
# （实测报 ModuleNotFoundError: No module named 'core_schema'）。
from bili_digest import paths  # noqa: F401  （导入即生效，不需要它的名字）

from bili_digest.schema import core_schema as cs
from bili_digest.quality import lifecycle as lc
from bili_digest.retrieve import rag_core as rc
from bili_digest.paths import source_key, bili_uid
from bili_digest import paths as cs_paths
from bili_digest.schema.core_schema import (BLOCK_KINDS, TIER_CACHE, TIER_KNOWLEDGE,
                         TIER_RAW, connect)

DEFAULT_DB = str(cs_paths.DB)
DEFAULT_VEC = str(cs_paths.VEC)

from bili_digest.cli.helpers import db_of


def cmd_fetch(a) -> None:
    if getattr(a, "queue", False):
        return _fetch_queue(a)
    if not a.ids:
        print("  给一个或多个 BV 号；只看队列用：kb fetch --queue")
        return
    from bili_digest.adapters import adapters
    con = db_of(a)
    # --input：只读型平台（douyin）的采集器产出 JSONL，适配器据此入库。
    # 采集与入库解耦：浏览器自动化留在外部工具里，主依赖不含 Playwright。
    src = getattr(a, "input", None)
    ad = adapters.get_adapter(a.platform, {"input": src} if src else None)
    for raw in a.ids:
        # 两种写法都认（裸 BV 号 / bilibili:BVxxx）—— 前缀不能进 API 请求，
        # 否则 bvid=bilibili:BVxxx 会得到 -400「请求错误」（实测）。
        #
        # ★ URL 例外（2026-11-28）：bare_id 按冒号切分，'https://zhuanlan.zhihu.com/p/1'
        #   会变成 '//zhuanlan.zhihu.com/p/1'（实测）。知乎这类平台以完整 URL 为标识，
        #   剥前缀等于把链接毁掉，抓取必然 404。
        iid = raw if raw.startswith(("http://", "https://")) else cs.bare_id(raw)
        try:
            r = adapters.import_item(con, ad, iid, fetch_content=not a.meta_only)
            print(f"  {iid}: {r}")
        except Exception as e:
            print(f"  {iid}: 失败 {type(e).__name__} {str(e)[:60]}")
    con.close()


def cmd_import(a) -> None:
    from bili_digest.adapters import adapters
    con = db_of(a)
    base = Path(a.digest)
    raws = []
    if (base / "raw.sqlite").exists():
        # 传入的是单个视频目录：要指向目录里的 raw.sqlite，
        # 而不是目录本身（否则 sqlite3 报 unable to open database file）
        raws = [(base.name, base / "raw.sqlite")]
    else:
        raws = [(d.name, d / "raw.sqlite") for d in sorted(base.iterdir())
                if d.is_dir() and (d / "raw.sqlite").exists()]
    if not raws:
        print(f"  在 {base} 下没找到 raw.sqlite")
        return
    agg = {"ok": 0, "skipped": 0, "blocks": 0}
    for name, raw in raws:
        r = adapters.import_digest(con, raw)
        if r.get("skipped"):
            agg["skipped"] += 1
            print(f"  {name}: 屏蔽跳过（{r['reason']}）")
        elif r.get("error"):
            print(f"  {name}: {r['error']}")
        else:
            blk = r.get("blocks") or {}
            n = sum(blk.values()) if isinstance(blk, dict) else blk
            agg["ok"] += 1
            agg["blocks"] += n
            print(f"  {name}: {n} 块  tier={r['tier']}  score={r['score']}")
    print(f"\n  导入 {agg['ok']} 条，跳过 {agg['skipped']} 条，共 {agg['blocks']} 块")
    print(f"  库内现有 {cs.stats(con)['items']} 条目")
    con.close()


def cmd_discover(a) -> None:
    """搜索视频并采纳进知识库（discover.py）—— 逻辑委托"""
    from bili_digest.ingest import discover as dp
    con = db_of(a)
    con.row_factory = sqlite3.Row
    try:
        dp.run(a, con)
    finally:
        con.close()


def cmd_refine(a) -> None:
    """提炼流水线：cache → knowledge（refine.py，参数单一来源）"""
    from bili_digest.ingest import refine as rf
    st = rf.run(a)
    print(f"\n  {json.dumps(st, ensure_ascii=False)}")


def _fetch_queue(a) -> None:
    """抓取队列预览 —— 只读，不抓不写

    为什么要有这个而不是「又一个排序」：排序只有 pick_queue 一处实现（单一真相源），
    这里只把「为什么是这几条」算出来给人看。
    实测依据（2026-11-01）：538 个空壳里标题命中开放问题的是 0 条 ——
    相关性维度对这批数据零区分度；而 empty 序的时长维度已经在工作。
    所以缺的不是新排序，是**看得懂的依据**。
    """
    from bili_digest.ingest import refine as R
    con = db_of(a)
    try:
        q = R.queue_preview(con, limit=a.limit, order=a.order)
        if not q["items"]:
            print("  抓取队列为空（没有待抓条目，或都被屏蔽库过滤掉了）")
            return
        ORDER_CN = {
            "saved": "按收藏时间",
            "hot": "按播放量",
            "short": "按时长升序",
            "empty": "补空壳：块数升序 → 180~1800 秒优先 → 时长升序",
            "value": "按与开放问题的相关性（候选全空壳时会退化，会自己报）",
        }
        print("  抓取队列 · 顺序 %s（%s）" % (a.order, ORDER_CN.get(a.order, "?")))
        print()
        print("    #  条目                        时长    块数  同UP已抓  标题")
        for i, x in enumerate(q["items"], 1):
            print("   %2d  %-24s %4ds %5d %8s  %s" % (
                i, x["uid"].split(":")[-1], x["duration_sec"], x["blocks"],
                x["same_up"] or "-", (x["title"] or "")[:30]))
        print()
        print("  前 %d 条预估抓取耗时约 %.0f 秒（按 20 秒/条估，不含冷却）"
              % (q["n_queue"], q["est_sec"]))
        band = sum(1 for x in q["items"] if x["in_band"])
        print("  其中 %d/%d 条落在 180~1800 秒（empty 序认为性价比最高的一档）"
              % (band, q["n_queue"]))
        print()
        print("  依据：块数（0=空壳）、时长档、同 UP 已抓条数。")
        print("        相关性问题不在这个队列里 —— 实测 538 个空壳标题命中开放问题是 0 条，"
              "排序按它等于没排。")
        print("  真抓：python -m bili_digest.ingest.batch_refine --order %s" % a.order)
    finally:
        con.close()
