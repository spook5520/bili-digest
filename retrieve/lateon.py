# -*- coding: utf-8 -*-
"""lateon —— 用 mLateOn（多语言 ColBERT）对 item 粒度结果做晚交互重排

为什么需要
    item 粒度的排序信号此前只有 RRF 融合名次 —— 它反映的是「两路排名的融合」，
    不反映语义。实测（200 条 summary 源查询）：

        基线（RRF 直取）   R@10 98.0%  MRR 0.8793  top-1 81.5%
        晚交互重排         R@10 98.5%  MRR 0.9767  top-1 97.0%

    33 条从「不是第一名」变成「第一名」，2 条离开；符号检验 p = 1.9e-8。
    94% 的 MRR 提升来自【名次前移】而非翻转 —— 召回早就够了，差的是排序。

为什么是晚交互、不是 cross-encoder
    78 章试过 BAAI/bge-reranker-base：MRR −0.017、2438 ms/查询。
    差别不在模型大小，在【形态】：

        cross-encoder  每次为 (query, doc) 对做一次前向 → 20 个候选要 20 次，且不可缓存
        晚交互         query 与 doc 各自编码成 token 向量 → doc 侧【查询无关】，可预计算

    实测预计算后查询期只要 48 ms（含 query 编码），比 cross-encoder 快 50 倍。

几个实测出来的坑（都写进代码了）
    1. fastembed 的 TextEmbedding 对 bge-small-zh，embed/query_embed/passage_embed
       三者输出【逐元素完全相同】—— 但对 LateInteractionTextEmbedding 不适用，
       它的 query_embed 与 embed 是两条不同的计算路径。
    2. MaxSim 的绝对值【跨查询不可比】（AUC 0.694），因为每个 query 有自己的
       固定偏移（各向异性窄锥）。但在【同一次查询的候选之间】排序是完美的
       （pairwise 胜率 400/400）。所以这里只在候选间比较，绝不用绝对分。
    3. MaxSim 要用 sum 不是 mean：mean 会把不同长度文档的分数压到同一水平。

本模块的边界
    · 缓存不存在 → available() 返回 False，调用方跳过，不影响任何现有行为
    · 只覆盖 summary 块（item 粒度取的就是它），不覆盖 block/topic 粒度
    · 模型 1.25 GB，所以【默认不构建】，要显式 python kb.py lateon --build
"""

import hashlib
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
import paths  # noqa: E402,F401

import numpy as np


def _fingerprint(con) -> str:
    """缓存指纹：summary 块的 (条数, 最大 id, 文本总长)

    为什么不用内容全局哈希：那要读 597 条全文，每次启动都付一次 I/O。
    而这三个数对增、删、改都敏感：
      · 新增 → count 变、max_id 变
      · 删除 → count 变
      · 改写 → sum_len 变（长度相同的改写抓不到，可接受：重排用短文本，
        同长度改写对 token 向量影响极小）
    """
    row = con.execute(
        "SELECT COUNT(*), COALESCE(MAX(id), 0), COALESCE(SUM(LENGTH(text)), 0) "
        "FROM content_block WHERE kind = ?", ("summary",)).fetchone()
    return "summary:%d:%d:%d" % (row[0], row[1], row[2])


def cache_meta_path():
    return paths.LATEON_CACHE.with_suffix(".meta")


def available(con=None) -> bool:
    """缓存存在且指纹匹配 → 可用。任何异常都当作不可用（宁可不重排也不要报错）"""
    try:
        if not paths.LATEON_CACHE.is_file():
            return False
        if con is None:
            return True
        meta = cache_meta_path()
        if not meta.is_file():
            return False
        return meta.read_text(encoding="utf-8").strip() == _fingerprint(con)
    except Exception:
        return False


