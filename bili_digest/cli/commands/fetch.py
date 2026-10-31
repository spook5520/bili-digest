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
    from bili_digest.adapters import adapters
    con = db_of(a)
    ad = adapters.get_adapter(a.platform)
    for raw in a.ids:
        # 两种写法都认（裸 BV 号 / bilibili:BVxxx）—— 前缀不能进 API 请求，
        # 否则 bvid=bilibili:BVxxx 会得到 -400「请求错误」（实测）。
        iid = cs.bare_id(raw)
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
