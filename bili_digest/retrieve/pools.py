# -*- coding: utf-8 -*-
"""pools —— 按 provenance 分池检索（federated search over provenance pools）

为什么需要（2026-11-04）：

可搜池 218,964 块里，正文（subtitle_seg）只 3,637 = **1.66%**，
而观众反应（comment + danmaku）占 96.2%。实测：

```
k=128  -> comment 72 / danmaku 56 / subtitle_seg 0
k=2000 -> comment 1204 / danmaku 750 / subtitle_seg 0
```

**候选池拉大 15 倍，正文仍然一条都进不来。**

理论解释（filtered ANN 的连通性判据）：
```
G[X_P] 保持连通的必要条件是  M  >~ log(n) / s
  n = 218,964 · s = 1.66% · M = 32
  需要 M = 741 ~ 1066，实际 32 —— 差 23~33 倍
-> 不是「候选排得靠后」，是「greedy search 走不到那片子图」
-> 所以 candidate_k 拉多大都只在同一片连通区里捞反应类块
```

而 post-filter（拉 k -> 内存滤）在低选择性时的失效是文献明说的：
「recall collapses at low s — the candidate list may contain ZERO eligible points」。

解法不是换索引库，是【分池】：
```
池内 s = 100% -> 判据变成 M >~ log(3637)/1.0 = 8.2，而 M=32 够
```

而这不是新算法 —— 它就是 **federated search / multi-index + rank fusion**，
公式是本项目已经在用的 RRF（Cormack et al., SIGIR 2009）：
    RRF(d) = sum_over_r  1 / (k + rank_r(d))      k = 60
分池只是把 R 从「向量 + FTS」两路，扩成「四池 + FTS」五路 —— **公式不变**。

★ 与「小类目直查」的区别（本项目实测过 CP@10 0.9060 -> 0.2599 的那次）：
  那次是把 primary 的命中【无条件插到最前段】—— 那是插队，用位置。
  这里是各池各自排名，按 1/(60+rank) 累加 —— 那是融合，用分数。
  **primary 第 1 名 = 1/61，和 reaction 第 1 名同分，真正参与比较。**

★ top-k 分配为什么不需要「配额公式」：
  primary 3,637 · derived 3,693 · context 930 —— 三个小池【全量算余弦】是毫秒级
  （3637 x EMBED_DIM 维 = 毫秒级 flops），所以每个池都能拿满自己的 top-k。
  只有 reaction 210,704 必须走 HNSW + candidate_k。
  而按比例的配额（PM-2：1.7% x 128 = 2 条）等于没做。
"""

import os as _os
import sqlite3

import numpy as np

# 每个池收哪些 kind。
# 注意 subtitle 不在这里 —— 它已出池（和 subtitle_seg 重叠 99%，只做时间定位）。
POOLS = (
    ("primary", ("subtitle_seg", "body")),
    ("derived", ("summary", "key_points", "insights", "seg_summary",
                 "annotation", "growth")),
    ("context", ("meta",)),
    ("reaction", ("comment", "danmaku")),
)

# 池的权重 —— 表达「这类内容有多可信」，**不是「它有多少条」**。
# 正文是作者说的，评论是观众说的，前者更该排前面。
# 而现在的 KIND_WEIGHT 是在 RRF 【之后】乘的 —— primary 根本进不了候选池，
# 乘什么都白搭。分池后池内先各自排名，权重才真正生效。
# ★ 权重的判据是「这一路对什么查询可靠」，不是「这类内容有多可信」。
#
#   第一版按「可信度」给（primary 1.0 > deraved 0.8 > reaction 0.4），
#   实测立刻错：「CIDR 是什么」的 primary 池 top-3 是「GPU 商业模式 / AI 总结 /
#   THINKPAD」，而 FTS 路是对的「CIDR不再区分ABC类 用斜线写前缀长度」——
#   却因为 FTS 权重 0.9 < primary 1.0 被压在第 4 位。
#
#   根因：**三个小池的向量路对精确术语不可靠**（向量抓不住 "CIDR" 这个词面），
#   而池权重会放大池内的错误排名。所以：
#     fts       最高 —— 精确术语与专有名词的主力，且它能按 kind 过滤
#     primary   次高 —— 正文，但只在「查询是自然语句」时准
#     derived   再降 —— 摘要是二次转述
#     context   低   —— meta 只有标题+简介
#     reaction  最低 —— 观众反应是补充，不是答案
#
#   ★ 第二版（fts 1.3 -> 0.9，primary 0.7 -> 1.0）：上一版实跑抓到
#     「Frida」这个短查询的 top-10 里 fts 占 9 条、primary 0 条 ——
#     分池刚解决「被 comment 挤掉」，又被 FTS 从上面压住。
#     而按「证据强度」排，primary（作者原话）本就该高于 fts（词面匹配）：
#     词面匹配的价值是「锁定精确术语」，不是「判定哪块更该排前面」。
#
#   ⚠ 两个版本都**没有评测集验证过** —— 实测 fragment 80 个查询上
#     ΔnDCG +0.0029 / ΔCP -0.0294，而 MDE 是 0.063：
#     **这组数据分不出差别，而 CP 的方向还是负的。**
#     下一次改权重之前，先想清楚「要测什么」——nDCG 测不出角色分布，
#     而分池的收益恰恰在角色分布上。
POOL_WEIGHT = {"fts": 0.9, "primary": 1.0, "derived": 0.7,
               "context": 0.45, "reaction": 0.3}