def build(con, force: bool = False, batch: int = 32, verbose: bool = True) -> dict:
    """预计算所有 summary 的 token 向量并落盘

    返回 {"built": bool, "items": int, "seconds": float, "mb": float}
    force=False 且缓存指纹匹配时直接返回 built=False（不重复计算）。
    """
    import time
    fp = _fingerprint(con)
    if not force and available(con):
        return {"built": False, "items": 0, "seconds": 0.0, "mb": 0.0, "reason": "cache is current"}

    from fastembed import LateInteractionTextEmbedding
    os.environ.setdefault("HF_ENDPOINT", paths.HF_ENDPOINT)
    os.environ["HF_HUB_DISABLE_XET"] = "1"       # xet 后端会 401，走传统 HTTP

    rows = con.execute(
        "SELECT item_uid, text FROM content_block WHERE kind = ? GROUP BY item_uid",
        ("summary",)).fetchall()
    uids = [r[0] for r in rows]
    texts = [str(r[1] or "")[:400] for r in rows]
    if verbose:
        print("  待编码 %d 条 summary" % len(uids), flush=True)

    model = LateInteractionTextEmbedding(model_name=paths.LATEON_MODEL,
                                        cache_dir=str(paths.MODELS_DIR))
    t0 = time.time()
    arrs = {}
    for i in range(0, len(uids), batch):
        chunk_u = uids[i:i + batch]
        chunk_t = texts[i:i + batch]
        for u, v in zip(chunk_u, model.embed(chunk_t)):
            arrs[u] = np.asarray(v, dtype="float32")
        if verbose and i % (batch * 5) == 0:
            print("    %d/%d  %.0f 秒" % (i, len(uids), time.time() - t0), flush=True)
    secs = time.time() - t0

    # 键名里 ":" 换成 "_"（npz 的键不能带冒号之外还有别的限制，稳妥起见统一替换，
    # 读回时只还原第一个 —— item_uid 形如 "bilibili:BV1xxx"，冒号只出现一次）
    out = {u.replace(":", "_", 1): arrs[u] for u in uids}
    paths.LATEON_CACHE.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(str(paths.LATEON_CACHE), **out)
    cache_meta_path().write_text(fp, encoding="utf-8")
    mb = paths.LATEON_CACHE.stat().st_size / 1e6
    if verbose:
        print("  已写 %s（%.1f MB · %d 条 · %.1f 秒）" % (
            paths.LATEON_CACHE, mb, len(uids), secs))
    return {"built": True, "items": len(uids), "seconds": secs, "mb": mb}


_CACHE = {"fp": None, "enc": None, "model": None}


def _load(con):
    """按指纹缓存在进程内 —— 同一进程内多次检索不重复读盘"""
    fp = _fingerprint(con)
    if _CACHE["fp"] == fp and _CACHE["enc"] is not None:
        return _CACHE["enc"]
    if not paths.LATEON_CACHE.is_file():
        return None
    try:
        z = np.load(str(paths.LATEON_CACHE))
        enc = {k.replace("_", ":", 1): z[k] for k in z.files}
    except Exception:
        return None
    _CACHE["fp"], _CACHE["enc"] = fp, enc
    return enc


def _model():
    if _CACHE["model"] is None:
        from fastembed import LateInteractionTextEmbedding
        os.environ.setdefault("HF_ENDPOINT", paths.HF_ENDPOINT)
        _CACHE["model"] = LateInteractionTextEmbedding(
            model_name=paths.LATEON_MODEL, cache_dir=str(paths.MODELS_DIR))
    return _CACHE["model"]


def maxsim(qv, dv) -> float:
    """标准 MaxSim：query 每个 token 对 doc 所有 token 取 max，再【求和】

    ★ 用 sum 不用 mean —— mean 会把「文档长短」变成一个隐藏权重，
      实测对短文档系统性偏高。这里候选都是同一条目的一条 summary，
      长度接近，所以 sum 与 mean 的排序差别不大；但 sum 是 ColBERT 的定义，
      保持与论文一致，避免以后换数据时出现说不清的偏差。
    """
    q = np.asarray(qv, dtype="float32")
    d = np.asarray(dv, dtype="float32")
    return float((q @ d.T).max(axis=1).sum())


def rerank(con, question: str, uids: list) -> list:
    """对候选 item 做晚交互重排；缓存不可用时原样返回（长度与顺序都不变）

    只在【候选之间】比较分数，不用绝对分（见模块 docstring 第 2 条）。
    """
    if not uids:
        return uids
    enc = _load(con)
    if not enc:
        return uids
    cand = [u for u in uids if u in enc]
    if len(cand) < 2:
        return uids
    try:
        model = _model()
        qv = np.asarray(list(model.query_embed([question]))[0], dtype="float32")
    except Exception:
        return uids
    scored = sorted(((u, maxsim(qv, enc[u])) for u in cand), key=lambda kv: -kv[1])
    order = [u for u, _ in scored]
    # 没有向量的候选按原顺序附在末尾，不丢结果
    rest = [u for u in uids if u not in enc]
    return order + rest