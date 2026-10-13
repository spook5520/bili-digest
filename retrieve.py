#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
retrieve —— 统一检索入口：按「意图粒度」找内容

概念层的问题（见 docs-概念审计.md 问题 2）：
  用户会问三类问题，但只有一种检索路径（块级）：
    ① 「哪句话说了 X」          → 块级   ✓
    ② 「哪个视频讲了 X」        → 条目级 ✗ 原需人工归并块级结果
    ③ 「收藏里关于 X 的有哪些」  → 主题级 ✗

降维后：粒度不是「不同的检索器」，而是「召回后如何聚合」的差别。
  block  直接返回
  item   group by item_uid，每条目取最高分块作证据 + 附上该条目的 summary
  topic  按 derived.topics 聚类后归组

依赖：summary 可检索（migrate_unify_content.py 已完成此事）。
"""

import sqlite3
import sys
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))

GRANULARITIES = ("block", "item", "topic")

# 各粒度的默认召回宽度：条目级需要更宽的块级召回，
# 因为同一条目可能有多个相关块，要覆盖到才能正确排序
RECALL_K = {"block": None, "item": 60, "topic": 120}


def _block_hits(con, vi, question, top_k, **kw):
    import rag_core as rc
    return rc.hybrid(con, vi, question, top_k=top_k, **kw)


def _partitioned_hits(con, vi, model, question, top_k, **kw):
    import partitioned_search as ps
    return ps.search(con, vi, model, question, top_k, **kw)


def retrieve(con, vi, question: str, granularity: str = "block",
             top_k: int = 8, mode: str = "hybrid", model=None, **kw) -> list[dict]:
    """统一检索入口

    con/vi      数据库连接与向量索引
    granularity block | item | topic
    mode        hybrid | partitioned（决定块级召回用哪条链路）
    **kw        透传给底层检索（since / until / kinds / item_filter ...）
    """
    if granularity not in GRANULARITIES:
        raise ValueError(f"granularity 必须是 {GRANULARITIES} 之一，收到 {granularity!r}")

    recall = RECALL_K.get(granularity) or top_k

    def recalls(n):
        if mode == "partitioned":
            if model is None:
                raise ValueError("mode='partitioned' 需要传入 model")
            raw = _partitioned_hits(con, vi, model, question, n, **kw)
            # partitioned_search.search 会把一份「统计信息」混在 hits 里返回
            # （形如 {"_dropped_partitions": [('short', 0.644), ...]}）——
            # 它记录哪些分区因相似度太低被丢弃，不是检索结果。
            #
            # 不过滤的后果：_aggregate_by_item 访问 h["item_uid"] 直接 KeyError。
            # 这个 bug 潜伏至今，因为 kb.py 默认 granularity=block（不走聚合）、
            # 而 item/topic 粒度 + partitioned 的组合此前没人试过
            # （观测工具 obs_selfrecall 第一次跑就撞上了，异常率 92%）。
            #
            # 统一入口该保证「返回的都是 hit」，所以在这里滤掉。
            return [h for h in raw if "item_uid" in h]
        return _block_hits(con, vi, question, n, **kw)

    if granularity == "block":
        return recalls(top_k)[:top_k]

    hits = recalls(recall)
    if not hits:
        return []

    if granularity == "item":
        return _aggregate_by_item(con, hits, top_k)
    return _aggregate_by_topic(con, hits, top_k)


def _score_of(h) -> float:
    """兼容两种链路的分数字段名"""
    return float(h.get("score", h.get("part_score", 0.0)) or 0.0)


def _aggregate_by_item(con, hits, top_k) -> list[dict]:
    """条目级聚合：同一条目取最高分块作证据，并附该条目的 summary

    设计要点：条目级的排序用「该条目最高分块」的分数 —— 这是保守选择，
    因为「多个中等分块」是否该超过「一个高分块」取决于意图，而当前没有
    依据判断；取最高分是「最相关的一块有多相关」，语义明确。
    """
    best = {}
    for h in hits:
        uid = h["item_uid"]
        s = _score_of(h)
        if uid not in best or s > best[uid]["score"]:
            # 证据块：优先保留非派生的块（原文比提炼更可核查）
            prev = best.get(uid)
            if prev is not None and prev["evidence"]["origin_hint"] == "captured" \
                    and _origin_of(con, h) == "derived":
                best[uid]["score"] = max(prev["score"], s)
                continue
            best[uid] = {"score": s, "evidence": h,
                         "all_kinds": {h["kind"]}}
        else:
            best[uid]["all_kinds"].add(h["kind"])

    ranked = sorted(best.items(), key=lambda kv: -kv[1]["score"])[:top_k]
    out = []
    for uid, info in ranked:
        ev = info["evidence"]
        item = con.execute(
            "SELECT title,url,item_id,author_name,saved_at FROM item WHERE uid=?",
            (uid,)).fetchone()
        summary = con.execute(
            "SELECT text FROM content_block WHERE item_uid=? AND kind='summary' "
            "ORDER BY id LIMIT 1", (uid,)).fetchone()
        out.append({
            "granularity": "item",
            "item_uid": uid,
            "item_id": item["item_id"] if item else None,
            "title": item["title"] if item else None,
            "url": item["url"] if item else None,
            "author_name": item["author_name"] if item else None,
            "score": round(info["score"], 4),
            "evidence": {
                "kind": ev["kind"], "text": ev["text"],
                "offset_sec": ev.get("offset_sec"),
                "origin_hint": _origin_of(con, ev),
            },
            "matched_kinds": sorted(info["all_kinds"]),
            "summary": (summary["text"] if summary else None),
            "n_hits": sum(1 for h in hits if h["item_uid"] == uid),
        })
    return out


def _origin_of(con, h) -> str:
    """查该块的 origin（captured / derived）"""
    if "origin" in h and h.get("origin"):
        return h["origin"]
    r = con.execute("SELECT origin FROM content_block WHERE id=?",
                    (h.get("block_id") or h.get("id"),)).fetchone()
    if r is None:
        return "captured"
    try:
        return r["origin"] or "captured"
    except (TypeError, IndexError):
        return r[0] or "captured"


def _aggregate_by_topic(con, hits, top_k) -> list[dict]:
    """主题级聚合：按 derived.topics 把命中的条目归组

    主题来自 LLM 提炼（每条目 3~6 个）。命中条目落到多个主题时，
    取「该主题下命中条目数最多」的那个作为归属 —— 这是主题的主要指向。
    """
    import json as _json
    uids = list({h["item_uid"] for h in hits})
    if not uids:
        return []
    ph = ",".join("?" * len(uids))
    topics_of = {}
    for r in con.execute(
            f"SELECT item_uid, content FROM derived WHERE kind='topics' "
            f"AND item_uid IN ({ph})", uids):
        try:
            topics_of[r["item_uid"]] = list(_json.loads(r["content"]))
        except (ValueError, TypeError):
            continue

    # 每个命中条目的最高分（用于给主题打分）
    best_by_item = {}
    for h in hits:
        s = _score_of(h)
        if h["item_uid"] not in best_by_item or s > best_by_item[h["item_uid"]][0]:
            best_by_item[h["item_uid"]] = (s, h)

    groups = {}
    for uid, (s, h) in best_by_item.items():
        ts = topics_of.get(uid) or []
        # 无主题的条目不参与主题级 —— 「（无主题）」既无信息量，
        # 又会因条目数凑巧较多而排到前面（实测过：4 个无关条目
        # 「逆天」「反向提醒」霸占首位，压过真正的「Frida」）
        for t in ts:
            g = groups.setdefault(t, {"topic": t, "items": [], "score": 0.0})
            g["items"].append({"item_uid": uid, "score": round(s, 4),
                               "evidence": h["text"][:80]})
            g["score"] = max(g["score"], s)

    # 排序以「分数」为主、「条目数」为辅：
    # 主题级的意义是「这个主题下有多少相关内容」，而分数反映相关性。
    # 只看条目数会让大而泛的主题压过小而准的主题。
    out = []
    for g in sorted(groups.values(), key=lambda x: (-x["score"], -len(x["items"]))):
        g["items"].sort(key=lambda x: -x["score"])
        g["n_items"] = len(g["items"])
        g["score"] = round(g["score"], 4)
        g["granularity"] = "topic"
        out.append(g)
    return out[:top_k]


def main():
    import argparse
    ap = argparse.ArgumentParser(description="统一检索入口（按粒度）")
    ap.add_argument("query")
    ap.add_argument("--granularity", "-g", default="block",
                    choices=GRANULARITIES)
    ap.add_argument("--top-k", type=int, default=8)
    ap.add_argument("--mode", default="hybrid", choices=("hybrid", "partitioned"))
    ap.add_argument("--since")
    a = ap.parse_args()

    import sqlite3
    from paths import DB, VEC, EMBED_MODEL
    import rag_core as rc
    con = sqlite3.connect(str(DB))
    con.row_factory = sqlite3.Row

    model = None
    if a.mode == "partitioned":
        import partitioned_search as ps
        vi = ps._load_index()
        from fastembed import TextEmbedding
        model = TextEmbedding(model_name=EMBED_MODEL,
                              cache_dir=str(HERE / "models"))
    else:
        vi = rc.VectorIndex(str(VEC))

    kw = {}
    if a.since:
        kw["since"] = a.since
    res = retrieve(con, vi, a.query, granularity=a.granularity,
                   top_k=a.top_k, mode=a.mode, model=model, **kw)

    print(f"  「{a.query}」  粒度={a.granularity}  链路={a.mode}\n")
    for i, r in enumerate(res, 1):
        if a.granularity == "block":
            print(f"  [{i}] {_score_of(r):.3f} [{r['kind']}] {r['text'][:56]}")
        elif a.granularity == "item":
            print(f"  [{i}] {r['score']:.3f} 《{str(r['title'])[:36]}》"
                  f"  命中 {r['n_hits']} 块 {r['matched_kinds']}")
            ev = r["evidence"]
            print(f"        证据[{ev['kind']}/{ev['origin_hint']}] {ev['text'][:52]}")
            if r["summary"]:
                print(f"        摘要: {r['summary'][:56]}")
        else:
            print(f"  [{i}] {r['score']:.3f} 「{r['topic']}」"
                  f"  {r['n_items']} 个条目")
            for it in r["items"][:3]:
                print(f"        {it['score']:.3f} {it['evidence'][:52]}")
    con.close()


if __name__ == "__main__":
    main()