# 实验开关：KB_POOL_EQUAL=1 时所有池权重 = 1.0，用来验证「手工权重到底有没有用」。
if (_os.environ.get("KB_POOL_EQUAL") or "") == "1":
    POOL_WEIGHT = {k: 1.0 for k in POOL_WEIGHT}

# 判定一个池要不要「全量算」。超过这个数就走 HNSW。
BRUTE_MAX = 20000


class PoolIndex:
    """四池检索器。

    小池（primary / derived / context）在构造时把向量拉成矩阵，查询时一次矩阵乘；
    大池（reaction）走现有 HNSW。构造成本：约 8,300 次 idx.get()，实测 < 2 秒。
    """

    def __init__(self, con: sqlite3.Connection, vindex):
        self.con = con
        self.vi = vindex
        self.mats = {}      # 池名 -> (ids array, 归一化向量矩阵)
        self.big = {}       # 池名 -> 该池的 kind 列表（走 HNSW 的）
        for name, kinds in POOLS:
            ph = ",".join("?" * len(kinds))
            ids = [r[0] for r in con.execute(
                "SELECT id FROM content_block WHERE kind IN (%s)" % ph, kinds)]
            if not ids:
                continue
            if len(ids) > BRUTE_MAX:
                self.big[name] = list(kinds)
                continue
            vecs = []
            keep = []
            for bid in ids:
                try:
                    v = np.asarray(vindex.idx.get(int(bid)), dtype=np.float32).ravel()
                except Exception:
                    continue        # 该块还没进索引（新增块），跳过
                n = float(np.linalg.norm(v))
                if n <= 0:
                    continue
                vecs.append(v / n)
                keep.append(bid)
            if vecs:
                self.mats[name] = (np.asarray(keep, dtype=np.int64),
                                   np.vstack(vecs))

    def stats(self) -> dict:
        return {name: (len(v[0]) if name in self.mats else -1)
                for name, _ in POOLS for v in [self.mats.get(name, self.big.get(name))]}

    def search(self, query: str, qv, per_pool: int = 8, rrf_k: int = 60) -> list:
        """各池独立召回 + FTS 一路 -> RRF 融合。返回 [{block_id, pool, rank, score}]

        ★ 为什么必须带 query（2026-11-04 实测）：第一版只有「四池向量矩阵乘」，
          结果「CIDR 是什么」的 primary 池 top-3 是「GPU / AI 总结 / ThinkPad」——
          而全池 hybrid 的 top-1 是对的那条「CIDR不再区分ABC类 用斜线写前缀长度」。
          **分池本身没错，错在只有向量这一路** —— 「CIDR」这种精确术语靠 FTS
          的词面匹配，纯向量抓不住。所以 FTS 是第五路，不是可选项。

        qv 需已归一化（维度由 paths.EMBED_DIM 决定）。
        """
        qv = np.asarray(qv, dtype=np.float32).ravel()
        n = float(np.linalg.norm(qv))
        if n <= 0:
            return []
        qv = qv / n
        fused = {}
        for name, _ in POOLS:
            if name in self.mats:
                ids, mat = self.mats[name]
                sims = mat @ qv
                k = min(per_pool, len(ids))
                top = np.argpartition(-sims, k - 1)[:k] if k < len(ids) else np.arange(len(ids))
                top = top[np.argsort(-sims[top])]
                ranked = [(int(ids[i]), float(sims[i])) for i in top]
            elif name in self.big:
                # 大池：走 HNSW，召回后按 kind 过滤（那是 post-filter，但这里它是对的 ——
                # 因为 reaction 占 96%，过滤掉之后仍然剩得下）。
                raw = self.vi.search(qv, k=max(per_pool * 20, 200), with_dist=True)
                kinds = set(self.big[name])
                cand = []
                for bid, dist in raw:
                    row = self.con.execute(
                        "SELECT kind FROM content_block WHERE id=?", (int(bid),)).fetchone()
                    if row and row[0] in kinds:
                        cand.append((int(bid), 1.0 - float(dist)))
                    if len(cand) >= per_pool:
                        break
                ranked = cand
            else:
                continue
            w = POOL_WEIGHT.get(name, 0.5)
            for rank, (bid, sim) in enumerate(ranked, 1):
                _fuse(fused, bid, name, rank, sim, w, rrf_k)
        # ── 第五路：FTS（精确词匹配）──
        # 不走池：它自己会按 kind 过滤，而且覆盖全部 kind。
        # 权重 0.9：略低于 primary 的 1.0，但高于 reaction —— 因为
        # 词面命中往往正是用户要的那个专有名词。
        try:
            from bili_digest.retrieve import retrieve as _rv
            for rank, h in enumerate(
                    _rv.retrieve(self.con, self.vi, query, granularity="block",
                                 top_k=max(per_pool * 3, 24)), 1):
                bid = h.get("id") or h.get("block_id")
                if bid:
                    _fuse(fused, int(bid), "fts", rank,
                          float(h.get("score") or 0),
                          POOL_WEIGHT["fts"], rrf_k)
        except Exception:
            pass
        return sorted(fused.values(), key=lambda x: -x["score"])


def _fuse(fused: dict, bid: int, pool: str, rank: int, sim: float,
          weight: float, rrf_k: int) -> None:
    """RRF 累加一条命中。同一块在多路出现就累加 —— 那才是融合。"""
    add = weight / (rrf_k + rank)
    cur = fused.get(bid)
    if cur is None:
        fused[bid] = {"block_id": bid, "pool": pool, "rank": rank,
                      "sim": round(float(sim), 4), "score": add}
    else:
        cur["score"] += add
        cur.setdefault("also", []).append(pool)