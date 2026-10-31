#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
aggregate —— 跨块 / 跨条目的证据聚合（对应 GraphRAG 的 global search）

缺口来自哪里
    实验对象（一个讲 GraphRAG 的视频）的评论提出：
      「传统 RAG 中，一个问题若答案分散在多个 chunk（如「一共提到了几次 X」），
        没有单个 chunk 能独立回答，容易检索错或漏」
    SJSU 那篇个人知识仓库 Graph RAG 的论文把同类问题称为：
      「Vector RAG 擅长基本查询，但不足于连贯的全局抽象」

    拿这两条检验本项目：实测「GraphRAG 相比传统 RAG 的优势和代价分别是什么」
    这类查询，top5 命中跨 4~5 个条目 —— 靠 item 粒度聚合缓解，
    但没有「跨块推理」的显式支持。

与现有粒度的分工（不替代，是补一层）
    block   一次召回的单元
    item    一个视频的证据
    topic   共享主题的条目
    ★ aggregate  跨条目的「证据集合」—— 按「查询要求」把多个来源
                 的证据组织起来，而不是只返回一堆块

三种聚合模式（对应不同的查询意图）
    enumerate   枚举类（「有哪些」「分别是什么」「一共几次」）
                → 要的是覆盖面，不是相关性排序：该尽量广地收，去重后列
    compare     对比类（「差别」「优劣」「相比」）
                → 要的是对照：该按对象分组，每组给证据
    summarize   综述类（「整体」「都说了什么」）
                → 要的是代表性：该按来源分层抽样，避免被长篇垄断

为什么用规则识别意图而不是 LLM
    ① 意图识别本身很轻（几个模式词），LLM 调用不划算
    ② 而且 LLM 会「看起来对但不可复现」—— 规则至少可解释、可调
    ③ LLM 该用在它擅长的：把聚合后的证据组织成答案（那是调用方的事）
