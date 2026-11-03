"""章节切分 —— 按 seg 的语义边界合并，而不是硬切 5 分钟

为什么改：5 分钟硬切切出来的是「时间片」不是「章节」。
  一节 40 分钟的课，真正的章节可能是 8 个（5 分钟）也可能 3 个（13 分钟）。
  **而「切错了，标题再好也没用」** —— 一个叫「垃圾回收」的章节如果横跨了
  「闭包」和「原型链」，那标题反而误导。

依据（另一路查的）：
  Chapter-Llama（CVPR 2025）做「切分 + 标题」拿到 45.3 F1，此前 SOTA 26.7 ——
  **即使最好的方案 F1 也只有 0.45**，说明章节这个任务本身很软。
  而 TextTiling 在口语上需要专门调参（CMU 那篇的标题就是「Optimal TextTiling
  parameters for English and Spanish Callhome dialogs」）—— 因为口语的重复来自
  「那么/这个/就是说」，噪声被当信号。

  **所以这里不试图做「语义分割」，只做「语义边界处的合并」：**
  seg 已经是 seg_boundary 按语义切过的（停顿 + 余弦跳变），它已经去过噪。
  在 seg 级别算相邻相似度，比在词级别算 TextTiling 稳得多。
"""
import sys


def _cos(a, b):
    import numpy as np
    na = float(np.linalg.norm(a)); nb = float(np.linalg.norm(b))
    if na == 0 or nb == 0:
        return 0.0
    return float(np.dot(a, b) / (na * nb))


def chapters_semantic(con, item_uid, min_sec: int = 180, max_sec: int = 480,
                      drop: float = 0.30, max_n: int = 16):
    """按 seg 的语义相似度合并到 [min_sec, max_sec]

    cut 的条件（满足任一）：
      ① 相邻 seg 的相似度 < 该视频中位数 * (1 - drop)   —— 话题切换
      ② 当前组时长 >= max_sec                          —— 太长了必须切
    而不 cut 的条件：当前组时长 < min_sec               —— 太短不切

    返回 [{"t": 秒, "text": 代表句, "n": 段数}]；拿不到向量时返回 []。
    """
    rows = list(con.execute(
        "SELECT offset_sec, text FROM content_block "
        "WHERE item_uid=? AND kind='subtitle_seg' ORDER BY offset_sec",
        (item_uid,)))
    if len(rows) < 6:
        return []
    texts = [" ".join((r["text"] or "").split())[:200] for r in rows]
    # ★ 复用检索层已有的编码入口（rag_core.deps），不要自己 new 一个模型。
    #   这一夜已经踩过一次：先写了 OnnxEmbedder()，而它的类名和构造参数都不是那样
    #   （真实类名 OnnxEmbedder 且要 model_dir，而检索实际用的是 fastembed）。
    #   **同一个能力两处实现** —— 这正是本项目反复出问题的形状。
    try:
        import numpy as _np
        from bili_digest.retrieve import rag_core as _rc
        _model = _rc.deps()["model"]
        vecs = _np.array([list(v) for v in _model.passage_embed(texts)],
                         dtype=_np.float32)
    except Exception:
        return []
    sims = [_cos(vecs[i], vecs[i + 1]) for i in range(len(vecs) - 1)]
    if not sims:
        return []
    med = sorted(sims)[len(sims) // 2]
    thr = med * (1 - drop)
    groups, cur = [], [0]
    for i in range(1, len(rows)):
        t0 = rows[cur[0]]["offset_sec"] or 0
        t1 = rows[i]["offset_sec"] or 0
        span = t1 - t0
        if span >= max_sec or (sims[i - 1] < thr and span >= min_sec):
            groups.append(cur)
            cur = [i]
        else:
            cur.append(i)
    if cur:
        groups.append(cur)
    # 太碎就合并相邻小组
    while len(groups) > max_n:
        k = min(range(len(groups) - 1),
                key=lambda j: (rows[groups[j + 1][0]]["offset_sec"] or 0)
                - (rows[groups[j][0]]["offset_sec"] or 0))
        groups[k:k + 2] = [groups[k] + groups[k + 1]]
    out = []
    for g in groups:
        if len(g) < 2:
            continue
        best = max((rows[i] for i in g),
                   key=lambda x: len((x["text"] or "").strip()))
        txt = " ".join((best["text"] or "").split())[:96]
        if txt:
            out.append({"t": int(rows[g[0]]["offset_sec"] or 0),
                        "text": txt, "n": len(g)})
    return out