#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
keywords —— 关键词二部图（KET-RAG 的 Keyword-RAG 的落点）

论文依据
    KET-RAG (KDD 2025) 指出完整 KG-RAG 的索引成本过高（HotpotQA 3.2MB 需 $21，
    5GB 法律案约 $33K），于是用 **text-keyword 二部图** 作为「完整三元组图」的
    轻量替代：从全部块建 keyword ↔ chunk 的边，检索时在二部图上模仿
    KG-RAG 的局部搜索。实测在多数场景拿到大部分收益。

为什么这对本项目特别合适
    现在的 topics 是 LLM 自由生成的 —— 322 个词里 93% 只出现一次，不成结构。
    关键词来自【文本本身】：同一个词就是同一个词，天然收敛，
    而且零 LLM 成本。它补的正是「主题词不收敛」这个地基问题。

与现有三路的关系（不是替代）
    · 向量路   语义相似（模糊匹配）—— 说法不同也能命中
    · FTS 路   字面匹配（BM25）—— 精确词命中但无扩展
    · 关键词二部图  词的共现结构 —— 「哪些块共享同一个词」，
                    可以顺着关键词找到它散落在哪些块里（这是 FTS 单次匹配
                    做不到的：FTS 返回「包含该词的块」，二部图还能返回
                    「与该词共现的其他词所关联的块」，即 KET-RAG 说的
                    「模仿 KG-RAG 的局部搜索」）

与 GraphRAG 的对应
    KET-RAG 的三层粒度 keywords / entities / text chunks
    本项目对应        keywords / topics（弱） / content_block
    → 补上 keywords 这一层，粒度结构才完整
