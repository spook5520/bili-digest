#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
partitioned_search —— 分区检索（修「尺度不可比」缺陷）

深究得出的根因：
  我把 9.5 字的弹幕、14 字的字幕行、153 字的段落、148 字的 meta
  全塞进同一个向量空间做竞争。但它们的「块间独立度」完全不同：

    内容源     平均长度   R@1     块间独立性
    danmaku     9.5 字   91.2%   高（不同人不同话，表述各异）
    comment    27.6 字   86.0%   中高
    meta      148.5 字   83.6%   高（一条视频一个）
    subtitle   14.0 字   67.3%   极低（同一语流被时间轴切开）
    subtitle_seg 153.1字  66.5%   中（段落内仍同源）

  决定判别力的不是长度，是 (d⁻-d⁺)/d⁺ —— 正例与负例的距离间隔。
  字幕的 d⁻ ≈ d⁺（相邻句共享核心词），间隔趋近 0，任何模型都分不开。

  bge-base 在字幕上更差（38.5%）恰好印证：它维度更高、距离更集中
  （distance concentration），把本已很小的间隔压得更小。

做法：
  ① 按 kind 分区，各自独立召回 top-k
  ② 各分区内先做「局部归一化」，抵消不同分区的相似度尺度差异
     （短块相似度普遍更高，长块更低 —— 不归一化则短块垄断结果）
  ③ 分区结果按归一化分数融合，保留来源标记

  这比「混在一起排」更接近真实需求：用户搜"视频里讲什么"时
  该拿到段落级结果，搜"哪句话"时才拿细块。