"""

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


import argparse
import re
import sys
from collections import defaultdict
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent

# ── 意图识别 ──
#
# 顺序即优先级：更【具体】的意图排前面。
# 早先把 enumerate 放第一，结果「GraphRAG 相比传统 RAG 的优劣分别是什么」
# 被「分别」二字判成 enumerate —— 但这条查询要的是「对照」不是「枚举」。
# 对比类词汇（相比/优劣/代价）比枚举类词汇更能界定意图，所以先匹配它。
INTENT_PATTERNS = [
    ("compare", re.compile(
        r"区别|差别|差异|对比|相比|优劣|好处|坏处|代价|优缺点|两者|哪个更")),
    ("summarize", re.compile(
        r"整体|总体上|都说了|讲了什么|概括|综述|总结|主要观点|大概")),
    ("enumerate", re.compile(
        r"哪些|有什么|分别|一共|几次|多少(个|次|种)|列举|都有|各处|逐一")),
]


# 查询意图词 —— 说明「找什么类型」而不说明「找什么主题」。
#
# 为什么要单独列：IDF 只能区分「频率」，区分不了「性质」。
# 实测「我收藏里关于 RAG 都讲了什么」中，「收藏」的 idf=6.5（df 仅 92），
# 并不算低 —— 因为它确实是这个语料里的中频词。但它对「我要找什么内容」
# 零贡献。而这类词是【有限可枚举的】（中文查询的常见虚词/意图词），
# 所以直接列比调阈值可靠。
# 查询意图词表与查询词处理 —— 已抽到 query_terms（基础层），
# 避免「基础层 import 加工层」的层次倒置，也避免词表在两处漂移。
from bili_digest.retrieve.query_terms import QUERY_STOP, query_content_terms  # noqa: E402
from bili_digest.retrieve.query_terms import strip_generic as _strip_generic_impl


def _strip_generic(con, query: str, min_idf_ratio: float = 0.5) -> str:
    """去噪（委托 query_terms.strip_generic —— 全项目唯一实现）

    历史说明（这段逻辑的两次修正都值得留着，因为都是反直觉的坑）：
      ① 「剔除后只剩 1 个词就退回原查询」这种保护是【反的】——
         「我收藏里关于 RAG 都讲了什么」去噪后只剩 ['rag']，
         被那条保护退回，去噪等于白做；而「只剩一个内容词」恰恰最理想。
      ② 阈值 0.25 太松（「收藏」idf 6.5 能过），0.5 能拦住它，
         同时保住「传统」（6.9）这类虽常见但有主题含义的词。
    这两条已经写进 query_terms 的说明里，这里只做转发。
    """
    return _strip_generic_impl(con, query, min_idf_ratio)


def detect_intent(query: str) -> str:
    """识别聚合意图。默认 block（不聚合）。"""
    for name, pat in INTENT_PATTERNS:
        if pat.search(query):
            return name
    return "block"


# 广召回时的最低相关度门槛（相对最高分的比例）。
#
# 为什么必须有：聚合模式要用大候选池（candidate_k=128），
# 而中文短文本的相似度分布很平（任意两段 0.7~0.9），
# 大候选池里必然混入大量「词面碰巧重叠」的无关块。
REL_FLOOR = 0.55

# 最短保留长度。聚合场景专用 —— 这是踩过的坑：
#
#   rag_core 的 LITERAL_BOOST=2.0 让「字面命中」硬性支配排序。
#   这在 block 检索里是对的，但在聚合场景反作用：
#
#   ★ 原本这里写「实测 R@1 +4.97pt」，那个数字与 rag_core.LITERAL_BOOST 处
#     记的是同一个，已在 2026-10-30 复测证伪（1.0/1.5/2.0/3.0 之间无差异 ——
#     LITERAL_BOOST 是乘性因子、乘正数保序，只有乘 0 会让排序崩）。已删掉。
#     下面这条结论不依赖它 —— 滤短块的理由是「短块无信息量」，
#     由后面那个具体反例（COBOL / WAPI / 减脂餐）支撑，与 +4.97pt 无关。
#   大候选池里，像「传统传统」「传统好不好」「对啊 我也这么觉得」
#   这种【只重复了查询词、没有实质内容】的短块，因为字面命中而分数极高，
#   把真正相关的来源挤下去（实测查询「GraphRAG 相比传统 RAG 的优劣」
#   的前几名是 COBOL、WAPI、减脂餐这些完全无关的视频）。
#
#   所以聚合场景必须把「短到不可能有信息量」的块滤掉。
#   这不是修 LITERAL_BOOST（它在原场景是对的），而是承认
#   「同一个参数在不同场景该有不同前提」。
MIN_CHARS = 15


def aggregate(con, vindex, query: str, top_k: int = 8,
              per_item: int = 3, mode: str = None,
              candidate_k: int = 128, item_filter: str = None) -> dict:
    """按意图聚合证据

    实现要点：先做【广召回】（拿 candidate_k 个块），再按模式组织。
    这与 block 粒度的区别在于「组织方式」而不是「召回方式」——
    所以复用 rag_core.hybrid 的召回，只改聚合。

    item_filter  限定在某个条目内聚合。
                 为什么需要：「这个视频里观众提了哪些工程问题」这类查询里，
                 「这个视频」是【指代】，检索层无法解析它指哪一个 ——
                 去噪后只剩「工程」，语义就丢了（实测结果混入「政府工程」
                 这类无关词，以及弹幕里刷屏的「XX 实名观看」句式）。
                 指代的解析属于【对话上下文】的职责，不在检索层；
                 所以这里只提供「限定范围」的能力，由调用方（MCP/CLI）
                 把上下文里的 uid 传进来。
    """
    from bili_digest.retrieve import rag_core as rc

    mode = mode or detect_intent(query)
    if mode == "block":
        hits = rc.hybrid(con, vindex, query, top_k=top_k,
                         item_filter=item_filter)
        return {"mode": "block", "items": [], "blocks": hits}

    # 查询词去噪：剔除信息量过低的通用词，再召回。
    #
    # 但【仅在没有范围限定时】做 —— 这是第二个「同参数不同场景」的实例：
    #   全局检索时，「收藏/视频/观众」这类意图词会主导匹配（噪声）
    #   限定范围时，范围已经很小，噪声风险低，而这些意图词反而提供
    #   【定位线索】（能帮区分「这条视频里讲观众反应的块」和「讲原理的块」）。
    # 实测：限定在 GraphRAG 那个视频内搜「观众提了哪些工程问题」，
    # 去噪后只剩「工程」→ 只命中 1 块；不去噪则能覆盖到观众讨论的那些块。
    q2 = query if item_filter else _strip_generic(con, query)

    # 广召回：聚合模式需要更大的候选池（要覆盖面，不只是最相关）
    kw = {"item_filter": item_filter} if item_filter else {}
    raw = rc.hybrid(con, vindex, q2, top_k=candidate_k,
                    candidate_k=max(candidate_k, rc.CANDIDATE_K), **kw)

    # 相关度门槛：大候选池必然混入词面碰巧重叠的无关块（见 REL_FLOOR 说明）
    if raw:
        top = max((h.get("score", 0) for h in raw), default=0)
        raw = [h for h in raw if h.get("score", 0) >= top * REL_FLOOR]

    # 短块过滤：滤掉「只重复了查询词、没有实质内容」的块（见 MIN_CHARS 说明）
    raw = [h for h in raw if len(str(h.get("text") or "").strip()) >= MIN_CHARS]

    # 按条目分组
    by_item = defaultdict(list)
    for h in raw:
        uid = h.get("item_uid")
        if uid:
            by_item[uid].append(h)

    # 取每条目的元信息
    meta_of = {}
    for uid in by_item:
        r = con.execute("SELECT title, url FROM item WHERE uid=?", (uid,)).fetchone()
        if r:
            meta_of[uid] = {"title": r["title"], "url": r["url"]}

    groups = []
    if mode == "enumerate":
        # 枚举：要覆盖面，但【不能按块数排】。
        # 早先按 n_blocks 排序 —— 结果噪声条目（话题宽泛、块多）排到前面，
        # 真正相关的（块少但每条都相关）被压到后面。
        # 判据改为「相关性 × 覆盖」：最高分代表相关度，log(块数) 代表覆盖，
        # 取对数是为了不让「块特别多」垄断排序（与 shared_topic 权重同思路）。
        import math as _m
        for uid, hs in by_item.items():
            hs.sort(key=lambda x: -x.get("score", 0))
            top = hs[0].get("score", 0) if hs else 0
            groups.append({"uid": uid, **meta_of.get(uid, {}),
                           "n_blocks": len(hs),
                           "evidence": hs[:per_item],
                           "rank": top * _m.log1p(len(hs))})
        groups.sort(key=lambda g: -g["rank"])
    elif mode == "compare":
        # 对比：要对照 → 按条目分层，每层给最能代表该条目的证据
        for uid, hs in by_item.items():
            hs.sort(key=lambda x: -x.get("score", 0))
            groups.append({"uid": uid, **meta_of.get(uid, {}),
                           "n_blocks": len(hs),
                           "evidence": hs[:per_item]})
        groups.sort(key=lambda g: -(g["evidence"][0].get("score", 0)
                                     if g["evidence"] else 0))
    else:  # summarize
        # 综述：要代表性 → 均匀取样而不是取最高分（避免被最像的那条垄断）
        for uid, hs in by_item.items():
            # 均匀取样委托 core_schema.sample_blocks（全项目唯一实现）——
            # 手写切片是同一机制的又一处实现，测试 TestSampleBlocks 会拦。
            # kind=None：跨类型取样（这里的 hs 本来就是混着各种块的）。
            from bili_digest.schema.core_schema import sample_blocks
            by_id = {h.get("id"): h for h in hs}
            picked = [by_id[r["id"]] for r in sample_blocks(con, uid, None, per_item)
                      if r["id"] in by_id]
            if not picked:
                picked = hs[:per_item]
            groups.append({"uid": uid, **meta_of.get(uid, {}),
                           "n_blocks": len(hs), "evidence": picked})
        groups.sort(key=lambda g: -g["n_blocks"])

    return {"mode": mode, "n_items": len(groups),
            "n_blocks_scanned": len(raw), "items": groups[:top_k],
            "blocks": []}


def render(res: dict, max_chars: int = 2600) -> str:
    """把聚合结果渲染成给 LLM 的上下文（带编号，便于引用）"""
    if res["mode"] == "block":
        lines = []
        for i, h in enumerate(res["blocks"], 1):
            lines.append(f"[{i}] ({h.get('kind')}) {str(h.get('text'))[:300]}")
        return "\n".join(lines)[:max_chars]

    lines = [f"【聚合模式】{res['mode']} · 覆盖 {res['n_items']} 个来源"
             f"（扫描 {res['n_blocks_scanned']} 块）", ""]
    n = 0
    for g in res["items"]:
        lines.append(f"── 来源：{str(g.get('title'))[:50]} ──")
        for h in g["evidence"]:
            n += 1
            lines.append(f"[{n}] ({h.get('kind')}) {str(h.get('text'))[:240]}")
        lines.append("")
        if sum(len(x) for x in lines) > max_chars:
            lines.append("…（已截断，优先保留了靠前的来源）")
            break
    return "\n".join(lines)[:max_chars]


def main() -> int:
    ap = argparse.ArgumentParser(description="跨块/跨条目的证据聚合")
    ap.add_argument("query")
    ap.add_argument("--mode", choices=("auto", "enumerate", "compare", "summarize"),
                    default="auto")
    ap.add_argument("--top-k", type=int, default=8)
    ap.add_argument("--per-item", type=int, default=3)
    ap.add_argument("--render", action="store_true", help="输出渲染后的上下文")
    ap.add_argument("--scope", help="限定在某个条目内聚合（uid）")
    a = ap.parse_args()

    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB, VEC
    from bili_digest.retrieve import rag_core as rc
    con = connect(DB)
    con.row_factory = __import__("sqlite3").Row
    vi = rc.VectorIndex(str(VEC))

    mode = None if a.mode == "auto" else a.mode
    print(f"  意图识别: {detect_intent(a.query)}")
    res = aggregate(con, vi, a.query, top_k=a.top_k, per_item=a.per_item, mode=mode,
                    item_filter=a.scope)
    print(f"  模式 {res['mode']} · 覆盖 {res.get('n_items', 0)} 个来源 · "
          f"扫描 {res.get('n_blocks_scanned', len(res.get('blocks', [])))} 块\n")
    if res["mode"] == "block":
        for i, h in enumerate(res["blocks"][:6], 1):
            print(f"  [{i}] {h.get('score', 0):.3f} {str(h.get('text'))[:70]}")
    else:
        for g in res["items"][:6]:
            print(f"  ▸ {str(g.get('title'))[:52]}（{g['n_blocks']} 块）")
            for h in g["evidence"][:2]:
                print(f"      {str(h.get('text'))[:66]}")
    if a.render:
        print("\n── 渲染后的上下文（前 600 字）──")
        print(render(res)[:600])
    con.close()


if __name__ == "__main__":
    main()
