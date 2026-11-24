#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""提炼：派生块生成（derive）与横向合成（synth）"""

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

from bili_digest.cli.helpers import db_of, _auto_index


def _ev_mod():
    """延迟导入 task_event —— 它在 quality 包里，导入会拉 schema，放模块顶层会拖慢 --help"""
    from bili_digest.quality import task_event as _te
    return _te


def cmd_derive(a) -> None:
    """LLM 提炼：摘要/要点/观众视角/主题/洞察（extract.py）"""
    from bili_digest.distill import extract as ex
    con = db_of(a)

    # 建素材指纹基线（不调 LLM）—— 增量机制的前提
    if getattr(a, "baseline", False):
        ex.set_baseline(con)
        con.close()
        return

    # 增量提炼：素材增长后只看新增部分（弹幕评论变多的场景）
    if getattr(a, "incremental", False):
        uids = ([a.uid] if a.uid else
                [r["item_uid"] for r in con.execute(
                    "SELECT item_uid FROM derived WHERE kind='summary' "
                    "ORDER BY created_at DESC LIMIT ?", (a.limit or 100,))])
        need, done = [], 0
        for uid in uids:
            chk = ex.needs_incremental(con, uid)
            if chk["needed"]:
                need.append((uid, chk))
        print(f"  检查 {len(uids)} 条，需要增量 {len(need)} 条")
        for uid, chk in need:
            print(f"\n  增量 {uid}\n    原因：{chk['reason']}")
            r = ex.extract_incremental(con, uid)
            if r:
                done += 1
        print(f"\n  完成 {done}/{len(need)}")
        if done:
            _auto_index(con)
        con.close()
        return

    if a.show:
        d = ex.get_derived(con, a.show)
        if not d:
            print("  无提炼结果")
        for k, v in d.items():
            print(f"\n  [{k}]\n    {json.dumps(v, ensure_ascii=False)[:400]}")
    elif a.uid:
        print(f"  提炼 {a.uid}")
        # ★ 先判「已提炼过」—— extract_item 对「已存在」与「不可提炼」都返回 None，
        #   直接把 None 记成 rejected/no-extractable-material 是错的（实测撞到：
        #   BV1opQrBuEQK 明明已有 derived，却被记成「素材不够」）。
        #   两种失败的形状完全不同，混成一个值就会写出假事件。
        _had = con.execute("SELECT 1 FROM derived WHERE item_uid=? LIMIT 1",
                           (a.uid,)).fetchone() is not None
        r = ex.extract_item(con, a.uid, force=a.force)
        # ★ 记事件（2026-11-25）：此前 derive 成功了也【什么都不记】——
        #   task_event 只有 batch_refine 的 _ev() 在写，于是表长期 0 行，
        #   「提炼跑过没有、跑出什么」完全无法回溯（health 却按现值报缺 82 条）。
        #   而 r 为 None（不可提炼）时原代码连一行都不打 —— 静默跳过。
        _te = _ev_mod()
        if r:
            _kp_n, _in_n = len(r.get("key_points") or []), len(r.get("insights") or [])
            print(f"    摘要: {str(r.get('summary'))[:90]}")
            print(f"    要点 {_kp_n} 条 / "
                  f"观众视角 {len(r.get('audience') or [])} 条 / "
                  f"洞察 {_in_n} 条")
            _te.record(con, a.uid, "distill", "completed",
                       f"key_points={_kp_n} insights={_in_n}", commit=True)
            _auto_index(con)
        elif _had:
            print("    已提炼过，未重跑（--force 可覆盖）")
            _te.record(con, a.uid, "distill", "aborted", "already distilled",
                       commit=True)
        else:
            # extract.py 已在上面打印了 select_evidence 给出的具体原因
            # （「字幕可疑…」/「可用内容块仅 N 条」），这里不再重复一句泛文案。
            _te.record(con, a.uid, "distill", "rejected", "insufficient material",
                       commit=True)
    else:
        r = ex.extract_many(con, limit=a.limit, tier=a.tier, force=a.force)
        print(f"\n  完成 {r['ok']}/{r['total']}，失败 {r['fail']}")
        _te = _ev_mod()
        _te.record(con, "-", "distill", "completed",
                   f"ok={r['ok']} total={r['total']} fail={r['fail']}", commit=True)
        if r.get("ok"):
            _auto_index(con)
    con.close()


def cmd_synth(a) -> None:
    """反刍合成（synthesize.py）—— 逻辑委托，本函数只负责建连接"""
    from bili_digest.distill import synthesize as sy
    con = db_of(a)
    con.row_factory = sqlite3.Row
    try:
        sy.run(a, con)
    finally:
        con.close()
