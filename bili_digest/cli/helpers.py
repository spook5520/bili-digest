#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CLI 的共用工具：库连接、uid 归一、检索日志、自动索引"""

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


def db_of(a) -> sqlite3.Connection:
    return connect(a.db)


def _as_uid(raw: str) -> str:
    """把「裸 id」或「已带平台前缀的 uid」统一成 uid

    为什么抽出来：原先两处直接拼接平台前缀，而项目有约定
    （测试 TestSingleSource 会拦）—— 前缀只能由 adapter 层的
    bili_uid() / source_key() 决定，业务代码自己拼会让「多平台」这个前提失效。
    """
    # bili_uid 已在文件顶部随 source_key 一起导入
    return raw if ":" in (raw or "") else bili_uid(raw)


def _log_search(con, a, hits, mode, gran, t0, top_uid=None):
    """记录一次检索 —— 可观测性的接入点

    为什么失败要吞：观测不该成为主流程的失败点。
    「为了记日志把搜索搞挂」是观测的常见反模式。
    """
    qid = None
    try:
        from bili_digest.quality import obs
        import time as _t
        qid = obs.log_query(
            con, getattr(a, "query", "") or "",
            mode=mode, granularity=gran, n_hits=len(hits),
            top_uid=top_uid, ms=(_t.time() - t0) * 1000.0,
            hits=hits,          # 连命中一起存 —— `kb.py pick N` 要按用户看到的第 N 条记
            actor="human",       # CLI 是人在敲（而脚本调它时也该显式改这个值）
            filt={"since": getattr(a, "since", None),
                  "until": getattr(a, "until", None),
                  "uid": getattr(a, "uid", None),
                  "partitioned": getattr(a, "partitioned", False)})
    except Exception:
        pass

    # 使用频率信号：把本次命中涉及的 UP 主累加一次。
    #
    # ★ 这个函数（source_weight.bump_usage）早就写好了，注释还写着
    #   「第 6 层的使用频率信号」—— 但【全项目零调用点】，所以
    #   source_weight.usage_count 一直是 0（297 行全 0，扫描发现的）。
    #
    # 接在这里而不是 search 主流程：观测点已经吞异常，累加失败也不影响检索。
    # 它不进权重公式（公式是 0.40 基础 + 0.35 均分 + 0.25 留存率），只作统计展示。
    try:
        from bili_digest.quality import source_weight as _sw
        _uids = {h.get("item_uid") for h in hits if h.get("item_uid")}
        if _uids:
            _sw.bump_usage(con, list(_uids))
    except Exception:
        pass
    return qid


def _auto_index(con, verbose: bool = True) -> bool:
    """提炼后自动增量索引 —— 让「提炼完就能搜到」成为默认行为

    为什么需要（实测反复踩）：
      派生物（summary/key_points/insights）要进 content_block 才能检索，
      而进了 content_block 还得进向量/FTS 索引才真正可搜。
      这个链条此前每步都要手动跑，实测忘了 4 次 ——
      「提炼了但搜不到」不是能力缺失，是链条没闭合。

      增量索引很快（实测新增 3 条 0.3 秒），所以可以直接做，不必让人记。

    返回是否真的索引了（已同步则跳过，不重复编码）。
    """
    try:
        from bili_digest.retrieve import rag_core as rc
        from bili_digest.paths import VEC
        n_blocks = con.execute("SELECT COUNT(*) FROM content_block").fetchone()[0]
        keys = rc.load_index_keys(VEC)
        if keys is not None and len(keys) >= n_blocks:
            return False                      # 已同步
    except Exception:
        pass
    try:
        from bili_digest.tools import build_kb_index as bi
        r = bi.build_vec(con, verbose=False, rebuild=False)
        if verbose:
            print(f"  ✓ 已增量索引 {r.get('indexed', 0)} 条 —— 新提炼的内容现在可检索")
        return True
    except Exception as e:
        if verbose:
            print(f"  [!] 自动索引失败，请手动跑 build_kb_index.py"
                  f"（{type(e).__name__}: {str(e)[:50]}）")
        return False
