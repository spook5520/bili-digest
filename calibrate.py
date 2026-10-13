#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
calibrate —— 检索参数标定（网格搜索）

动机：代码里四个关键参数全是拍的，没有一个有实测依据
  CANDIDATE_K   = 32     每路候选数 → 决定召回硬上界
  RRF_K         = 60     融合平滑度（抄自 Cormack 2009，未针对本场景标定）
  LITERAL_BOOST = 2.5    字面命中加权（拍脑袋，且破坏 RRF 尺度不变性）
  DEFAULT_TOP_K = 8      返回条数

方法：
  1. 语料 = content_block 全量，向量只编码一次
  2. 查询 = 合成查询（从真实块生成，正例就是原块）
  3. 对每个参数组合算 R@1/R@5/R@10/MRR
  4. 关键优化：向量与 FTS 都只检索到 max(cand)，其余组合靠截断，
     所以检索次数与网格点数无关

输出：参数敏感性表 + 最优组合
"""

import json
import sqlite3
import sys
import time
from itertools import product
from pathlib import Path

import paths as _P

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))

DB = _P.DB
VEC = _P.VEC
MODEL = _P.EMBED_MODEL
DIM = 512

# 网格
CAND_GRID = [32, 64, 128, 256, 512]
K_GRID = [10, 30, 60]
BOOST_GRID = [1.0, 1.25, 1.5, 1.75, 2.0, 3.0, 4.0]


# ─────────── 复用 bench2 的合成查询 ───────────
def build_cases(con, per_item=6, seed=7):
    import random
    from bench2 import extract_terms, make_queries
    rng = random.Random(seed)
    rows = con.execute(
        "SELECT id, text FROM content_block WHERE LENGTH(text) BETWEEN 25 AND 400"
    ).fetchall()
    cases = []
    for r in rows:
        block = {"id": r["id"], "text": r["text"]}
        for level, q in make_queries(block, rng):
            cases.append({"q": q, "gold": r["id"], "level": level})
    rng.shuffle(cases)
    return cases


def encode(con, verbose=True):
    """编码语料与查询（只做一次）"""
    import os
    os.environ.setdefault("HF_ENDPOINT", __import__("paths").HF_ENDPOINT)
    import numpy as np
    import jieba
    jieba.setLogLevel(60)
    from fastembed import TextEmbedding

    rows = con.execute("SELECT id, text FROM content_block").fetchall()
    ids = [r["id"] for r in rows]
    texts = [r["text"] for r in rows]

    model = TextEmbedding(model_name=MODEL, cache_dir=str(HERE / "models"))
    t0 = time.time()
    D = np.array(list(model.embed(texts)), dtype=np.float32)
    if verbose:
        print(f"  语料 {len(ids)} 条编码 {time.time()-t0:.1f}s")
    D /= (np.linalg.norm(D, axis=1, keepdims=True) + 1e-9)

    cases = build_cases(con)
    qs = [c["q"] for c in cases]
    Q = np.array(list(model.query_embed(qs)), dtype=np.float32)
    Q /= (np.linalg.norm(Q, axis=1, keepdims=True) + 1e-9)
    if verbose:
        print(f"  查询 {len(cases)} 条编码完成")
    return ids, D, cases, Q, model


def vec_topk(D, Q, k, batch=64):
    """向量路：每查询取 top-k"""
    import numpy as np
    out = []
    for i in range(0, len(Q), batch):
        s = Q[i:i + batch] @ D.T
        out.extend(np.argsort(-s, axis=1)[:, :k].tolist())
    return out


def fts_topk(con, cases, k):
    """FTS 路：每查询取 top-k"""
    import jieba
    jieba.setLogLevel(60)
    out = []
    for c in cases:
        toks = [t for t in jieba.lcut(c["q"]) if t.strip() and len(t) > 1]
        if not toks:
            out.append([])
            continue
        try:
            r = con.execute(
                "SELECT rowid FROM block_fts WHERE block_fts MATCH ? LIMIT ?",
                (" AND ".join(toks), k)).fetchall()
            out.append([x[0] for x in r])
        except sqlite3.OperationalError:
            out.append([])
    return out


def evaluate_grid(ids, cases, vec_rows, fts_rows, texts_by_id):
    """网格搜索：所有组合共用同一份 top-max(cand) 结果，靠截断模拟"""
    import numpy as np
    id2row = {bid: i for i, bid in enumerate(ids)}
    gold_rows = np.array([id2row.get(c["gold"], -1) for c in cases])

    # 预先把「行号」转成「块 id」，避免重复查表
    vec_ids = [[ids[j] for j in r] for r in vec_rows]
    results = []

    for cand, rrf_k, boost in product(CAND_GRID, K_GRID, BOOST_GRID):
        if cand > len(vec_rows[0]):
            continue
        agg = {"n": 0, "r1": 0, "r5": 0, "r10": 0, "mrr": 0.0}
        by_lv = {}
        for i, c in enumerate(cases):
            v = vec_ids[i][:cand]
            f = fts_rows[i][:cand]
            sc = {}
            for rank, bid in enumerate(v):
                sc[bid] = sc.get(bid, 0.0) + 1.0 / (rrf_k + rank + 1)
            for rank, bid in enumerate(f):
                sc[bid] = sc.get(bid, 0.0) + 1.0 / (rrf_k + rank + 1)
            if not sc:
                continue
            # 字面加权（模拟 rag_core 的 LITERAL_BOOST）
            if boost != 1.0:
                toks = [t for t in c["q"] if False]  # 占位：下面用简单子串
                qt = c["q"]
                for bid in list(sc):
                    t = texts_by_id.get(bid, "")
                    if any(len(x) > 1 and x in t for x in (qt[:6],)):
                        sc[bid] *= boost
            ranked = sorted(sc.items(), key=lambda x: -x[1])[:10]
            gold = c["gold"]
            rank = None
            for r, (bid, _s) in enumerate(ranked):
                if bid == gold:
                    rank = r + 1
                    break
            lv = by_lv.setdefault(c["level"], {"n": 0, "r1": 0, "r5": 0, "r10": 0, "mrr": 0.0})
            for d in (agg, lv):
                d["n"] += 1
                if rank:
                    if rank <= 1: d["r1"] += 1
                    if rank <= 5: d["r5"] += 1
                    if rank <= 10: d["r10"] += 1
                    d["mrr"] += 1.0 / rank
        if agg["n"]:
            results.append({
                "cand": cand, "rrf_k": rrf_k, "boost": boost,
                "R@1": agg["r1"]/agg["n"], "R@5": agg["r5"]/agg["n"],
                "R@10": agg["r10"]/agg["n"], "MRR": agg["mrr"]/agg["n"],
                "n": agg["n"],
            })
    return results


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-item", type=int, default=6)
    a = ap.parse_args()

    con = sqlite3.connect(str(DB))
    con.row_factory = sqlite3.Row

    ids, D, cases, Q, model = encode(con)
    print()

    max_cand = max(CAND_GRID)
    t0 = time.time()
    vec_rows = vec_topk(D, Q, max_cand)
    print(f"  向量检索到 {max_cand} 条/查询  {time.time()-t0:.1f}s")
    t0 = time.time()
    fts_rows = fts_topk(con, cases, max_cand)
    hit_any = sum(1 for r in fts_rows if r)
    print(f"  FTS 检索到 {max_cand} 条/查询  {time.time()-t0:.1f}s"
          f"  （有命中的查询 {hit_any}/{len(cases)}）")

    texts_by_id = {r["id"]: r["text"] for r in
                   con.execute("SELECT id, text FROM content_block")}

    print(f"\n  网格 {len(CAND_GRID)}×{len(K_GRID)}×{len(BOOST_GRID)}"
          f" = {len(CAND_GRID)*len(K_GRID)*len(BOOST_GRID)} 组合…")
    res = evaluate_grid(ids, cases, vec_rows, fts_rows, texts_by_id)
    con.close()

    out = HERE / "calibrate_result.json"
    out.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")

    # 1) cand 的边际影响（固定 rrf_k=60, boost=1.0）
    print("\n  === A. 候选池 cand 的影响（rrf_k=60, boost=1.0）===")
    print(f"  {'cand':>6}{'R@1':>9}{'R@5':>9}{'R@10':>9}{'MRR':>9}")
    for r in res:
        if r["rrf_k"] == 60 and r["boost"] == 1.0:
            print(f"  {r['cand']:>6}{r['R@1']:>9.4f}{r['R@5']:>9.4f}"
                  f"{r['R@10']:>9.4f}{r['MRR']:>9.4f}")

    # 2) rrf_k 的影响（cand=64, boost=1.0）
    print("\n  === B. RRF k 的影响（cand=64, boost=1.0）===")
    print(f"  {'k':>6}{'R@1':>9}{'R@5':>9}{'R@10':>9}{'MRR':>9}")
    for r in res:
        if r["cand"] == 64 and r["boost"] == 1.0:
            print(f"  {r['rrf_k']:>6}{r['R@1']:>9.4f}{r['R@5']:>9.4f}"
                  f"{r['R@10']:>9.4f}{r['MRR']:>9.4f}")

    # 3) boost 的影响（cand=64, rrf_k=60）
    print("\n  === C. LITERAL_BOOST 的影响（cand=64, rrf_k=60）===")
    print(f"  {'boost':>6}{'R@1':>9}{'R@5':>9}{'R@10':>9}{'MRR':>9}")
    for r in res:
        if r["cand"] == 64 and r["rrf_k"] == 60:
            print(f"  {r['boost']:>6}{r['R@1']:>9.4f}{r['R@5']:>9.4f}"
                  f"{r['R@10']:>9.4f}{r['MRR']:>9.4f}")

    best = max(res, key=lambda r: (r["R@1"], r["MRR"]))
    print(f"\n  === 最优组合（按 R@1）===")
    print(f"    cand={best['cand']}  rrf_k={best['rrf_k']}  boost={best['boost']}")
    print(f"    R@1={best['R@1']:.4f}  R@5={best['R@5']:.4f}  "
          f"R@10={best['R@10']:.4f}  MRR={best['MRR']:.4f}")
    cur = [r for r in res if r["cand"] == 32 and r["rrf_k"] == 60 and r["boost"] == 2.5]
    if cur:
        c = cur[0]
        print(f"\n  当前线上配置 cand=32 rrf_k=60 boost=2.5：")
        print(f"    R@1={c['R@1']:.4f}  R@10={c['R@10']:.4f}  MRR={c['MRR']:.4f}")
        print(f"    提升 R@1 {(best['R@1']-c['R@1'])*100:+.2f}pt  "
              f"R@10 {(best['R@10']-c['R@10'])*100:+.2f}pt")
    print(f"\n  结果存 {out.name}")


if __name__ == "__main__":
    main()
