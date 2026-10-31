# -*- coding: utf-8 -*-
"""图邻居加分：打分函数与它的实测结论（**当前形态不成立**）

这不是检索链的一部分，是评估工具 —— 与 eval_retrieval 同类：只读库、只算指标。

要解决的问题
    graph.expand 只回答「谁和谁相连」，不回答「这个邻居对当前查询值多少分」。
    要把它接进检索，缺的是一个打分函数。

设计的打分函数
    boost(b) = alpha · w(edge) · decay^(d-1)        d ∈ {1, 2}，decay 默认 0.6
    final(b) = score(b) / max(score) + boost(b)
    只对【已在 top-k 里】的块加分，不新增候选 —— 集合不变，只改序。

实测结论（fragment 档 222 条查询，判定缓存固定，未发起新调用）
    ① 邻居确实常被召回：top-10 的 2~10 位里，一跳邻居占 14.0%，二跳占 17.3%，
       同条目占 36.4%，无关联 32.3%。加分能动的席位本来就有限；
       第 2 位之后存在「有一跳邻居且有证据」的查询只有 35/155。
    ② 信号存在但只在一跳、且只到「弱相关」：
         一跳   ev>=1 39.0%  ev==2 2.7%（n=195）
         二跳   ev>=1 14.1%  ev==2 0.7%（n=241）
         无关联 ev>=1 13.9%  ev==2 0.7%（n=1157）
       二跳与无关联没有差别 —— 图信号在第二跳就消失了。
       按边类型：wikilink 100%（n=9）· same_author 58.8%（n=17）·
       shared_tag 45.5%（n=22）· same_batch 35.0%（n=20）· shared_topic 31.0%（n=187）。
       除 shared_topic 外样本都太小，无法单独验证。
    ③ 加分实验（CP@10, rel>=2，基线 0.9076，n=222）：
         alpha      ΔCP强     ΔCP弱
         0.005    -0.0006   -0.0016   （σ(Δ)=0.0046，下限 0.0009）
         0.02     -0.0028   -0.0072
         0.05     -0.0144   -0.0236   （下限 0.0092，可检测为负）
         0.2      -0.0446   -0.0686   （下限 0.0196，可检测为负）
       一跳全置顶（保护第 1 名）-0.0198 —— 最好的加分幅度就是 0，等于不动。
    ④ 池内重排的理论上限（全知排序）+0.0879 —— 图拿到的是 0，不是其中一部分。

为什么不成
    CP 的相关门槛是「有部分答案及以上」，而一跳邻居达到这个门槛的只有 1.6%
    （基线 0.7%）。把 39% 弱相关的块上提，同时会把 61% 无关的块一起带上来，
    净效果为负。信号不是假的，是【粒度不对】：图连接指向「同话题」，不是「同答案」。

一条同型但不成立的近似
    给「同条目」的块加分能拿到 +3.6pt，但那是 fragment 评估集的构造产物 ——
    查询本身就是从该条目的一段截出来的。换到真实查询上不能外推，故不采用。
"""
import argparse
import statistics

from bili_digest import paths  # noqa: E402,F401

DEFAULT_DECAY = 0.6
ALPHAS = (0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.3)


def adjacency(con):
    """无向邻接表，取多重边里权重最大的一条：{item: {neighbor: weight}}"""
    adj = {}
    for r in con.execute("SELECT src, dst, weight FROM edge"):
        a, b, w = r[0], r[1], r[2]
        for x, y in ((a, b), (b, a)):
            cur = adj.setdefault(x, {})
            if w > cur.get(y, 0):
                cur[y] = w
    return adj


def distance_map(adj, seed, hops=2):
    """从种子条目出发的跳数：{item: 0|1|2}，不连通的不在表里"""
    seen = {seed: 0}
    frontier = [seed]
    for h in range(1, hops + 1):
        nxt = []
        for u in frontier:
            for v in adj.get(u, {}):
                if v not in seen:
                    seen[v] = h
                    nxt.append(v)
        frontier = nxt
    return seen


def boost_of(dmap, adj, seed, item, alpha, decay=DEFAULT_DECAY):
    """单块的加分：只在 1~2 跳内非零；同条目（d=0）不加分"""
    d = dmap.get(item)
    if d is None or d == 0 or d > 2:
        return 0.0
    return alpha * adj.get(seed, {}).get(item, 1.0) * (decay ** (d - 1))


def rerank(hits, adj, alpha, decay=DEFAULT_DECAY, protect_first=True):
    """在一个已经切好的候选列表内重排 —— 不增不减成员

    protect_first：第 1 名不再参与比较。理由是实测出来的 —— 允许加分越过
    第 1 名时，CP 会因为顶部块被顶掉而整块塌陷（一比一跳全置顶低 21pt）。
    """
    if not hits:
        return []
    seed = hits[0]["item_uid"]
    dmap = distance_map(adj, seed)
    mx = max((h.get("score") or 0) for h in hits) or 1.0
    scored = []
    for i, h in enumerate(hits):
        s = (h.get("score") or 0) / mx + boost_of(
            dmap, adj, seed, h["item_uid"], alpha, decay)
        scored.append((s, i, h))
    if protect_first:
        head = [x for x in scored if x[1] == 0]
        rest = sorted((x for x in scored if x[1] != 0), key=lambda x: (-x[0], x[1]))
        scored = head + rest
    else:
        scored.sort(key=lambda x: (-x[0], x[1]))
    return [x[2] for x in scored]


