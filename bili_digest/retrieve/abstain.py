# -*- coding: utf-8 -*-
"""
abstain —— 判断「这次检索靠不靠谱」

★ 现状（2026-10-30 复查后更新）：**本判据已重新可用** —— 前提是候选池排除评论/弹幕。

  复查（v3）：用 summary+subtitle_seg 共 3263 条干净块，40 条真查询 + 29 条假查询
    真查询 top1  中位 0.709  [0.543, 0.826]
    假查询 top1  中位 0.508  [0.475, 0.573]
    用 TOP1_HIGH=0.55 判「库里没有」：真查询误判 2/40（5%）、假查询识别 27/29（93%）

  这与下面「限定到原始内容时可分」的旧记录（[0.580,0.747] vs [0.472,0.538]）一致 ——
  **失效的从来不是判据，是候选池里混了 9.6 万条评论。**

  所以 `confidence()` 已改成走 `retrieve(granularity="block")`（那条路排除 comment/danmaku），
  而不是直接查含评论的全库向量索引。

为什么留着这个文件
    这是「判断这次检索靠不靠谱」的一次尝试，被实测否掉了。
    留着是为了让下次有人（包括我）想重做时，先看到失败的具体数字。

曾经的想法
    冷启动时在小候选池（3000 块）上，top1 与「top1 - mean」能把真假查询分开：
      top1 > 0.55 或 (top1 > 0.50 且 top1-mean > 0.25)
      → 40 条真查询通过 95%，40 条假查询被识别 88%

为什么在一次测试里失效（归因后来被修正）
    最初记的是：候选池一大判据就崩 —— 14 万块时 zzzqqq 的 top1（0.79）
    反而高过 Frida（0.75），于是归因到各向异性（arXiv 2209.00218）。

    ★ 那个归因是错的。重测发现：问题不在「池子大」，在「池子里混了什么」。
      14 万块里 9.6 万是【评论】—— 短、口语、和内容语义相邻。
      任何查询（包括 zzzqqq）都能在 9.6 万条评论里找到「最像的一条」，
      把 top1 拉到 0.79，跑进真查询的区间。

      只用 subtitle_seg（2691 块）重测：
        真查询 top1 [0.580, 0.747]
        假查询 top1 [0.472, 0.538]      ★ 可分
      随机抽 100 块也可分。

    「各向异性」解释不了「2691 块为什么分得开」。真实原因是候选池污染。

可信的替代
    Trust or Abstain? A Self-Aware RAG Approach 的路线是【让 LLM 自己判】，
    那需要一次额外调用。本项目没有做。
    在这一层做好之前，诚实的行为是：检索结果不附带「置信度」这种伪信号。
"""

import os as _os
import sys as _sys

ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
from bili_digest import paths  # noqa: E402,F401

# 小候选池上的阈值，仅作记录 —— 全库检索时不可用
TOP1_HIGH = 0.55
TOP1_MID = 0.50
SEP_MID = 0.25


def confidence(con, query: str, k: int = 20) -> dict:
    """计算 top1 与分离度。

    ★ 返回值【不能当作「库里有没有」的判断】—— 全库检索下实测无效（见模块 docstring）。
    保留它只用于观测：想知道某次查询的相似度分布长什么样时可以调。
    """
    import numpy as np
    from bili_digest.retrieve import rag_core as rc
    from bili_digest.retrieve import retrieve as rv

    try:
        model = rc.deps()["model"]
        vindex = rc.VectorIndex(str(paths.VEC), readonly=True)
        # ★ 走 retrieve 的 block 粒度而不是直接查向量索引 ——
        #   那条路已经排除 comment/danmaku（见 retrieve.py 的 block 分支）。
        #   2026-10-30 复查：正是「候选池里混了 9.6 万条评论」让本判据在全库上失效，
        #   换成干净块后重测（3263 条 summary+subtitle_seg）：
        #     真查询 top1 中位 0.709 [0.543, 0.826]
        #     假查询 top1 中位 0.508 [0.475, 0.573]
        #   用 TOP1_HIGH=0.55 判「库里没有」：真查询误判 2/40（5%）、假查询识别 27/29（93%）。
        hits = rv.retrieve(con, vindex, query, granularity="block", top_k=k)
        texts = [str(h.get("text") or "")[:300] for h in hits if h.get("text")]
        if not texts:
            return {"top1": None, "separation": None, "note": "无干净块可算"}
        qv = np.array(list(model.query_embed([query]))[0], dtype=np.float32)
        qv /= (np.linalg.norm(qv) + 1e-9)
        D = np.array(list(model.embed(texts)), dtype=np.float32)
        D /= (np.linalg.norm(D, axis=1, keepdims=True) + 1e-9)
        sims = np.sort(D @ qv)[::-1]
        top1 = float(sims[0])
        sep = top1 - float(sims.mean())
        return {
            "top1": round(top1, 4),
            "separation": round(sep, 4),
            "n_blocks": len(texts),
            # 阈值是在「排除评论/弹幕的块集」上标的，直接查含评论的向量索引不适用。
            "note": "在干净块集上计算（已排除 comment/danmaku）",
        }
    except Exception as e:
        return {"top1": None, "separation": None, "error": type(e).__name__}


def main() -> int:
    import argparse
    from bili_digest import paths as _p
    _p.enable_utf8_stdout()
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB
    ap = argparse.ArgumentParser(description="观测一次查询的相似度分布（不用来判断有没有）")
    ap.add_argument("query")
    a = ap.parse_args()
    con = connect(DB)
    try:
        r = confidence(con, a.query)
        print("  查询: %s" % a.query)
        print("  top1=%s  分离度=%s" % (r.get("top1"), r.get("separation")))
        print("  %s" % r.get("note", r.get("error", "")))
    finally:
        con.close()


if __name__ == "__main__":
    main()