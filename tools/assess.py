#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
assess —— 检索质量自评估的【失败尝试】与它的结论

⚠ 实证结论：这个模块的三个信号都【没有判别力】，不要当可靠依据用。

    标定结果（6 条查询，3 条该 good、3 条该 poor）：
      信号              正确率   说明
      分数落差（绝对值）  2/7     RRF 分区间只有 0~0.033，落差 0.001~0.009，
                                 绝对阈值在这个尺度上无意义
      分数落差（改相对）   ——     见下
      相对相似度提升      3/6     good 查询 lift=0.284/0.308/0.466
                                 poor 查询 lift=0.345/0.255/0.239
                                 → 分布完全重叠，无法区分

    为什么相对提升也不行：
      项目在 partitioned_search 里早就记录过 —— 中文任意两段文本的余弦相似度
      都在 0.7~0.9。所以「随机基线」本身就很高，top1 与它的差距在
      「真相关」和「词面巧合」两种情形下都落在同一区间。
      【任何基于相似度绝对值的判据都会失效】——这不是实现问题，是数据性质。

    为什么论文的方法能行、这个不行：
      Corrective RAG (Yan et al.) 用的是【微调过的 T5】做 (query, doc) 分类；
      Self-RAG 用训练得到的反思 token；SmartRAG 用 RL 联合优化。
      三者都是【学到了「相关」的表征】，而不是用现成的相似度凑规则。
      SmartRAG 还专门指出：中间模块的金标准通常拿不到 ——
      正是在说这种「无法用规则定义正确」的处境。

结论（诚实的负面结果）
    在本项目当前条件下（不训练模型），无法用规则可靠判断
    「这一次检索是否可信」。可行的替代路径按可靠性排序：

      ① 用户行为信号（最可靠）
         记录「检索后用户实际展开了哪条 / 引用了哪条」——
         这是真正的无标签反馈，正是控制论第④条回路要的东西。
         obs.py 已经在记查询，缺的是「用了哪条」这一步。
      ② LLM 判断（准但花钱）
         把 query + top-k 交给 LLM 判「这些结果是否回答了问题」。
         与 aggregate.py 的聚合是同一类调用，可合并。
      ③ 事后观测（observe, don't judge）
         不判单次，而是统计「空结果率 / 低分查询占比」——
         obs.py 现在做的就是这个，它比单次判断更可靠。

    本模块保留为【可选提示】，verdict 只作参考，不参与任何决策路径。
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


import argparse
import sys
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent

# 阈值 —— 保留但已知不可靠（见文件顶部的实证结论）。
# 用【相对值】而不是绝对值：RRF 分区间只有 0~0.033，绝对落差 0.001~0.009。
LIFT_GOOD = 0.06
LIFT_POOR = 0.015
COVER_GOOD = 0.6
COVER_POOR = 0.25
FOCUS_GOOD = 0.5
FOCUS_POOR = 0.2


def _baseline_sim(con, model_embed, query: str, n: int = 8) -> float:
    """随机基线：查询与 n 个随机块的相似度均值

    用随机块而不是「所有块的中位数」：取全量代价高，而随机采样的期望相同。
    """
    import numpy as np
    rows = con.execute(
        "SELECT text FROM content_block WHERE LENGTH(text) > 30 "
        "ORDER BY RANDOM() LIMIT ?", (n,)).fetchall()
    if not rows:
        return 0.0
    qv = np.array(list(model_embed.query_embed([query]))[0], dtype=np.float32)
    sims = []
    for r in rows:
        dv = np.array(list(model_embed.embed([r["text"][:300]]))[0], dtype=np.float32)
        d = (np.linalg.norm(qv) * np.linalg.norm(dv))
        sims.append(float(qv @ dv / d) if d else 0.0)
    return sum(sims) / len(sims)


