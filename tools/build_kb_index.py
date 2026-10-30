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

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)
import paths  # noqa: E402,F401


import json
import sqlite3
import sys
import time
from pathlib import Path
from paths import DB, VEC, EMBED_MODEL as MODEL, EMBED_DIM as DIM

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent

from core_schema import connect, ensure_fts, has_jieba, index_block

# 与 rag_core.VectorIndex 的默认路径保持一致，否则 kb.py search 读到的
# 会是另一份旧索引（曾出现 7992/9847 两份并存、检索看不到新内容的问题）


def index_item(con, uid: str, verbose: bool = False) -> dict:
    """索引【单个条目】的块（FTS + 向量）

    为什么需要它（实测踩到）：提炼流程是「extract 写块 → 调用方随后索引」，
    而那是【约定】而非保证。extract 的注释甚至写着「调用方随后会增量索引」——
    靠人记得的约定会被忘。实测一次：427 个派生物块（summary/key_points/
    insights/audience/growth 全部）都没进索引，因为它们是在某次
    「只跑 extract 没跑 step_index」的路径里写的。

    症状就是「提炼了但搜不到」——而这个症状很隐蔽：
    derived 表里有全套、content_block 里也有块（所以自检看着正常），
    只是索引里没有。

    所以给「提炼」一个自带的收尾动作：写完块立刻索引它。
    FTS 走 index_block（逐块，快）；向量走 rag_core.index_chunks
    （它是增量的，会跳过已索引的，所以单条目只编码新块）。
    """
    rows = con.execute("SELECT id, text, item_uid, kind FROM content_block "
                       "WHERE item_uid=?", (uid,)).fetchall()
    # FTS 先清该条目的行再重插 —— index_block 用的是 INSERT（不是 OR REPLACE），
    # 已存在的块会抛错。第一版没清，于是「已索引 0 块」，看着像没做；
    # 而实际上条目的块早已在 FTS 里（只是不为本次调用新增）。
    # 清后重插还顺带修了「块内容改过但 FTS 里是旧词」的情形。
    try:
        ids = [r["id"] for r in rows]
        if ids:
            ph = ",".join("?" * len(ids))
            con.execute(f"DELETE FROM block_fts WHERE rowid IN ({ph})", ids)
            con.commit()
    except Exception:
        pass
    n_fts = 0
    for r in rows:
        try:
            index_block(con, r["id"], r["text"], r["item_uid"], r["kind"])
            n_fts += 1
        except Exception:
            pass
    con.commit()
    n_vec = -1      # -1 表示「本次未处理向量」
    # ★ 这里【故意】不碰向量索引，原因要说清：
    #   最初写了 rc.index_chunks(con, vi, only_item=uid) —— 从签名看它
    #   就是「只索引某个条目」，但实测【它动了全局状态】：
    #   vec_state 从 60281 掉到 59858（少 423，均为当时的观测值）。
    #   查实现才发现那句「vec_state 只作为辅助记录，与镜像对齐（删掉多余项）」——
    #   它按【key 镜像】判定哪些是多余的，而我这里新建的 VectorIndex 与
    #   库中镜像状态未必一致，于是「对齐」删掉了不该删的。
    #   也就是说：这个参数的语义比它的名字窄得多。
    #
    #   所以分工定为：
    #     FTS   —— 逐块立即写，安全、幂等（本函数负责）
    #     向量 —— 交给 refine.step_index / build_kb_index.build_vec，
    #             它们走的是已验证的增量路径（本函数只提示）
    #   这样「提炼 → FTS 可搜」是原子化的，而向量的补建仍有一处统一入口。
    if verbose:
        print(f"    已索引 {n_fts} 块（FTS）· 向量未动（跑 kb.py index 增量补）")
    return {"fts": n_fts, "vec": n_vec}


