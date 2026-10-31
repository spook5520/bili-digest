# -*- coding: utf-8 -*-
"""
bestfit —— 用 LLM 的偏好重排：CodeRAG 的 BestFit 的最小落地

依据（arXiv 2509.16112, EMNLP 2025）
    它把「检索器与 LLM 不对齐」列为三个问题之一（P3），解法是
    preference-aligned BestFit reranking：
      "The retrieved code knowledge is reranked via LLM reranker according to
       code LLM's preference. To reduce the reranking overhead, we further
       distill the preference of LLM reranker into a smaller reranker."

    即：① 用 LLM 做一次重排 → ② 把偏好蒸馏进小模型 → 之后用小模型跑。
    本模块只做 ①。② 需要训练，而 ① 有没有用还没验证过。

与本项目现有关重排的区别
    retrieve/heuristic_rerank 是【手写规则】（来源权重、文本长度、字面命中……），
    偏好来自设计者的直觉。BestFit 的偏好来自【LLM 自己】——
    同一段证据，如果 LLM 读到它之后更可能给出正确答案，它就该排前面。

成本与边界
    · 每查询一次 LLM 调用（list-wise：一次给 N 条，让它排）
    · MCP 稳态检索是 11ms，所以只该在「值得花一次调用」时用
    · 未验证是否优于手写规则 —— 要对照才知，见 tools/ablate.py
"""

import os as _os
import sys as _sys

ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
from bili_digest import paths  # noqa: E402,F401


PROMPT_HEAD = """下面是一个问题，以及若干条候选证据。请按「哪条最能回答这个问题」排序。

判断依据：读完这条证据之后，能不能【直接】回答问题。不是「相关」，是「够用」。

问题：{q}

候选：
"""

PROMPT_TAIL = """

只输出 json：{{"order": [最能回答的候选编号, 第二, ...]}}
编号从 1 开始，列出全部 {n} 条。
"""


def rerank(con, query: str, hits: list, verbose: bool = False) -> list:
    """用 LLM 对候选做 list-wise 重排

    hits: retrieve 返回的结果（每条有 title / evidence.text）
    返回：重排后的 hits；LLM 不可用时原样返回
    """
    if len(hits) < 2:
        return hits
    import json as _json

    cands = []
    for i, h in enumerate(hits, 1):
        ev = h.get("evidence") or {}
        text = str(ev.get("text") or "")[:220]
        title = str(h.get("title") or "")[:60]
        cands.append("%d. [%s] %s" % (i, title, text))
    prompt = (PROMPT_HEAD.format(q=query)
              + chr(10).join(cands)
              + PROMPT_TAIL.format(n=len(hits)))

    try:
        from bili_digest.distill import extract
        raw = extract.call_llm(prompt)
        order = _json.loads(raw or "{}").get("order") or []
    except Exception as e:
        if verbose:
            print("    （BestFit 不可用：%s）" % type(e).__name__)
        return hits

    seen, out = set(), []
    for idx in order:
        try:
            i = int(idx) - 1
        except Exception:
            continue
        if 0 <= i < len(hits) and i not in seen:
            seen.add(i)
            out.append(hits[i])
    # LLM 漏掉的按原顺序补在后面 —— 不能因为模型少列了就丢证据
    for i, h in enumerate(hits):
        if i not in seen:
            out.append(h)
    if verbose:
        print("    BestFit: 前三条 %s → %s" % (
            [str(h.get("item_uid", ""))[-6:] for h in hits[:3]],
            [str(h.get("item_uid", ""))[-6:] for h in out[:3]]))
    return out


def main() -> int:
    import argparse
    from bili_digest import paths as _p
    _p.enable_utf8_stdout()
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB, VEC
    ap = argparse.ArgumentParser(description="BestFit：用 LLM 偏好重排（CodeRAG）")
    ap.add_argument("query")
    ap.add_argument("--top", type=int, default=8)
    a = ap.parse_args()

    from bili_digest.retrieve import rag_core as rc
    from bili_digest.retrieve import retrieve as rv
    con = connect(DB)
    con.row_factory = __import__("sqlite3").Row
    try:
        vi = rc.VectorIndex(str(VEC))
        hits = rv.retrieve(con, vi, a.query, granularity="item", top_k=a.top)
        print("  重排前:")
        for i, h in enumerate(hits[:5], 1):
            print("    %d. %s" % (i, str(h.get("title"))[:56]))
        out = rerank(con, a.query, hits, verbose=True)
        print()
        print("  重排后:")
        for i, h in enumerate(out[:5], 1):
            print("    %d. %s" % (i, str(h.get("title"))[:56]))
    finally:
        con.close()


if __name__ == "__main__":
    main()