def assess(con, query: str, hits: list, top_n: int = 8,
           model_embed=None) -> dict:
    """返回 {"verdict": good/ambiguous/poor, "signals": {...}, "reason": str}

    信号（都不需要金标准）：
      ① 相对相似度提升  top1 结果与查询的相似度 - 随机基线的相似度
      ② 内容词覆盖      查询的内容词有多少出现在 top 结果里
      ③ 来源集中度      top-k 中最大来源的占比
    """
    if not hits:
        return {"verdict": "poor", "signals": {}, "reason": "无结果"}

    hs = hits[:top_n]

    # ① 相对相似度提升
    lift = None
    if model_embed is not None:
        try:
            import numpy as np
            base = _baseline_sim(con, model_embed, query)
            top_text = str(hs[0].get("text") or "")[:300]
            qv = np.array(list(model_embed.query_embed([query]))[0], dtype=np.float32)
            dv = np.array(list(model_embed.embed([top_text]))[0], dtype=np.float32)
            d = (np.linalg.norm(qv) * np.linalg.norm(dv))
            top_sim = float(qv @ dv / d) if d else 0.0
            lift = top_sim - base
        except Exception:
            lift = None

    # ② 内容词覆盖
    cover = 1.0
    try:
        import aggregate as ag
        qw = ag.query_content_terms(con, query)
        if qw:
            # 归一化：结果文本与查询词都小写（早先只 lower 了一边 → 覆盖恒为 0）
            blob = " ".join(str(h.get("text") or "") for h in hs).lower()
            cover = sum(1 for w in qw if w.lower() in blob) / len(qw)
    except Exception:
        pass

    # ③ 来源集中度
    from collections import Counter
    src = Counter(h.get("item_uid") for h in hs if h.get("item_uid"))
    focus = (max(src.values()) / len(hs)) if src and len(hs) else 0.0

    votes_good = votes_poor = 0
    if lift is not None:
        votes_good += lift >= LIFT_GOOD
        votes_poor += lift < LIFT_POOR
    votes_good += cover >= COVER_GOOD
    votes_poor += cover < COVER_POOR
    votes_good += focus >= FOCUS_GOOD
    votes_poor += focus < FOCUS_POOR

    if votes_poor >= 2:
        verdict = "poor"
    elif votes_good >= 2:
        verdict = "good"
    else:
        verdict = "ambiguous"

    why = []
    if lift is not None:
        why.append(f"相对随机基线提升 {lift:+.3f}")
    why.append(f"内容词覆盖 {cover:.0%}")
    why.append(f"来源集中度 {focus:.0%}（{len(src)} 来源）")

    return {"verdict": verdict,
            "signals": {"lift": (round(lift, 4) if lift is not None else None),
                        "cover": round(cover, 3), "focus": round(focus, 3),
                        "n_sources": len(src)},
            "reason": "；".join(why)}


def annotate(res: dict) -> str:
    """给检索结果加一行可读的置信提示"""
    v = res["verdict"]
    if v == "good":
        return "✓ 结果可信"
    if v == "poor":
        return "✗ 大概率没找到（库里可能没有，或换个说法）"
    return "… 不太确定，仅供参考"


def main():
    ap = argparse.ArgumentParser(description="检索质量自评估")
    ap.add_argument("query")
    ap.add_argument("--top-k", type=int, default=8)
    a = ap.parse_args()

    from core_schema import connect
    from paths import DB, VEC
    import rag_core as rc
    con = connect(DB)
    con.row_factory = __import__("sqlite3").Row
    vi = rc.VectorIndex(str(VEC))
    hits = rc.hybrid(con, vi, a.query, top_k=a.top_k)
    try:
        from fastembed import TextEmbedding
        import paths as _p
        model = TextEmbedding(model_name=_p.EMBED_MODEL,
                              cache_dir=str(_p.MODELS_DIR))
    except Exception:
        model = None
    res = assess(con, a.query, hits, model_embed=model)
    print(f"  「{a.query}」")
    print(f"    判定: {res['verdict']}  {annotate(res)}")
    print(f"    信号: {res['signals']}")
    print(f"    依据: {res['reason']}")
    con.close()


if __name__ == "__main__":
    main()