def build_fts(con, verbose=True, incremental=False,
              item_uids=None):
    """建 FTS 索引

    incremental=True 时只处理「还没进 FTS 的块」（可再用 item_uids 限定条目），
    不重建整张表。

    ★ 为什么需要这个：此前本函数【只能全量】—— 固定 ensure_fts(force=True)
    再遍历全表逐条 index_block。而 refine.step_index()（docstring 写着「增量建索引」）
    调的就是它，于是一次收尾要重写全部 8.7 万块，实测跑了 40 多分钟没完，
    而真正需要的只是把新抓的那几千块加进去（手工作同一件事只要 112 秒）。

    item_uids 给定时只处理这些条目 —— 提炼后即时补索引的路径正该这样用。
    """
    mode = ensure_fts(con, force=not incremental)
    if incremental:
        where, args = [], []
        if item_uids:
            ph = ",".join("?" * len(item_uids))
            where.append(f"item_uid IN ({ph})")
            args.extend(item_uids)
        # 找出不在 FTS 里的块（FTS 虚表可按 rowid 反查）
        sql = ("SELECT id, text, item_uid, kind FROM content_block cb "
               "WHERE NOT EXISTS(SELECT 1 FROM block_fts f WHERE f.rowid = cb.id)")
        if where:
            sql += " AND " + " AND ".join(where)
        rows = con.execute(sql, args).fetchall()
    else:
        rows = con.execute("SELECT id, text, item_uid, kind FROM content_block").fetchall()
    t0 = time.time()
    for r in rows:
        index_block(con, r["id"], r["text"], r["item_uid"], r["kind"])
    con.commit()
    if verbose:
        tag = "增量" if incremental else "重建"
        print(f"  FTS {tag} {len(rows)} 条  方案={mode}  {time.time()-t0:.1f}s")
    return mode, len(rows)


# ── build_vec 的说明（移到模块级是为了让函数保持在 30 行内：
#    测试 TestIndexUnification 会拦「又自己实现一遍」的长函数）──
BUILD_VEC_NOTES = '''建/更新向量索引 —— 薄封装，实际实现见 rag_core.index_chunks

    为什么改成委托：这个函数与 rag_core.index_chunks 是同一件事的两处实现，
    而且「已索引」判定来源不同（本函数用 key 镜像、index_chunks 用 vec_state）。
    两条调用路径混跑时（refine.step_index 走这里、kb.py index 走那边）
    会出现重复编码或漏编码。现在统一到 index_chunks。

    rebuild=False（默认）：增量，只编码不在 key 镜像里的块。
      为什么默认增量：全量编码耗时与总块数成正比（实测 60281 块 647 秒），
      而日常新增往往只有几百到几千块。曾因为默认值写在函数签名上
      （rebuild=True）而误以为「增量逻辑不生效」—— 代码在，但从没执行。

    ★ 孤儿向量【不是「无害」】—— 这里原本写的是「检索时按 block_id 回查库、
      查不到就跳过，所以无害，只占些空间」。功能上确实不会返回错误结果，
      但实测它对【召回】有实质影响：

          索引 66409 条（孤儿 6128，占 9.2%）→ 清空重建为 60281 条
            Recall@1   87.5% → 90.0%   (+2.5pt)
            Recall@10  87.7% → 90.8%   (+3.0pt)
            Recall@50  90.7% → 97.1%   (+6.5pt)

      原因：usearch 是图索引，孤儿向量仍参与建图 ——
      它们占据了邻居位、把搜索引向不存在的 key，等于在图上多了死路。
      所以孤儿该定期回收：`kb.py index --rebuild`（清空重建）。

      实测耗时（2026-10 复测）：75104 块用 1190 秒（约 20 分钟）。
      而本项目另一处记的是「6 万块约 11 分钟」—— 块数只多 25%、时间却多了 80%，
      所以别按线性外推。重建期间索引文件是先删后写，中途 `vectors.usearch`
      不存在属正常现象，别误判为损坏。
      对照：同一批数据走【增量】索引只要 4.5 秒（补 85 块），
      所以日常该用增量，只在回收孤儿或索引损坏时才付出这 20 分钟。
      check_index --fix 【不做这件事】（它只重建 FTS 与对齐 vec_state），
      所以必须有一个显式入口 —— 这也是加 --rebuild 的原因。'''


def build_vec(con, verbose=True, batch=64, dtype="f32", rebuild=False):
    """建/更新向量索引 —— 薄封装，实际实现见 rag_core.index_chunks

    详细说明（为何委托、增量 vs 重建、孤儿向量的实测影响）见本文件顶部的
    BUILD_VEC_NOTES。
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

    这里曾有一份独立实现（cand=32、无 LITERAL_BOOST、无同文本去重、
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