"""

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


import json
import math
import sqlite3
import sys
import time
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent

from bili_digest.paths import DB, VEC, EMBED_MODEL  # noqa: E402

# ── 分区配置 ──
# 默认值内置，可被 partitions.json 覆盖（不同知识库的块类型不同，
# sigmoid 参数也该能调而不用改代码）。
# 分区依据是「块间独立度」，不是「数据来源」：
#   seg   段落级    独立语义单元（字幕段/标题简介）—— 块间距离大，判别力强
#   short 短句级    天然独立（弹幕是不同人不同话，评论是不同人发言）
#   line  行级      连续语流被时间轴切开，块间高度相似 —— 判别力弱
DEFAULT_CONFIG = {
    "partitions": {
        "seg":   {"kinds": ["subtitle_seg", "meta"], "weight": 1.0},
        "short": {"kinds": ["danmaku", "comment"], "weight": 0.9},
        "line":  {"kinds": ["subtitle"], "weight": 0.65},
    },
    # sigmoid 中心/斜率：用实测相似度分布定的，不是抄的
    #   0.95→0.86  0.85→0.65  0.80→0.50  0.75→0.35  0.70→0.15
    "sigmoid": {"center": 0.80, "slope": 12.0},
    # 门控：分区内最高相似度低于此值视为「该分区无相关内容」
    "min_sim": 0.72,
}

CONFIG_PATH = HERE / "partitions.json"

def _load_config(path: Path = None) -> dict:
    """载入分区配置（文件不存在则用默认值）"""
    p = Path(path) if path else CONFIG_PATH
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))   # deep copy
    if p.exists():
        try:
            user = json.loads(p.read_text(encoding="utf-8"))
            for k, v in user.items():
                if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    for kk, vv in v.items():
                        if isinstance(vv, dict) and isinstance(cfg[k].get(kk), dict):
                            cfg[k][kk].update(vv)
                        else:
                            cfg[k][kk] = vv
                else:
                    cfg[k] = v
        except Exception as e:
            import sys as _s
            print(f"  [!] partitions.json 解析失败，用默认值：{e}", file=_s.stderr)
    return cfg

_CFG = _load_config()

def _partitions() -> dict:
    """返回 {分区名: kinds 列表}"""
    return {k: v["kinds"] for k, v in _CFG["partitions"].items()}

def _weight(name: str) -> float:
    return float(_CFG["partitions"].get(name, {}).get("weight", 1.0))


def _norm_scores(scores: list[float]) -> list[float]:
    """分区内归一化（保留绝对尺度信息）

    为什么不能纯用 min-max：
      s' = (s-lo)/(hi-lo) 会把该分区的最高分必然映射成 1.0，
      与绝对相关性无关。实测「Frida hook」这个查询下，
      seg 分区（标题简介）整体不相关，但它的最高分块仍得 1.0，
      挤掉了真正相关的评论 —— 归一化制造了虚假高分。

    改用「以绝对相似度为基准的 sigmoid」：
      保留绝对尺度（不相关就不给高分），同时压缩 0.7~0.95 这个窄区间
      （短文本相似度普遍偏高，线性映射会挤在一起）。
      中心/斜率从 partitions.json 读，默认 0.80 / 12.0（按实测分布定）：
        raw 0.95 → 0.86     raw 0.80 → 0.50     raw 0.70 → 0.15
        raw 0.90 → 0.77     raw 0.75 → 0.35     raw 0.60 → 0.02
    """
    center = float(_CFG["sigmoid"]["center"])
    slope = float(_CFG["sigmoid"]["slope"])
    out = []
    for s in scores:
        try:
            out.append(1.0 / (1.0 + math.exp(-(float(s) - center) * slope)))
        except OverflowError:
            out.append(0.0 if s < center else 1.0)
    return out

def _load_index():
    """直接加载 usearch 索引

    不用 rag_core.VectorIndex：它的 search() 只返回 keys、丢掉距离，
    而分区归一化必须要距离（分区内 min-max 要靠原始相似度）。
    """
    from usearch.index import Index, MetricKind, ScalarKind
    from bili_digest.paths import EMBED_DIM
    # 维度从 paths.EMBED_DIM 读，【不写死】。原先写的是 512，旧模型
    # （bge-small-zh-v1.5）恰好是 512 维，所以没暴露；换 Qwen3 后是 1024 维，
    # 写死会静默出错 —— usearch 不会因 ndim 对不上而报错，只会加载出一个维度
    # 错配的索引，检索结果全乱或为空。rag_core 一直是从 EMBED_DIM 取的。
    idx = Index(ndim=EMBED_DIM, metric=MetricKind.Cos, dtype=ScalarKind.F32)
    # ★ 走 resolve_current_path，不要直接用 paths.VEC（2026-11-04）。
    #
    #   索引是「版本化文件名 + CURRENT 指针」，而 paths.VEC 是固定名
    #   vectors.usearch —— 它只在「从未重建过」的布局里存在。
    #   实测：清理旧代时删了 vectors.usearch（262 MB 旧版），
    #   于是这里 load 报 RuntimeError: Missing file!，而库里真正在用的
    #   vectors.1793731092.usearch（CURRENT 指向）完好无损。
    #
    #   同一件事此前在 check_index / test_both_paths_agree 上各犯过一次
    #   （health 报「缺 82389」那个 bug）—— 这是第三处。
    from bili_digest.retrieve.rag_core import resolve_current_path as _rcp
    idx.load(str(_rcp(VEC)))
    return idx

def search(con, vi, model, query: str, top_k: int = 8,
           partitions: dict = None, per_partition: int = 20,
           item_filter: str = None, min_sim: float = None) -> list[dict]:
    """分区检索：各分区独立召回 → sigmoid 归一化 → 门控 → 加权融合

    min_sim：分区内最高相似度低于此值视为「该分区无相关内容」，整区丢弃。
            这是必需的 —— 归一化只能排相对次序，不能判断「有没有」。

            ★ 而它【不可靠】—— 实测（6 条「库里有」+ 5 条「库里没有」）：
                有内容：0.636 0.703 0.765 0.816 0.819 0.846
                无内容：0.517 0.550 0.610 0.625 0.756
              两者【重叠】（0.756 > 0.636），没有任何阈值能完全分开。
              当前 0.72 会误丢 2 条有内容的、误留 1 条无内容的；
              0.65 是同样的总量（1+1）。改阈值的收益微小，故不改。
              所以这个门控的作用是【挡掉明显不相关的】，不是精确判别；
              边界附近的误判是它的固有代价。

            默认从 partitions.json 读（0.72）。
    """
    import numpy as np
    parts = partitions or _partitions()
    if min_sim is None:
        min_sim = float(_CFG.get("min_sim", 0.72))

    # 与 hybrid 同一口径：全角输入不归一化会让召回归零（见 rag_core.normalize_query）
    from bili_digest.retrieve.rag_core import normalize_query
    query = normalize_query(query)

    qv = np.array(list(model.query_embed([query]))[0], dtype=np.float32)
    qv = qv / (np.linalg.norm(qv) + 1e-9)

    total = sum(per_partition for _ in parts)
    r = vi.search(qv, min(total * 3, 400))
    # usearch 在结果不足 k 条时用 (2^64-1) 填充 keys —— 必须滤掉（2026-11-04 修）。
    #
    # 那是它的 sentinel，不是真实 key。tolist() 会把它变成 Python int，
    # 而它超出 SQLite 的 int64 上限 —— 下面 WHERE cb.id=? 直接
    # OverflowError: Python int too large to convert to SQLite INTEGER。
    #
    # VectorIndex.search 里早就有这行过滤，而这里用的是 usearch 的【原始 Index】
    # （vi 不是 VectorIndex），于是绕过了那层封装 —— 同一件事两处实现，
    # 一处过滤一处不过滤。实测：删掉 236,911 个 subtitle 向量后空槽变多，
    # 这条路立刻开始溢出。
    _SENTINEL = (1 << 64) - 1
    _raw_k = r.keys.tolist()
    _raw_d = r.distances.tolist()
    keys = [k for k in _raw_k if k != _SENTINEL]
    dists = [d for k, d in zip(_raw_k, _raw_d) if k != _SENTINEL]

    rows = {}
    for k, d in zip(keys, dists):
        row = con.execute(
            "SELECT cb.id,cb.item_uid,cb.kind,cb.offset_sec,cb.text,"
            "cb.author,cb.weight,i.title,i.url,i.item_id "
            "FROM content_block cb JOIN item i ON i.uid=cb.item_uid "
            "WHERE cb.id=?", (int(k),)).fetchone()
        if not row:
            continue
        if item_filter and row["item_uid"] != item_filter:
            continue
        rows[int(k)] = (dict(row), 1.0 - float(d))

    out = []
    dropped = []
    for pname, kinds in parts.items():
        cand = [(k, v[0], v[1]) for k, v in rows.items() if v[0]["kind"] in kinds]
        if not cand:
            continue
        cand.sort(key=lambda x: -x[2])
        # 门控：该分区最高相似度过低 → 整区丢弃，不给「矮子里拔将军」的机会
        if cand[0][2] < min_sim:
            dropped.append((pname, round(cand[0][2], 3)))
            continue
        cand = cand[:per_partition]
        normed = _norm_scores([c[2] for c in cand])
        w = _weight(pname)
        for (k, row, raw), s in zip(cand, normed):
            out.append({
                "block_id": k, "item_uid": row["item_uid"],
                "kind": row["kind"], "partition": pname,
                "text": row["text"], "title": row["title"],
                "url": row["url"], "item_id": row["item_id"],
                "offset_sec": row["offset_sec"], "author": row["author"],
                "raw_sim": round(raw, 4),
                "part_score": round(s * w, 4),
            })

    out.sort(key=lambda x: -x["part_score"])
    if dropped:
        out.append({"_dropped_partitions": dropped})
    return out[:top_k]

def main() -> int:
    import argparse
    import os
    os.environ.setdefault("HF_ENDPOINT", paths.HF_ENDPOINT)
    ap = argparse.ArgumentParser(description="分区检索")
    ap.add_argument("query")
    ap.add_argument("--top-k", type=int, default=8)
    ap.add_argument("--item", help="限定条目")
    a = ap.parse_args()

    from bili_digest.retrieve import rag_core as rc
    from fastembed import TextEmbedding
    con = sqlite3.connect(str(DB))
    con.row_factory = sqlite3.Row
    vi = _load_index()
    model = TextEmbedding(model_name=EMBED_MODEL, cache_dir=str(paths.MODELS_DIR))

    t0 = time.time()
    hits = search(con, vi, model, a.query, a.top_k, item_filter=a.item)
    dt = time.time() - t0

    print(f"  查询「{a.query}」  {dt*1000:.0f}ms\n")
    for i, h in enumerate(hits, 1):
        loc = {"subtitle_seg": "段落", "subtitle": "字幕行", "danmaku": "弹幕",
               "comment": "评论", "meta": "标题简介"}.get(h["kind"], h["kind"])
        tm = ""
        if h["offset_sec"] is not None:
            m, s = divmod(int(h["offset_sec"]), 60)
            tm = f" {m:02d}:{s:02d}"
        print(f"  [{i}] {h['part_score']:.3f} [{h['partition']}/{loc}]{tm} "
              f"{h['text'][:56]}")
        print(f"        ← 《{str(h['title'])[:36]}》")
    con.close()

if __name__ == "__main__":
    main()