"""

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


import json
import math
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent

# 停用词（中文高频虚词 + 常见语气词）。不做重依赖 —— jieba 已够。
STOP = set("""
的 了 是 在 我 有 和 就 不 人 都 一 一个 上 也 很 到 说 要 去 你 会 着 没有 看 好
自己 这 那 它 他 她 们 这个 那个 什么 怎么 为什么 因为 所以 但是 而且 然后
可以 这样 那样 时候 现在 还是 已经 就是 如果 只是 这样 那样 这些 那些
吧 呢 啊 哦 嗯 呀 吗 嘛 哈 诶 唉 喂 嘿 呜 嗷 哇 哎
一个 一些 一样 一直 完全 不存在 可能 应该 或者 以及 同时 其实 真的 确实
非常 特别 比较 更加 最好 第一 第二 最后 开始 结束 部分 方面 情况 问题
内容 视频 事情 东西 地方 时间 方式 方法 结果 原因 意思 感觉 觉得 知道
the a an and or but if of to in on at for with is are was were be been
this that these those it its as by from not no yes you your we our they
""".split())


def _tok(text: str) -> list:
    """分词 + 去停用词 + 过滤单字/纯数字"""
    from bili_digest.schema.core_schema import _tokenizer
    out = []
    for w in _tokenizer().cut(text or ""):
        w = w.strip().lower()
        if len(w) < 2:
            continue
        if w in STOP:
            continue
        if re.fullmatch(r"[\d\W_]+", w):
            continue
        out.append(w)
    return out


def ensure_table(con) -> None:
    con.executescript("""
    CREATE TABLE IF NOT EXISTS keyword (
        term     TEXT PRIMARY KEY,
        df       INTEGER DEFAULT 0,     -- 文档频率（出现在多少个块里）
        n_blocks INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS keyword_block (
        term     TEXT NOT NULL,
        block_id INTEGER NOT NULL,
        tf       INTEGER DEFAULT 1,     -- 该块内出现次数
        weight   REAL DEFAULT 1.0,      -- tf-idf
        PRIMARY KEY (term, block_id)
    );
    CREATE INDEX IF NOT EXISTS idx_kb_term ON keyword_block(term);
    CREATE INDEX IF NOT EXISTS idx_kb_block ON keyword_block(block_id);
    """)


def build(con, kinds=("subtitle", "subtitle_seg", "danmaku", "comment", "meta"),
          min_df: int = 2, max_df_ratio: float = 0.02, verbose: bool = True,
          edges: bool = False) -> dict:
    """从 content_block 抽关键词并建二部图

    min_df        只保留出现在 ≥N 个块里的词（单次词不成结构，同 topics 的口径）
    max_df_ratio  出现在超过该比例的块里的词视为无判别力，丢弃
                  （对应 TF-IDF 的 IDF 退化：几乎所有块都有的词信息量为零）

                  ★ 默认从 0.5 改成 0.02。原来那个 0.5 是【死的】——
                  全库 147k 块，最高频的词「回复」也只占 12%，永远够不着 0.5，
                  于是泛词从未被滤过。实测共现扩展被污染：
                    hook     共现 top-4: 我们(25), 里面(17), 比如说(17), 一下(17)
                    frida    共现 top-4: hook, 安装, python, 我们
                  改 0.02 后（只滤 8 个词）：
                    hook     共现 top-4: 里面, 比如说, frida, 调用
                    frida    共现 top-4: hook, 安装, python, 之后
                  注：0.02 仍留下「里面」「比如说」这类字幕口语词，
                  要彻底清需要更高阈值（0.01 滤 30 词）或单独的停用词表。
    """
    ensure_table(con)
    con.execute("DELETE FROM keyword")
    con.execute("DELETE FROM keyword_block")

    # ① 逐块分词，累计 df / tf
    df = Counter()
    per_block = {}          # block_id → Counter(term)
    qmarks = ",".join("?" * len(kinds))
    rows = con.execute(
        f"SELECT id, text FROM content_block WHERE kind IN ({qmarks})", kinds).fetchall()
    n_blocks = len(rows)
    if verbose:
        print(f"  扫描 {n_blocks} 个块…")
    for r in rows:
        toks = _tok(r["text"])
        if not toks:
            continue
        c = Counter(toks)
        per_block[r["id"]] = c
        for t in c:
            df[t] += 1

    # ② 过滤：太罕见（不成结构）与太普遍（无判别力）
    max_df = int(n_blocks * max_df_ratio)
    kept = {t: d for t, d in df.items() if d >= min_df and d <= max_df}
    if verbose:
        print(f"  词表：{len(df)} → 保留 {len(kept)}"
              f"（丢弃 df<{min_df} 的 {sum(1 for d in df.values() if d < min_df)}，"
              f"df>{max_df} 的 {sum(1 for d in df.values() if d > max_df)}）")

    # ③ 写 keyword
    #
    # ★ n_blocks 原本写的是 `n_blocks` 这个局部变量 —— 那是【扫描的总块数】，
    #   于是 53691 个词的该列全部等于总块数（实测 144953），而 df 之和本应
    #   只有约 99 万。列名意为「该词覆盖多少块」，正确值就是 d（df）。
    #
    # 这个错不报错、也不影响任何功能（全项目没有读者读这一列），
    # 只有在「按 n_blocks 排序看高频词」时会看到一堆词覆盖 98.3% 块的荒唐结果。
    # 已改为写 d —— 与 df 同义，保留该列只为兼容既有表结构。
    con.executemany("INSERT OR REPLACE INTO keyword(term,df,n_blocks) VALUES(?,?,?)",
                    [(t, d, d) for t, d in kept.items()])

    # ④ 写 keyword_block（tf-idf 权重）—— 按需
    #
    # 默认不写。这张表是「词 × 块」的全量边（实测 2026-11-25：238 万行 / 22 MB；
    # 旧注释写的「97 万行 / 45 MB」是换嵌入模型之前的读数，块从 44.1 万涨上来后
    # 边也跟着涨。行数涨了 2.4 倍而字节反而少了，说明旧读数那 45 MB 里
    # 除表本身还含了别的东西 —— 所以两个新数都是当场量的）
    # 而它的三个消费者全在默认路径之外：
    #   · keywords.search 的一跳扩展   —— 只经 kw_weight>0 启用，而默认是 0
    #   · community 的共现图          —— community 表没有下游读者
    #   · topics.coherence_report     —— 只被测试调用
    # 检索本身不用它：query_terms 的 IDF 读的是 keyword.df。
    #
    # 所以要跑现成的那三个能力时显式传 edges=True。
    batch = []
    if edges:
        for bid, c in per_block.items():
            for t, tf in c.items():
                if t not in kept:
                    continue
                # 子线性 tf + 平滑 idf（经典 BM25 前的 TF-IDF 形式）
                w = (1 + math.log(tf)) * math.log((n_blocks + 1) / (df[t] + 1))
                batch.append((t, bid, tf, round(w, 4)))
        con.executemany(
            "INSERT OR REPLACE INTO keyword_block(term,block_id,tf,weight) VALUES(?,?,?,?)",
            batch)
    # 记下「这次建图扫了多少块」—— 它是「是否该重建」的唯一基线。
    #
    # ★ 此前这个基线【只有读，没有任何写入】：
    #     graph/refresh.py:100 与 quality/check_index.py:213 都读它，
    #     但没有任何代码写它 —— 之前能工作纯粹是因为手工写过一次。
    #   于是建完图之后 refresh 仍然认为「不新鲜」，每次都走重建（42 秒）。
    con.execute("INSERT OR REPLACE INTO meta_kv(k,v) VALUES('kw_block_total',?)",
                (str(n_blocks),))
    con.commit()
    if verbose:
        if edges:
            print(f"  二部图：{len(kept)} 词 × {len(batch)} 条边")
        else:
            print(f"  词表：{len(kept)} 词（未建边；需要时加 edges=True）")
    return {"terms": len(kept), "edges": len(batch), "blocks": n_blocks,
            "edges_written": edges}


def search(con, query: str, k: int = 128, expand: bool = True,
           min_ratio: float = 0.45, min_term_hit: float = 0.34) -> list:
    """在关键词二部图上检索

    expand=True 时做「模仿 KG-RAG 局部搜索」的一跳扩展：
      命中关键词 → 找与它共现的其他词 → 返回那些词关联的块
    （这是 FTS 做不到的 —— FTS 只返回「包含该词的块」）

    两道门槛，用来实现「无结果」这个概念：
      min_term_hit  查询里至少要有该比例的词能命中词表。
                    命中率太低 → 视为「库里没有」→ 返回空。
                    为什么需要：纯关键词匹配没有「无结果」的概念 ——
                    「一个不存在的词zzz」也会命中若干块（查询里总有
                    通过了 df 过滤的词），用户分不清真命中与假命中。
      min_ratio     低于最高分该比例的结果丢弃（相对门槛）。

    返回 [(block_id, score)]，score 已归一化到 0~1 便于与其他路融合。
    """
    terms = _tok(query)
    if not terms:
        return []
    qmarks = ",".join("?" * len(terms))
    # ① 直接命中
    scores = defaultdict(float)
    hit_terms = set()
    for r in con.execute(
            f"SELECT term, block_id, weight FROM keyword_block "
            f"WHERE term IN ({qmarks})", terms):
        scores[r["block_id"]] += r["weight"]
        hit_terms.add(r["term"])

    # 门槛一：命中的查询词占比太低 → 视为无结果
    if len(hit_terms) / len(terms) < min_term_hit:
        return []

    # ② 一跳扩展：与命中词共现频繁的其他词
    if expand and hit_terms:
        co = defaultdict(int)
        hm = ",".join("?" * len(hit_terms))
        for r in con.execute(
                f"SELECT a.block_id FROM keyword_block a "
                f"JOIN keyword_block b ON b.block_id=a.block_id "
                f"WHERE a.term IN ({hm}) AND b.term NOT IN ({hm})",
                list(hit_terms) + list(hit_terms)):
            co[r["block_id"]] += 1
        # 只在共现足够强时并入（避免噪声扩散）
        if co:
            mx = max(co.values())
            for bid, n in co.items():
                if n >= max(2, mx * 0.3):
                    scores[bid] += 0.3 * n

    if not scores:
        return []
    mx = max(scores.values())
    # 门槛二：相对分数门槛
    out = [(bid, s) for bid, s in sorted(scores.items(), key=lambda x: -x[1])
           if s >= mx * min_ratio][:k]
    return [(bid, s / mx) for bid, s in out]


def stats(con, top: int = 20) -> dict:
    ensure_table(con)
    n_term = con.execute("SELECT COUNT(*) n FROM keyword").fetchone()[0]
    n_edge = con.execute("SELECT COUNT(*) n FROM keyword_block").fetchone()[0]
    print(f"  关键词 {n_term} · 边 {n_edge}")
    print(f"\n  文档频率最高的词（判别力低，已被 max_df 限制）:")
    for r in con.execute("SELECT term, df FROM keyword ORDER BY df DESC LIMIT ?", (top,)):
        print(f"    {r['df']:>6}  {r['term']}")
    print(f"\n  连接块最多的词（结构中心）:")
    for r in con.execute("""SELECT term, COUNT(*) n FROM keyword_block
                            GROUP BY term ORDER BY n DESC LIMIT ?""", (top,)):
        print(f"    {r['n']:>6}  {r['term']}")
    return {"terms": n_term, "edges": n_edge}


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="关键词二部图")
    ap.add_argument("--build", action="store_true")
    ap.add_argument("--edges", action="store_true",
                    help="同时物化 keyword_block 边（约 238 万行 / 22 MB，"
                         "只在用 kw_weight 或 community 时需要）")
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--search", help="试搜一个查询")
    ap.add_argument("--min-df", type=int, default=2)
    a = ap.parse_args()

    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB
    con = connect(DB)
    con.row_factory = __import__("sqlite3").Row

    # ★ 不带任何参数时不能静默退出（2026-11-04 修）。
    #
    #   踩到的形态：health 的「关键词基线」WARN 提示「跑
    #   python -m bili_digest.retrieve.keywords」，而那个命令不带 --build
    #   就什么都不做、退出码 0、零输出 —— 照做的人会以为「跑过了」，
    #   而基线一次都没更新。
    #
    #   **「提示的命令跑不出结果」比「不提示」更糟** —— 它制造了一个
    #   「我已经修过了」的假象。
    if not (a.build or a.stats or a.search):
        print("  用法（至少给一个）：")
        print("    --build     重建词表与二部图（会更新 meta_kv 的 kw_block_total 基线）")
        print("    --edges     同时物化 keyword_block 边（约 238 万行 / 22 MB）")
        print("    --stats     看当前词表统计")
        print("    --search X  试搜一个查询")
        con.close()
        return 2
    if a.build:
        r = build(con, min_df=a.min_df, edges=a.edges)
        print(f"  {r}")
    if a.stats:
        stats(con)
    if a.search:
        hits = search(con, a.search, k=10)
        print(f"\n  搜「{a.search}」→ {len(hits)} 块")
        for bid, s in hits:
            row = con.execute("SELECT kind, text FROM content_block WHERE id=?",
                              (bid,)).fetchone()
            if row:
                print(f"    {s:.3f} [{row['kind']}] {str(row['text'])[:60]}")
    con.close()


if __name__ == "__main__":
    main()
