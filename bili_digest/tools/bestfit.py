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
    · 未验证是否优于手写规则 —— 要对照才知，见 tools/compare_rerank.py

2026-11-12 补：PermSC / Setwise 与「给足证据」
    ★ 前置事实（动手前查账本）：
      failed_directions.md:15 已判 BestFit【无效】—— 口语查询「缓存淘汰冷数据」
      正确项保持第 1、噪音从第 5 升到第 3；根因是 prompt 只给 text[:220]，
      LLM 看不到完整内容只能按标题字面猜。那是 n=1 定性判据，严格说仍是
      「未严格验证」，不是「未验证」也不是已定量证否。
      failed_directions.md:26 又记了一条：召回 8→重排 3，heuristic_rerank
      一条都没救回来（55.0% 完全不变），并断言「除非引入 cross-encoder
      之类真正的重排序器，否则 8→3 纯粹是丢信息」。
      ★ 但那条断言已过时：failed_directions.md:153 记录 mLateOn 晚交互重排
      后来已落地（真实检索路径 top-1 81.5%→97.0%、p=1.9e-8）。所以
      「没有能重排的模型」不再成立，B 的对手已经换成了 mLateOn（item 粒度，
      与本文件的 block 粒度不完全同口径，见 compare_rerank.py 的边界说明）。

    本轮新增三个【返回下标】的核心函数，供离线对照复用：
      rank_single   单次 list-wise（=原 rerank 的内核，但可给足证据）
      rank_permsc   Permutation Self-Consistency：k 个不同输入排列各排一次，
                    按平均名次聚合；顺带报两两 Kendall τ（置换一致性，无需标签）
      rank_setwise  Setwise：每轮给 g 条让 LLM 挑最能回答的一条，移除后重复

    ★ 为什么核心函数返回下标而不是 hits：离线对照要在【同一批候选】上
      比较多种排法，下标才能与 gold 分数对齐；原 rerank 保持返回 hits 不变。
    ★ 为什么 llm 可注入：每次调用约 2s，484 个 query × k 排列成本与时间
      都不可忽略，且服务会 429。注入带缓存的 llm 才能断点续跑。
    ★ 证据长度默认 700 字（不再 220）：直接回击 :15 判定的根因。
      flywheel 写盘时截到 400 字，故对照脚本改从 content_block 取全文。

    ★ Setwise 的响应格式陷阱（2026-11-12 实测，重要）：
      实测 230 条 LLM 响应里有 12 条（5.2%）是 {"best": null} /
      {"best": 0} / 空串 / 畸形 JSON / 模型擅自加 note 字段。而本文件的
      _parse_best 会把它们【静默兜底成选窗口第一条】，等价于「模型认为
      不用重排」—— 失败被记成一次合法判断，Setwise 的表面读数因此被
      大幅压低。这是【测量链坏了，不是方法坏了】，与本项目 0.639
      （占位向量）和 0.2043（丢掉语义基分）两个伪结果同型。
      → 直接用 rank_setwise 的调用方【必须】自己校验响应；离线对照走
        tools/compare_rerank.py 的 CachedLLM（含 _valid_response，
        无效响应重试、不缓存、不静默兜底）。
      → SETWISE_TAIL 的措辞偏弱（「编号」是中文占位，模型易输出 0/null），
        但改它会让所有已缓存的 prompt 失配、需整轮重跑，故本轮只记录不修改。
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

# Setwise：每轮只让 LLM 在 g 条里挑【一条】最能回答的，移除后重复。
# 与 list-wise 一次给全表不同，它的每次判断只看局部，天然抗「输入位置偏差」。
SETWISE_TAIL = """

只输出 json：{{"best": 编号}}
编号从 1 开始，只能选一个：最能【直接】回答上面问题的那条证据。
"""


# ─────────────────────────────────────────────────────────────────────────────
# 核心：返回【下标】的三种排法（供 tools/compare_rerank.py 离线对照）
#
# 为什么单独一层：原 rerank() 返回 hits 且把 evidence.text 截到 220 字，
# 那是 failed_directions.md:15 判「无效」的根因。对照必须在同一批候选、
# 同一份全文证据上比较多种排法，所以核心函数只负责产出排序下标。
# ─────────────────────────────────────────────────────────────────────────────

def _cand_lines(hits: list, order: list, chars: int) -> list:
    """按 order 生成编号行；显示编号 1..N 对应 order[0..N-1]"""
    lines = []
    for pos, idx in enumerate(order, 1):
        h = hits[idx]
        ev = h.get("evidence") or {}
        text = str(ev.get("text") or h.get("text") or "")[:chars]
        title = str(h.get("title") or "")[:60]
        lines.append("%d. [%s] %s" % (pos, title, text))
    return lines