def load_rows(con, vindex, cache=None):
    """取查询 + 命中 + 判定；判定全部来自缓存时零 LLM 调用"""
    from bili_digest.retrieve import rag_core as rc
    from bili_digest.tools import block_criterion as bc
    from bili_digest.tools import eval_retrieval as ev

    cache = bc._load() if cache is None else cache
    labels = bc.full_labels(con, vindex)
    rows = []
    for q, gmap in labels.items():
        hits = rc.hybrid(con, vindex, q, top_k=10)
        if not hits or any((h.get("id") or h.get("block_id")) not in gmap for h in hits):
            continue
        pool = ev.collect_pool(con, vindex, q, [{}, {"recency": 0.3}], 10)
        seat = dict(zip([b for b, _t, _u in pool],
                        bc.judge_seat(q, [t for _b, t, _u in pool], cache)))
        rows.append({
            "q": q,
            "hits": hits,
            "g": [gmap[h.get("id") or h.get("block_id")] for h in hits],
            "seat": [seat.get(h.get("id") or h.get("block_id"), (None, None)) for h in hits],
        })
    return rows


def evaluate(rows, adj, alpha, decay=DEFAULT_DECAY, protect_first=True):
    """返回 (ΔCP 强相关, ΔCP 弱席位, σ(Δ), 返回条数变化)"""
    from bili_digest.tools import block_criterion as bc
    d_strong, d_weak, lens = [], [], []
    for r in rows:
        order = rerank(r["hits"], adj, alpha, decay, protect_first)
        gm = {h.get("id") or h.get("block_id"): g for h, g in zip(r["hits"], r["g"])}
        sm = {h.get("id") or h.get("block_id"): s for h, s in zip(r["hits"], r["seat"])}
        bid = [h.get("id") or h.get("block_id") for h in order]
        before = [x for x in r["g"]]
        after = [gm[b] for b in bid]
        d_strong.append(bc.context_precision(after, 10, 2) - bc.context_precision(before, 10, 2))
        w_before = [1 if (s[0] is not None and s[0] >= 1 and s[1] == 0) else 0 for s in r["seat"]]
        w_after = [1 if (sm[b][0] is not None and sm[b][0] >= 1 and sm[b][1] == 0) else 0 for b in bid]
        d_weak.append(bc.context_precision(w_after, 10, 1) - bc.context_precision(w_before, 10, 1))
        lens.append(len(bid) - len(r["hits"]))
    return (statistics.mean(d_strong), statistics.mean(d_weak),
            statistics.pstdev(d_strong), statistics.mean(lens))


def ceilings(rows, adj):
    """两种上限：全知重排（任何池内重排的天花板）与一跳全置顶"""
    from bili_digest.tools import block_criterion as bc
    base, oracle, promote = [], [], []
    for r in rows:
        g = r["g"]
        base.append(bc.context_precision(g, 10, 2))
        oracle.append(bc.context_precision(sorted(g, reverse=True), 10, 2))
        seed = r["hits"][0]["item_uid"]
        idx = [i for i in range(1, len(r["hits"]))
               if r["hits"][i]["item_uid"] in adj.get(seed, {})]
        rest = [i for i in range(1, len(r["hits"])) if i not in idx]
        promote.append(bc.context_precision([g[0]] + [g[i] for i in idx + rest], 10, 2))
    return (statistics.mean(base), statistics.mean(oracle) - statistics.mean(base),
            statistics.mean(promote) - statistics.mean(base))


def main():
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB, VEC
    from bili_digest.retrieve import rag_core as rc
    from bili_digest.tools import block_criterion as bc

    ap = argparse.ArgumentParser()
    ap.add_argument("--alpha", type=float, default=None, help="只跑单个 alpha")
    a = ap.parse_args()

    con = connect(DB)
    con.row_factory = __import__("sqlite3").Row
    vi = rc.VectorIndex(str(VEC))
    adj = adjacency(con)
    rows = load_rows(con, vi)
    print("可用查询 %d（判定来自缓存，未发起新调用）" % len(rows))

    base, orc, prom = ceilings(rows, adj)
    print("CP@10 基线 %.4f · 全知重排上限 %+.4f · 一跳全置顶 %+.4f" % (base, orc, prom))
    print("\n%-8s %9s %9s %9s %8s" % ("alpha", "ΔCP强", "ΔCP弱", "σ(Δ)", "条数"))
    for alpha in ([a.alpha] if a.alpha is not None else ALPHAS):
        ds, dw, sd, dl = evaluate(rows, adj, alpha)
        print("%-8.3f %+9.4f %+9.4f %9.4f %+8.2f"
              % (alpha, ds, dw, sd, dl))
        if alpha == ALPHAS[0]:
            print("   该 n 下可检测下限 %.4f" % bc.detectable_delta(len(rows), sd))
    con.close()


if __name__ == "__main__":
    main()
