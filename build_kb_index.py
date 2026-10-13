#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
build_kb_index —— 为 knowledge.db 建检索索引（jieba FTS + usearch HNSW）

为什么单独写：
  core_schema.ensure_fts 定义了 FTS 表的建法，但没提供"全量重建"入口；
  rag_core.VectorIndex 是 usearch 封装，但它的增量判定依赖 vec_state 表。
  这里把两者串起来，作为 knowledge.db 的唯一索引入口。

产出：
  knowledge.db / block_fts   FTS5 表（jieba 预分词）
  kb_vectors.usearch         向量索引（HNSW，key = content_block.id）
  knowledge.db / vec_state   增量状态
"""

import json
import sqlite3
import sys
import time
from pathlib import Path
from paths import DB, VEC, EMBED_MODEL as MODEL, EMBED_DIM as DIM

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))

from core_schema import connect, ensure_fts, has_jieba, index_block

# 与 rag_core.VectorIndex 的默认路径保持一致，否则 kb.py search 读到的
# 会是另一份旧索引（曾出现 7992/9847 两份并存、检索看不到新内容的问题）


def build_fts(con, verbose=True):
    mode = ensure_fts(con, force=True)
    rows = con.execute("SELECT id, text, item_uid, kind FROM content_block").fetchall()
    t0 = time.time()
    for r in rows:
        index_block(con, r["id"], r["text"], r["item_uid"], r["kind"])
    con.commit()
    if verbose:
        print(f"  FTS 重建 {len(rows)} 条  方案={mode}  {time.time()-t0:.1f}s")
    return mode, len(rows)


def build_vec(con, verbose=True, batch=64, dtype="f32", rebuild=False):
    """建/更新向量索引 —— 薄封装，实际实现见 rag_core.index_chunks

    为什么改成委托：这个函数与 rag_core.index_chunks 是同一件事的两处实现，
    而且「已索引」判定来源不同（本函数用 key 镜像、index_chunks 用 vec_state）。
    两条调用路径混跑时（refine.step_index 走这里、kb.py index 走那边）
    会出现重复编码或漏编码。现在统一到 index_chunks。

    rebuild=False（默认）：增量，只编码不在 key 镜像里的块。
      为什么默认增量：全量编码耗时与总块数成正比（实测 38058 块 257 秒），
      而日常新增往往只有几百到几千块。曾因为默认值写在函数签名上
      （rebuild=True）而误以为「增量逻辑不生效」—— 代码在，但从没执行。
    被删除的块会在索引里留下孤儿向量，但检索时按 block_id 回查库、
    查不到就跳过（见 rag_core.hybrid），所以无害，只占些空间；
    rebuild=True 可回收。
    """
    import rag_core as rc
    vi = rc.VectorIndex(VEC, dtype=dtype, rebuild=rebuild)
    r = rc.index_chunks(con, vi, batch=batch, verbose=verbose, rebuild=rebuild)
    dt = r.get("seconds", 0.0)
    if verbose:
        # n 是本次编码数，total 是索引总数 —— 增量时两者不同，
        # 早期只打印总数，会让人误以为「每次都全量重建」。
        if r["new"] != r["total"]:
            print(f"  向量索引 本次编码 {r['new']} 条 / 索引共 {r['total']} 条  "
                  f"{dt:.1f}s ({r['new']/max(dt,0.01):.0f} 条/秒)  → {VEC.name}")
        else:
            print(f"  向量索引 {r['new']} 条  {dt:.1f}s "
                  f"({r['new']/max(dt,0.01):.0f} 条/秒)  → {VEC.name}")
    return {"indexed": r["new"], "seconds": dt, "size": r["total"]}



def hybrid(con, q, topk=8, cand=None):
    """混合检索 —— 委托给 rag_core，本模块不再自己实现

    教训：这里曾有一份独立实现（cand=32、无 LITERAL_BOOST、无同文本去重、
    FTS 不按 bm25 排序、boost 乘法时机不同），结果同一个查询从两个入口
    得到不同答案（一个全是字幕，一个是字幕+评论混合）。
    检索逻辑只允许有一份，参数也只允许有一个来源。
    """
    import rag_core as rc
    vi = rc.VectorIndex(str(VEC))
    return rc.hybrid(con, vi, q, top_k=topk,
                     candidate_k=cand or rc.CANDIDATE_K)


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--dtype", default="f32", choices=["f32", "f16", "i8"])
    ap.add_argument("--bench", metavar="QUERY", help="检索验证")
    a = ap.parse_args()

    con = connect(DB)
    con.row_factory = sqlite3.Row

    if a.bench:
        print(f"=== 「{a.bench}」===")
        for i, h in enumerate(hybrid(con, a.bench, 6), 1):
            loc = {"meta": "标题", "danmaku": "弹幕", "comment": "评论",
                   "subtitle": "字幕"}.get(h["kind"], h["kind"])
            print(f"  [{i}] {h['score']:.4f} [{loc}] {h['text'][:62]}")
        con.close()
        return

    print("=== 为 knowledge.db 建索引 ===")
    print(f"  jieba {'可用' if has_jieba() else '缺失'}")
    build_fts(con)
    build_vec(con, dtype=a.dtype)
    con.close()


if __name__ == "__main__":
    main()