def _prompt(query: str, lines: list, tail: str = None) -> str:
    if tail is None:
        tail = PROMPT_TAIL.format(n=len(lines))
    return PROMPT_HEAD.format(q=query) + "\n".join(lines) + tail


def _call(prompt: str, llm=None) -> str:
    """llm 可注入（带缓存/可续跑）；不注入时走项目默认 call_llm"""
    if llm is not None:
        return llm(prompt)
    from bili_digest.distill import extract
    return extract.call_llm(prompt)


def _parse_order(raw: str, n: int) -> list:
    """解析 {"order":[...]} → 显示下标列表；漏列/越界按原顺序补齐，绝不丢证据"""
    import json as _json
    try:
        order = (_json.loads(raw or "{}") or {}).get("order") or []
    except Exception:
        order = []
    out, seen = [], set()
    for x in order:
        try:
            i = int(x) - 1
        except (TypeError, ValueError):
            continue
        if 0 <= i < n and i not in seen:
            seen.add(i)
            out.append(i)
    for i in range(n):
        if i not in seen:
            out.append(i)
    return out


def _parse_best(raw: str, n: int) -> int:
    try:
        import json as _json
        i = int(((_json.loads(raw or "{}") or {}).get("best"))) - 1
        if 0 <= i < n:
            return i
    except Exception:
        pass
    return 0


def _tau(a: list, b: list) -> float:
    """两个完整排名（元素为同一批下标）的 Kendall τ，只看逆序对"""
    pos_b = {x: i for i, x in enumerate(b)}
    sb = [pos_b[x] for x in a if x in pos_b]
    n, conc, disc = len(sb), 0, 0
    for i in range(n):
        for j in range(i + 1, n):
            if sb[i] < sb[j]:
                conc += 1
            elif sb[i] > sb[j]:
                disc += 1
    return (conc - disc) / (conc + disc) if (conc + disc) else 0.0


def rank_single(query: str, hits: list, llm=None, chars: int = 700) -> list:
    """单次 list-wise：一次调用给全部候选排序。返回原下标的最佳→最差顺序。"""
    n = len(hits)
    if n < 2:
        return list(range(n))
    p = _prompt(query, _cand_lines(hits, list(range(n)), chars))
    return _parse_order(_call(p, llm), n)


def rank_permsc(query: str, hits: list, k: int = 3, seed: int = 20261112,
                llm=None, chars: int = 700) -> tuple:
    """Permutation Self-Consistency：k 个不同输入排列各排一次，按平均名次聚合。

    返回 (order, tau_mean, taus, rankings)：
      order     聚合后的原下标顺序
      tau_mean  k 个排名两两 Kendall τ 的均值 —— 这是【置换一致性】的直接读数，
                不需要任何 gold 标签就能算，也是「单次 list-wise 是否被输入
                顺序带偏」的证据
      rankings  k 个原始排名（原下标），供审计
    """
    import random as _random
    n = len(hits)
    if n < 2:
        return list(range(n)), 0.0, [], []
    rng = _random.Random(seed)
    perms = [list(range(n))]
    for _ in range(k - 1):
        p = list(range(n))
        rng.shuffle(p)
        perms.append(p)

    rankings = []
    for perm in perms:
        p = _prompt(query, _cand_lines(hits, perm, chars))
        disp = _parse_order(_call(p, llm), n)
        rankings.append([perm[i] for i in disp])   # 显示下标 → 原下标

    score = [0.0] * n
    for r in rankings:
        for pos, idx in enumerate(r):
            score[idx] += pos
    order = sorted(range(n), key=lambda i: (score[i], i))
    taus = [_tau(rankings[a], rankings[b])
            for a in range(len(rankings)) for b in range(a + 1, len(rankings))]
    tau_mean = sum(taus) / len(taus) if taus else 0.0
    return order, tau_mean, taus, rankings


def rank_setwise(query: str, hits: list, group: int = 3,
                 llm=None, chars: int = 700) -> list:
    """Setwise：每轮在前 group 条里挑最能回答的一条，移除后重复，直到排完。

    与 list-wise 的区别：每次判断只看局部窗口，不受「整表输入顺序」影响；
    代价是约 n-1 次 LLM 调用（n=10 时 9 次），比单次 list-wise 贵一个量级。
    """
    n = len(hits)
    remaining, out = list(range(n)), []
    while remaining:
        if len(remaining) == 1:
            out.append(remaining[0])
            break
        win = remaining[:group]
        p = _prompt(query, _cand_lines(hits, win, chars), SETWISE_TAIL)
        pick = _parse_best(_call(p, llm), len(win))
        idx = win[pick]
        out.append(idx)
        remaining.remove(idx)
    return out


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
