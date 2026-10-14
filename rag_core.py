#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
rag_core —— 检索核心（混合检索：HNSW 向量 + jieba 全文）

为什么这样分层：

  向量路   usearch HNSW
    暴力扫描是 O(n·d)。按实测锚点外推（2678 条 6.95ms），
    200 万条会到 5 秒级 —— 不可用。
    HNSW 是 O(log n·d·ef)：n 从 1 万涨到 200 万，log 只从 13.3 到 20.9，
    延迟增幅约 1.6 倍。代价是近似召回（95~99%），靠 ef 调节。

  关键词路  SQLite FTS5 + jieba 预分词
    trigram 对 2 字中文词零召回（实测：枪械/造枪/鲁迅/原神 全为 0），
    只能靠 LIKE 兜底，而 LIKE 是全表扫描。
    jieba 预分词后 2 字词正常（0→10），4 字短语召回更好（3→5），
    且走索引而非全表扫描。
    不用 tantivy-py：它默认对中文不分词，且 Python 绑定未暴露
    TokenizerManager，无法注册自定义分词器。

  融合      RRF（Reciprocal Rank Fusion）
    两路分数量纲不同（距离 vs BM25），RRF 只融合排名，无需校准。
    叠加字面命中加权：纯语义会被泛化短句淹没（"各说各的"曾挤掉真正相关的）。

  重排      交给 LLM（见 bili_rag.py 的 ask_llm_merged）
    不下 bge-reranker-base：官方只有 FP32 ONNX（1060.9 MB），
    且 cross-encoder 的 pair 输入在 CPU(AVX2) 上比 LLM 方案更慢。
"""

import math
import re
import sqlite3
import sys
import time
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

sys.path.insert(0, str(Path(__file__).parent))
from core_schema import (KIND_COMMENT, KIND_DANMAKU, KIND_META, KIND_SUBTITLE,
                         connect, now_sec)
# 无信息块的判据定义在 core_schema（FTS 写入、检查工具都要用同一口径）
from core_schema import MIN_INFO_CHARS, info_len  # noqa: E402
from paths import EMBED_MODEL, EMBED_DIM

# ── 检索参数 ──
# ── 检索参数（已用 calibrate.py 在 9847 块 / 1809 查询上标定）──
#
# CANDIDATE_K  每路召回候选数。决定召回硬上界（RRF 只能重排已召回的）。
#              实测 cand 32→128 使 R@1 +1.77pt，代价 +0.14ms/查询；
#              128→256 只 +0.39pt 却 +0.26ms，性价比拐点在 128。
#              对比：换 bge-base 编码慢 2 倍且 R@1 -3pt，故扩候选池远优于换模型。
CANDIDATE_K = 128

# RRF_K        RRF 平滑常数。实测 k=10/30/60 的 R@1 差异在 0.0006（噪声级），
#              本场景不敏感，保留标准值 60。
RRF_K = 60

# LITERAL_BOOST 字面命中加权。实测 +4.97pt（1.0→1.5），是本项目最有效的单参数。
#              注意它的作用是「硬性支配」而非「线性加权」：
#                 RRF 双路 rank1 = 2/(60+1) = 0.03279
#                 RRF 单路 rank1 = 1/(60+1) = 0.01639
#                 支配阈值 = 2.00
#              即 boost≥2.0 后，任何字面命中项必然排在非命中项之前，
#              分数完全饱和（实测 2.0/3.0/4.0 的 R@1 恒为 0.9237，与推导吻合）。
#              所以取 2.0：恰好达到支配，再大无意义。
LITERAL_BOOST = 2.0

# SHORT_CHARS / SHORT_PENALTY  短块降权。
#
# 为什么需要：弹幕里大量「666」「Too」「Yukikaze」这类无信息量的短块，
#   而 LITERAL_BOOST 的作用是「让字面命中硬性支配排序」——
#   于是这些短块只要碰上一个查询词就冒到前排（实测「我收藏里关于 RAG
#   都讲了什么」的 top1 是弹幕「Too」）。
#
# 为什么不直接删：像「Frida」「RPC」「Hook」这类专有名词本身就很短，
#   它们是【有效命中】。长度区分不了「噪声短块」与「有效短块」，
#   所以只能降权 —— 有长块可选时短块排后面，没有长块时它仍能被看到。
#   这是「硬约束难定，就用软约束」。
SHORT_CHARS = 12

# 最小信息量：去掉空白与符号后剩下的实义字符数（汉字/字母/数字）下限。
# 低于此值的块（emoji、单字、纯标点）不参与索引与 FTS ——
# 它们的向量没有区分度（与任何查询都相近），会在候选池里挤掉真正相关的内容。
# 实测全库 60289 块里有 2537 块（4.2%）低于 2；而某些查询的 top-10 里
# 这类块能占到 8/10（查「Obsidian 双链」命中一堆 emoji 评论）。
# 定义在 core_schema（FTS 写入与检查工具也要用同一口径）。

# ★ 短惩罚的方向有依据，而它的数值【不敏感】—— 两项都是实测出来的
#
#   方向（Clarke, "Length Normalization in the Era of Neural Rankers",
#         EVIA 2019）：
#     传统检索偏向长文档（更可能相关），而返回「长的无关文档」不受惩罚 ——
#     虽然用户要花时间扫描。而在相似度可直接从文本算出的排序方式下，
#     这个做法越来越不合适；该「return precisely the required information
#     and no more」。所以「长块不加分、短块略降权」的方向是对的。
#
#   数值（用改写档查询测 5 组取值，判定结果复用缓存）：
#       SHORT_PENALTY=1.0（不惩罚）  nDCG@10 0.8013   ← 对照组
#       0.7 / 0.55 / 0.4 / 0.2       nDCG@10 0.8113（【四组完全相同】）
#     零差 7/8 —— 8 条查询里 7 条的结果不受影响。
#     原因：候选池里排在前面的本来就不是短块，而短惩罚只改短块的排名，
#     于是它对 top-10 几乎没有作用。
#
#   → 所以 0.55 保留，但它【不再是拍的了】：方向有出处，而数值落在一个
#     不敏感区间里（0.2~0.7 无差别）。要做的是【不再为它调参】——
#     实测「现状 vs 不惩罚」的差 +0.0100，而该样本量下可检测的下限是 0.1172，
#     所以任何在这个量级上的调参都测不出来（那是之前反复踩的坑）。
#
#   顺带记下 Clarke 那篇指出的、比短惩罚更根本的一件事：
#   「返回精确的单元，不多不少」。本项目的 -g seg（段级）与按 kind 过滤
#   正是这个方向；而默认返回仍偏向长块 —— 那才是更值得动的地方，
#   而不是继续微调这个惩罚系数。
SHORT_PENALTY = 0.55

# KIND_WEIGHT  按来源给内容分层权重。
#
# ★ 一个查过、有解释、且有应对的现象：派生块在检索里被放大 39.8 倍
#
#   数据（10 条查询 × top-10，对比库内占比）：
#     派生块（summary/insights/key_points/audience/seg_summary）：
#        库内 0.7%  →  命中 26.0%   （放大 36.0×）
#     meta：库内 0.2% → 命中 11.2%（放大 56×）
#     danmaku：库内 71% → 命中 17.5%（被 0.45 压住，这个方向是对的）
#     原始块整体：平均命中占比 68%
#
#   曾考虑给派生块降权（理由：Clarke 说要「返回精确的单元」，
#   而派生块是 LLM 二手加工的）。核查后【决定不改】，三条理由：
#
#     ① Clarke 讲的是【长文档内部】无关内容多、用户要逐字扫；
#        而本项目是【块级检索】—— 块已经切好了，「精确单元」这件事
#        在架构上已经做到。他的论点在这里不完全适用。
#     ② 派生块匹配得好【有正当原因】：它们是规范书面语，与用户打字的
#        语体一致，向量与 BM25 都天然更近。这不是缺陷，是正常行为。
#     ③ 而「派生 vs 原始」取决于查询意图 —— 想知道【结论】时摘要更好，
#        想找【那句原话】时原始块更好。实测两类查询各占一边：
#          具体型（Frida hook / 提取静态变量 / Obsidian 双链）→ 原始块 70~100%
#          主题型（GTA 交通标志 / 夜之城失业率 / CRT 显示器）→ 原始块 30~40%
#        系统在跟着意图走，而不是错。
#
#   而项目【已经有】回到原始的路，且实测有效：
#     对三个主题型查询做 kinds 过滤（只留 subtitle/subtitle_seg/danmaku/comment），
#     三个都取满 10/10 条原始块，且首条正是要的那种精确证据 —— 例如
#     「夜之城失业率」→ [subtitle_seg]「公布就业数据前 我先给大家补点背景打底
#     先给大家报几个失业率数值做参照」。
#
#   → 所以不改 KIND_WEIGHT。这是第三次「验证后决定不造」
#     （前两次：MMR 的成因不是我以为的那个；pin/restore 的防护已经在场）。
#     而这三条的共性：**先问「这个现象有没有解释、有没有已有对策」，
#     再问「要不要加东西」** —— 顺序反了就会造出一堆没必要的机制。
#
# 实测依据（对照实验：现状 / 弹幕降权 / 排除弹幕，6 条查询）：
#   content_block 的分布是 danmaku 42821(71%) / comment 13836(23%) /
#   subtitle+subtitle_seg 3035(5%) —— 弹幕在数量上占绝对多数。
#   但 5/6 的查询三种模式结果完全一致，只有一条变了：
#     「光刻机的光源是怎么造出来的」现状 top1 = 弹幕「出息了，我来学造光刻机了」，
#     降权后 top1 = audience「有观众认为光刻机与空间站一样…」（相关）。
#   也就是说，弹幕干扰不是普遍问题，而是【在字幕稀缺的条目上】才发作：
#   那期字幕少，弹幕的数量优势就压过了内容的密度优势。
#
# 所以这不是「删掉弹幕」（弹幕有它不可替代的信息 —— 如「15分20秒」这种
# 定位、以及观众反应本身），而是【按来源的证明力分层】：
#   内容（字幕/提炼产物）> 评论 > 弹幕
# 弹幕是「观众对内容的反应」，评论是「观众较完整的表达」，
# 两者都不该与内容本身平权。
#
# ★ 显式写出所有 kind —— 此前只写了两个，其余走默认 1.0。
#   而「默认恰好等于意图」是靠不住的：读代码的人看不出
#   「summary 是内容本身」是决定还是漏写。实测也证明了这点 ——
#   跑 80 条标题档查询，统计【结果里各 kind 的占比】对照【库内占比】：
#
#       kind         结果占比   库内占比
#       comment       37.0%     23.0%
#       meta          13.5%      0.2%   ← 67 倍放大
#       key_points    10.8%      0.2%
#       summary       10.0%      0.2%
#       danmaku        7.2%     71.0%   ← 10 倍压缩
#       insights       5.8%      0.2%
#
#   派生类（summary/key_points/insights）从 0.2% 放大到 10% 上下，
#   靠的就是「没写条目 → 默认 1.0」+「提炼产物通常 ≥12 字不被短惩罚」
#   +「信息密度高、语义匹配好」。这个结果【方向是对的】
#   （提炼产物本就该比弹幕更常被召回），但过程是隐式的，所以现在写明白。
#
#   弹幕的 7.2% 值得单独看：它有 20% 是「有信息」的（用纠错/补充/提问/
#   专名等代理标记估的，42823 条全量），据此「该占」约 14%（71%×20%），
#   而实际 7.2% —— 低于该值一半。差额来自短惩罚的叠加：
#   弹幕中位长度 8 字，而 SHORT_CHARS=12，所以一半以上先 ×0.55，
#   再 ×0.45（本表的 danmaku 项）→ 实际 0.2475。
#   但我【不直接改这个数】：标题档评估已经饱和（R@1=100%，改阈值无变化），
#   测不出改动的好坏。要调它得先有一套能分辨的评估（见 README 的检索基线）。
KIND_WEIGHT = {
    # ── 内容本身（信息密度最高，不该与观众反应平权）──
    "subtitle": 1.0,
    "subtitle_seg": 1.0,
    "summary": 1.0,
    "key_points": 1.0,
    "insights": 1.0,
    "audience": 1.0,
    "growth": 1.0,
    "meta": 1.0,
    # 人的批注：与内容同权（不给特权 —— 只有 3 条，给特权无从验证；
    # 而它本身也是内容，1.0 已经足够让它被检索到）
    "annotation": 1.0,
    # ── 观众反应（分层）──
    "comment": 0.85,
    "danmaku": 0.45,
}


def cliff(hits: list, min_ratio: float = 0.6, min_keep: int = 2) -> dict:
    """相关度断崖：找分数排序里的「骤降点」

    为什么用【相邻比值】而不是绝对分数差（一次失败的经验）：
      assess.py 曾想做「检索质量自评估」，用分数落差 / 覆盖度 / 来源集中度
      三个信号，实测全线失效。根因是它依赖【绝对相似度】——
      而中文任意两段文本的余弦相似度都在 0.7~0.9，绝对值没有判别力。
      相邻比值是【尺度无关】的：不管整体分数高还是低，
      「第 1 条比第 2 条高一倍」这件事本身就有意义。
      同一个目标换个可比量，就成了。

    实测 8 条查询的断崖分布：
      强断崖（比值 0.35~0.48）落在第 2 条后 —— 有【一条突出的结果】
      弱断崖（比值 0.86~0.87）落在第 3/6 条后 —— 分数齐平
    → 断崖同时是【两个信号】：

      ① 截断依据  强断崖之后的结果基本是填充，多给一条就是多收一次注意力费
                  （固定返 8 条是价格不敏感的：不管结果多好都让你扫 8 条）
      ② 不确定提示  没有断崖（全齐平）说明【库里可能没有真正相关的】——
                  这是 assess 想做的事，用比值做到了

    返回 {"cut": 建议保留条数, "ratio": 断崖比值, "flat": 是否齐平}
    """
    if len(hits) < 2:
        return {"cut": len(hits), "ratio": None, "flat": True}
    ss = [(h.get("score") or 0) for h in hits]
    ratios = []
    for i in range(len(ss) - 1):
        ratios.append((ss[i + 1] / ss[i]) if ss[i] else 1.0)
    mi = min(range(len(ratios)), key=lambda i: ratios[i])
    r = ratios[mi]
    # 齐平：最小的相邻比值都不低 → 没有突出的，也没有断层
    flat = r >= 0.85
    cut = len(hits)
    if r < min_ratio:
        cut = max(mi + 1, min_keep)          # 断崖处截断（保底 min_keep 条）
    return {"cut": cut, "ratio": round(r, 3), "flat": flat}

# 默认返回条数
DEFAULT_TOP_K = 8

# ── 向量模型 ──

# ── FTS 停用词：虚词会让关键词路召回崩坏 ──
STOPWORDS = set(
    "的 了 吗 呢 吧 啊 哦 嗯 是 在 和 与 或 有 没 不 这 那 个 我 你 他 她 它 "
    "什么 怎么 哪些 哪个 如何 为什么 关于 讨论 相关 一下 一些 这个 那个 "
    "可以 是否 哪里 哪些 多少".split())


# ─────────────────────── 依赖 ───────────────────────
_cache = {}


def deps(need_embed: bool = True):
    """按需加载依赖；缺 usearch 时退到 numpy 暴力（小规模仍可用）"""
    if not need_embed:
        return _cache
    if _cache.get("ready"):
        return _cache
    import os
    os.environ.setdefault("HF_ENDPOINT", __import__("paths").HF_ENDPOINT)
    import numpy as np
    _cache["np"] = np
    try:
        from usearch.index import Index, MetricKind, ScalarKind
        _cache["usearch"] = (Index, MetricKind, ScalarKind)
        _cache["vec_mode"] = "hnsw"
    except ImportError:
        _cache["vec_mode"] = "numpy"     # 退路：内存暴力
    try:
        from fastembed import TextEmbedding
        _cache["model"] = TextEmbedding(model_name=EMBED_MODEL,
                                        cache_dir=str(Path(__file__).parent / "models"))
    except ImportError as e:
        raise SystemExit(
            f"缺少嵌入依赖（{e}）。安装：\n"
            "  pip install -i https://mirrors.aliyun.com/pypi/simple/ "
            "--trusted-host mirrors.aliyun.com fastembed usearch"
        )
    _cache["ready"] = True
    return _cache


# ─────────────────────── 向量索引（usearch，独立文件）───────────────────────
class VectorIndex:
    """usearch HNSW 索引

    与 SQLite 的分工：
      SQLite   存内容与元数据，content_block.id 是权威主键
      usearch  只存向量，key 直接用 content_block.id
    两者靠 id 对齐，避免双写不一致。
    """

    def __init__(self, path: str | Path, dim: int = EMBED_DIM,
                 dtype: str = "f32", rebuild: bool = False):
        d = deps()
        self.np = d["np"]
        self.dim = dim
        self.path = Path(path)
        self.mode = d["vec_mode"]
        self.dtype_name = dtype
        self._fallback_vecs = None      # numpy 退路用

        if self.mode == "hnsw":
            Index, MetricKind, ScalarKind = d["usearch"]
            self.sk = {"f32": ScalarKind.F32, "f16": ScalarKind.F16,
                       "i8": ScalarKind.I8}.get(dtype, ScalarKind.F32)
            if rebuild and self.path.exists():
                self.path.unlink()
            self.idx = Index(ndim=dim, metric=MetricKind.Cos, dtype=self.sk)
            if self.path.exists():
                self.idx.load(str(self.path))
            # 搜索时的候选队列 —— 不设的话 usearch 的默认会让召回明显偏低。
            #
            # 实测（6 万条真实向量，40 个查询，与精确暴力搜索对照）：
            #     expansion_search    Recall@1  Recall@10  Recall@50   耗时
            #     0（默认）            57.5%     82.2%      88.0%      0.23ms
            #     64                   92.5%     86.7%      89.0%      0.61ms
            #     256                  92.5%     88.2%      91.5%      2.11ms
            #     512                  92.5%     88.7%      92.0%      3.82ms
            #
            # 默认值的 Recall@1 只有 57.5% —— 意思是「最相近的那条」有 42% 的概率
            # 根本没进候选池。而候选池是【检索质量的上限】：
            # 漏进来的东西，后面的 RRF 融合与 LITERAL_BOOST 再精细也补不回来。
            #
            # 取 256：召回已接近 plateau（256→512 只多 0.5pt 却多花 1.7ms），
            # 而 2.11ms 相对检索整体（约 343ms，瓶颈在模型加载）完全可忽略。
            # 这是纯查询时的参数，不需要重建索引。
            try:
                self.idx.expansion_search = 256
            except Exception:
                pass

    @property
    def size(self) -> int:
        if self.mode == "hnsw":
            return len(self.idx)
        return 0 if self._fallback_vecs is None else len(self._fallback_vecs[0])

    def add(self, keys, vecs) -> None:
        np = self.np
        arr = np.asarray(vecs, dtype=np.float32)
        if self.mode == "hnsw":
            self.idx.add(np.asarray(keys, dtype=np.uint64), arr)
        else:
            if self._fallback_vecs is None:
                self._fallback_vecs = (np.asarray(keys, dtype=np.uint64), arr)
            else:
                self._fallback_vecs = (
                    np.concatenate([self._fallback_vecs[0], np.asarray(keys, dtype=np.uint64)]),
                    np.concatenate([self._fallback_vecs[1], arr]))

    def add_many(self, keys, vecs, batch: int = 2000) -> int:
        """分批加入（大批量时控制内存峰值）"""
        keys, vecs = list(keys), list(vecs)
        n = 0
        for i in range(0, len(keys), batch):
            self.add(keys[i:i + batch], vecs[i:i + batch])
            n += len(keys[i:i + batch])
        return n

    def search(self, query_vec, k: int = 10, with_dist: bool = False):
        """返回命中的 block_id；with_dist=True 时返回 [(id, 距离), ...]

        距离供调用方判断「绝对相关度」用 —— RRF 只排相对次序，
        无法回答「库里到底有没有相关内容」。partitioned_search 的
        min_sim 门控靠的就是这个量。
        """
        np = self.np
        q = np.asarray(query_vec, dtype=np.float32).ravel()
        if self.mode == "hnsw":
            r = self.idx.search(q, k)
            if with_dist:
                return list(zip(r.keys.tolist(), r.distances.tolist()))
            return r.keys.tolist()
        if self._fallback_vecs is None:
            return []
        keys, m = self._fallback_vecs
        # 退路：cosine 暴力（小规模可用，规模大时必须装 usearch）
        sims = (m @ q) / (np.linalg.norm(m, axis=1) * (np.linalg.norm(q) + 1e-9) + 1e-9)
        order = np.argsort(-sims)[:k]
        if with_dist:
            return [(int(keys[i]), float(1.0 - sims[i])) for i in order]
        return [int(keys[i]) for i in order]

    def remove(self, keys) -> None:
        """删除条目（屏蔽或重新采集时用）

        usearch 的 remove 是标记删除，不会立即回收空间；
        大量删除后建议重建索引（compact）。
        """
        if self.mode != "hnsw":
            return
        np = self.np
        try:
            self.idx.remove(np.asarray(keys, dtype=np.uint64))
        except Exception:
            pass

    def save(self) -> None:
        if self.mode == "hnsw":
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.idx.save(str(self.path))

    def compact(self) -> None:
        """整理索引：回收删除留下的空位，减小体积"""
        if self.mode == "hnsw":
            try:
                self.idx.compact()
            except Exception:
                pass

    def memory_mb(self) -> float:
        if self.mode == "hnsw":
            return self.idx.memory_usage / 1024 / 1024
        if self._fallback_vecs is None:
            return 0.0
        return self._fallback_vecs[1].nbytes / 1024 / 1024


# ─────────────────────── 索引建立 ───────────────────────
def _keys_path(vindex_path) -> "Path":
    """key 镜像的路径：与索引同目录同名，后缀换成 .keys.json"""
    from pathlib import Path as _P
    return _P(vindex_path).with_suffix(".keys.json")


def load_index_keys(vindex_path) -> "set | None":
    """读 key 镜像（已进索引的 block id 集合）

    为什么需要 key 镜像，而不是直接问索引：
      实测本版本 usearch 对已 load 的索引，idx.keys 返回「长度正确但内容
      全是同一个值」的数组（13749 条读出 13749 个 8097）。用它做增量判定
      必然出错（要么 Duplicate keys，要么索引留洞）。
      而 vec_state 表只是本地记录，与索引实际内容可能漂移
      （手工删块后它不会知道）—— 所以它也不能作为判定依据。

      镜像由写入方独占维护，是唯一可信来源。

    返回 None 表示镜像不存在或损坏 —— 调用方应全量重建。
    """
    import json
    p = _keys_path(vindex_path)
    if not p.exists():
        return None
    try:
        return {int(x) for x in json.loads(p.read_text(encoding="utf-8"))}
    except (ValueError, TypeError, OSError):
        return None


def save_index_keys(vindex_path, keys) -> None:
    """写 key 镜像（应在 idx.save() 之后调用）"""
    import json
    p = _keys_path(vindex_path)
    try:
        p.write_text(json.dumps(sorted(int(x) for x in keys)),
                     encoding="utf-8")
    except OSError:
        pass


def short_weight(text: str) -> float:
    """短块降权系数 —— 抽成函数是为了能被单独测到

    变异测试发现：把 SHORT_CHARS 从 12 改成 500（几乎所有块都算「短」），
    5/5 条查询的 top-5 全变，而测试毫无反应 —— 说明这条逻辑从没被验证过。
    内联在 hybrid 里时它只能靠端到端检索来间接体现，抽出来就能直接断言。
    """
    return SHORT_PENALTY if len((text or "").strip()) < SHORT_CHARS else 1.0


def indexable_count(con: sqlite3.Connection) -> int:
    """可索引的块数 —— 索引与「是否索引完」的判定都用这个口径

    库里的块数与索引条数【不相等】：无信息块（info_len < MIN_INFO_CHARS）
    不进索引。判「索引是否完整」必须用可索引块数，否则会永远认为没索引完。
    """
    rows = con.execute("SELECT text FROM content_block").fetchall()
    return sum(1 for r in rows if info_len(r[0]) >= MIN_INFO_CHARS)


def index_chunks(con: sqlite3.Connection, vindex: VectorIndex,
                 only_item: str | None = None, batch: int = 64,
                 verbose: bool = True, rebuild: bool = False) -> dict:
    """把 content_block 编码进向量索引 —— **全项目唯一实现**

    已索引判定用 key 镜像（见 load_index_keys 的说明），不用 vec_state 表。
    此前有两套实现并存且判定来源不同：
        build_kb_index.build_vec   用 key 镜像
        rag_core.index_chunks      用 vec_state
    两条调用路径（refine.step_index 走前者、kb.py index 走后者）混跑时，
    会出现重复编码（浪费）或漏编码（检索不到新内容）。
    现已统一到本函数，build_kb_index.build_vec 是它的薄封装。

    rebuild=True 时清空重建（用于索引损坏 / 维度变更 / 回收孤儿向量）。
    """
    d = deps()
    np, model = d["np"], d["model"]

    con.executescript("""
        CREATE TABLE IF NOT EXISTS vec_state (
            block_id INTEGER PRIMARY KEY,
            hash     TEXT,
            indexed_at INTEGER
        );
    """)

    sql = "SELECT id,text,hash FROM content_block WHERE 1=1"
    args = []
    if only_item:
        sql += " AND item_uid=?"
        args.append(only_item)
    rows = con.execute(sql, args).fetchall()
    # 无信息块不进索引：短文本（emoji / 单字 / 纯标点）的向量落在空间中心附近，
    # 与任何查询都「相近」，会在候选池里挤掉真正相关的内容。
    # 判据见 info_len —— 去掉空白与符号后剩下的实义字符数 < MIN_INFO_CHARS。
    rows = [r for r in rows if info_len(r["text"]) >= MIN_INFO_CHARS]

    have = load_index_keys(vindex.path)
    if rebuild or have is None:
        # 镜像不可用（首次 / 损坏）或显式全量：重建索引文件
        if rebuild or have is None:
            reason = "显式指定 --rebuild" if rebuild else "无 key 镜像"
            if verbose:
                print(f"  [!] {reason}，全量重建")
            try:
                from pathlib import Path as _P
                _P(vindex.path).unlink()
            except OSError:
                pass
            vindex.clear() if hasattr(vindex, "clear") else None
            have = set()
            todo = list(rows)
        else:
            todo = list(rows)
    else:
        todo = [r for r in rows if r["id"] not in have]

    # vec_state 只作为「辅助记录」，不参与判定 —— 与镜像对齐（删掉多余项）。
    # rebuild 时要先清空：否则它会留着上一轮的记录（实测重建后 vec_state
    # 仍是 60289 而实际索引 57752，因为无信息块这次没进索引）。
    if rebuild:
        con.execute("DELETE FROM vec_state")
        con.commit()
    done_ids = {r[0] for r in con.execute("SELECT block_id FROM vec_state")}
    miss = done_ids - have
    if miss:
        con.executemany("DELETE FROM vec_state WHERE block_id=?",
                        [(i,) for i in miss])
        con.commit()

    dropped = 0
    # 回收孤立向量：镜像里有、而库里已删（或已变成无信息块）的 id。
    # 不回收的话它们会永久累积 —— 增量模式只加不减（todo 只挑镜像里没有的），
    # 于是 sync_derived 换掉旧块时留下的旧向量会一直占着索引。
    if not rebuild and have:
        indexable_ids = {r["id"] for r in rows}
        stale = have - indexable_ids
        if stale:
            try:
                vindex.remove(sorted(stale))
                have -= stale
                dropped = len(stale)
            except Exception:
                dropped = 0
            if dropped and verbose:
                print(f"    回收孤立向量 {dropped} 条")

    if not todo:
        # 即使没有新块，也可能刚回收过孤立向量 —— 那也要落盘镜像
        if dropped:
            vindex.save()
            save_index_keys(vindex.path, have)
        return {"new": 0, "skipped": len(rows),
                "total": len(have), "seconds": 0.0, "reclaimed": dropped}

    n = 0
    t0 = time.time()
    for i in range(0, len(todo), batch):
        part = todo[i:i + batch]
        vecs = np.array(list(model.embed([r["text"] for r in part])),
                        dtype=np.float32)
        ids = [r["id"] for r in part]
        vindex.add_many(ids, vecs, batch=len(ids))
        for r in part:
            con.execute("INSERT OR REPLACE INTO vec_state(block_id,hash,indexed_at) "
                        "VALUES(?,?,?)", (r["id"], r["hash"], now_sec()))
        con.commit()
        n += len(part)
        have.update(ids)
        if verbose:
            print(f"    已索引 {n}/{len(todo)}  ({time.time()-t0:.1f}s)")
    vindex.save()
    # 镜像与索引同写 —— 它是唯一可信的增量判定来源
    save_index_keys(vindex.path, have)
    return {"new": n, "skipped": len(rows) - n, "total": len(have),
            "seconds": round(time.time() - t0, 1)}


# ─────────────────────── 全文检索 ───────────────────────
def fts_tokens(query: str) -> list[str]:
    """切查询词：jieba 分词 + 去虚词"""
    from core_schema import has_jieba
    if has_jieba():
        import jieba
        toks = [t.strip() for t in jieba.lcut(query)]
    else:
        import re
        toks = re.findall(r"[A-Za-z0-9_\u4e00-\u9fa5]+", query)
    return [t for t in toks
            if t and t not in STOPWORDS and (len(t) > 1 or t.isdigit())]


def fts_search(con: sqlite3.Connection, query: str, k: int,
               item_filter: str | None = None) -> list[tuple[int, float]]:
    """全文检索，返回 [(block_id, bm25)]

    AND 连接（精确优先）；若命中共现字段则用列权重提升。
    """
    toks = fts_tokens(query)
    if not toks:
        return []
    mode = con.execute("SELECT v FROM meta_kv WHERE k='fts_mode'").fetchone()
    mode = mode["v"] if mode else "jieba"
    # 每个 token 用双引号包成「字符串字面量」再进 MATCH。
    #
    # ★ 不包会被 fts5 当语法：token 里的 `-` `*` `^` `:` 都是【操作符】，
    #   于是「Frida -hook」这类查询直接报 `fts5: syntax error near "-"`。
    #   而那个错误原先是和「no such column」一起被 except 吞掉、返回空列表的
    #   —— 也就是说：一部分查询会静默失去关键词那一路，且不容易发现
    #   （实测：把 except 收窄之后，评估跑到第 11 条查询就崩了）。
    #   引号里再转义双引号本身（fts5 的字符串字面量用 "" 表示一个 "）。
    def _q(t: str) -> str:
        return '"' + t.replace('"', '""') + '"'

    expr = " AND ".join(_q(t) for t in toks)
    # 排除无信息块：FTS 走 SQLite，不会自动应用索引侧的长度过滤，
    # 所以这里要先粗筛（LENGTH，走 SQL）再精筛（info_len，走 Python）。
    #
    # ★ LENGTH 必须作用于【原文】，即 JOIN content_block —— block_fts 是 fts5
    #   虚表，列只有 tok/item_uid/kind，没有 text。此前写成 LENGTH(text)，
    #   SQL 直接报「no such column: text」，而下方的 except 把它吞成 return []：
    #   于是从引入那次（c02071a）起，fts_search 恒返回空，hybrid 静默退化为
    #   纯向量检索 —— 而 check_index 只比对 FTS 的【行数】，发现不了这件事。
    #   实测：直接 MATCH 命中 192 条的查询，走这个函数得到 0 条。
    try:
        if item_filter:
            rows = con.execute(
                f"SELECT f.rowid, bm25(block_fts), LENGTH(cb.text) "
                f"FROM block_fts f JOIN content_block cb ON cb.id = f.rowid "
                f"WHERE block_fts MATCH ? AND f.item_uid=? "
                f"ORDER BY bm25(block_fts) LIMIT ?",
                (expr, item_filter, k)).fetchall()
        else:
            rows = con.execute(
                f"SELECT f.rowid, bm25(block_fts), LENGTH(cb.text) "
                f"FROM block_fts f JOIN content_block cb ON cb.id = f.rowid "
                f"WHERE block_fts MATCH ? ORDER BY bm25(block_fts) LIMIT ?",
                (expr, k)).fetchall()
        return [(r[0], r[1]) for r in rows if (r[2] or 0) >= MIN_INFO_CHARS]
    except sqlite3.OperationalError as e:
        # 不能再静默 return [] —— 那会让 FTS 整条路消失而无人察觉。
        # 只在「表还没建」这种可预期的情形下安静退出。
        if "no such table" in str(e):
            return []
        raise


# ─────────────────────── 混合检索 ───────────────────────
def hybrid(con: sqlite3.Connection, vindex: VectorIndex, question: str,
           top_k: int = DEFAULT_TOP_K, candidate_k: int = CANDIDATE_K,
           item_filter: str | None = None,
           kinds: list[str] | None = None,
           since=None, until=None, time_field: str = "saved_at",
           recency: float = 0.0, kw_weight: float = 0.0,
           min_duration: int | None = None, max_duration: int | None = None,
           min_blocks: int | None = None, max_blocks: int | None = None,
           ) -> list[dict]:
    """向量 + 全文，RRF 融合

    kw_weight  关键词二部图（keywords.py）的融合权重，0 = 不启用。
               依据 KET-RAG (KDD 2025)：完整三元组图成本过高，而
               text-keyword 二部图作为轻量替代能拿到大部分收益，
               检索时用 θ 平衡「实体路」与「关键词路」。
               这里用「是否纳入 RRF 融合」+ 权重来近似 θ。
               默认 0 是因为它改变检索结果，该先对照评测再决定是否默认开。

    RRF score = Σ 1/(RRF_K + rank)；两路分数量纲不同，只融合排名。

    since/until  时间范围（"30d" / "2026-01-01" / "last_week"），按 time_field 过滤
    recency      0~1，按半衰期给近期内容加权（0 = 不启用）
                 注意这是 RRF 之后的后置加权，会打破 RRF 的尺度不变性；
                 但实测 LITERAL_BOOST 同类做法收益明显，故保留并显式暴露成参数。
    """
    import temporal as _tp
    d = deps()
    np, model = d["np"], d["model"]

    # 向量路
    # 向量路用【净化后的查询】，FTS 路用【原查询】—— 两路的性质不同：
    #   向量路：按语义相似召回，意图性通用词（收藏/视频/观众/哪些）会稀释语义，
    #           实测「我收藏里关于 RAG 都讲了什么」不去噪时结果全在讲「收藏」。
    #   FTS 路：按字面匹配，通用词也是字面线索，去掉反而减少命中。
    # 这个修复原本只在 aggregate.py 里做（聚合场景），但实测 block/item 粒度的
    # 「覆盖式查询」同样被噪声主导（top1 是「还真是好传统」这种），
    # 所以下沉到这里 —— 一致性该建立在共用实现上，不是各模块各自复制。
    q_vec = question
    try:
        # 用 query_terms（基础层）而不是 aggregate（加工层）——
        # 这里原本 `import aggregate`，造成「基础层 import 加工层」的层次倒置：
        # rag_core 被 10 个模块依赖，改 aggregate 可能波及整片地基。
        # 去噪逻辑本身已抽到 query_terms，这里只是换个 import 来源。
        from query_terms import strip_generic as _sg
        _q2 = _sg(con, question)
        if _q2 and _q2 != question:
            q_vec = _q2
    except Exception:
        pass          # 词表未建时保持原查询（不影响功能）

    qv = np.array(list(model.query_embed([q_vec]))[0], dtype=np.float32)
    # 取向量距离（不只是 id）：融合分只有相对次序，无法回答
    # 「库里到底有没有相关内容」；而绝对相似度可以给个参考
    # （实测中位数：有内容 0.82 / 无内容 0.55，虽有重叠但有区分力）。
    _vec_pairs = vindex.search(qv, candidate_k, with_dist=True)
    vec_ids = [b for b, _d in _vec_pairs]
    top_vec_sim = (1.0 - float(_vec_pairs[0][1])) if _vec_pairs else 0.0

    # 全文路
    fts_hits = fts_search(con, question, candidate_k, item_filter)
    fts_ids = [b for b, _ in fts_hits]

    scores: dict[int, float] = {}
    for rank, bid in enumerate(vec_ids):
        scores[bid] = scores.get(bid, 0.0) + 1.0 / (RRF_K + rank + 1)
    for rank, bid in enumerate(fts_ids):
        scores[bid] = scores.get(bid, 0.0) + 1.0 / (RRF_K + rank + 1)

    # 关键词二部图路（可选）—— KET-RAG 的 Keyword-RAG
    # 与 FTS 的区别：FTS 返回「包含查询词的块」，二部图还能顺着
    # 共现关系找到「与该词共同出现的其他词所关联的块」。
    # 所以它补的是 FTS 拿不到的召回，而不是重复 FTS 的工作。
    if kw_weight > 0:
        try:
            import keywords as _kw
            kw_hits = _kw.search(con, question, k=candidate_k)
            for rank, (bid, _s) in enumerate(kw_hits):
                scores[bid] = scores.get(bid, 0.0) + kw_weight / (RRF_K + rank + 1)
        except Exception:
            pass          # 词表未建或出错时静默跳过，不影响主链路

    if not scores:
        return []

    toks = fts_tokens(question)
    ranked = sorted(scores.items(), key=lambda x: -x[1])[:candidate_k * 2]
    has_time_filter = bool(_tp.time_range(since, until)[0] or _tp.time_range(since, until)[1])

    # TAOCP 视角：原实现是「循环内单条 SQL」——
    #   每个候选一次 SELECT（最多 256 次）
    #   有时间过滤时更差：每个候选再查一次 filter_items（又 256 次）
    # 实测这构成编排开销的 3.39ms 中的大部分。改成一次 IN 批量取回 +
    # 一次批量时间判定，复杂度从 O(k) 次往返降为 O(1) 次。
    ranked_ids = [bid for bid, _ in ranked]
    if not ranked_ids:
        return []
    ph = ",".join("?" * len(ranked_ids))
    rows_map = {}
    for r in con.execute(
            f"SELECT cb.id,cb.item_uid,cb.kind,cb.offset_sec,cb.text,cb.author,"
            f"cb.weight,i.title,i.url,i.item_id,i.platform,i.author_name,"
            f"i.saved_at,i.published_at "
            f"FROM content_block cb JOIN item i ON i.uid=cb.item_uid "
            f"WHERE cb.id IN ({ph})", ranked_ids):
        rows_map[r["id"]] = r

    # 时间过滤：对涉及的条目一次性判定（原实现逐条查库）
    keep_uids = None
    if has_time_filter:
        uids = list({rows_map[b]["item_uid"] for b in rows_map})
        keep_uids = set(_tp.filter_items(con, uids, since, until, time_field))

    # 形式过滤（时长 / 块数）：与时间过滤同构 —— 一次判定，主循环里筛。
    # 补这个是因为「形式」是用户会用的线索（「那个很长的教程」
    # 「那个弹幕特别多的视频」），而数据一直在 item.duration_sec 里、
    # 只是没有查询入口。块数则用子查询一次算完（不逐条查库）。
    if any(v is not None for v in (min_duration, max_duration,
                                   min_blocks, max_blocks)):
        import form_filter as _ff
        uids = list({rows_map[b]["item_uid"] for b in rows_map})
        form_keep = _ff.form_filter(con, uids, min_duration, max_duration,
                                    min_blocks, max_blocks)
        keep_uids = form_keep if keep_uids is None else (keep_uids & form_keep)

    out, seen = [], set()
    for bid, sc in ranked:
        row = rows_map.get(bid)
        if row is None:
            continue
        if kinds and row["kind"] not in kinds:
            continue
        if item_filter and row["item_uid"] != item_filter:
            continue

        # 时间过滤：按指定字段，缺值视为不命中（不能用 COALESCE(0) 否则旧内容会漏）
        if keep_uids is not None and row["item_uid"] not in keep_uids:
            continue
        # 去重：同文本只留最高分（弹幕刷屏与重复评论极常见）
        key = row["text"][:40]
        if key in seen:
            continue
        seen.add(key)

        boost = LITERAL_BOOST if (toks and any(t in row["text"] for t in toks)) else 1.0

        # 短块降权（不是删除）—— 实测弹幕里大量「666」「Too」「Yukikaze」这类
        # 无信息量的短块，因为 LITERAL_BOOST 的支配效果容易冒到前排；
        # 但又不能按长度删：像「Frida」「RPC」这类专有名词本身就很短，
        # 它们是有效命中。所以只能降权 —— 有长块可选时短块排后面，
        # 没有长块时它仍能被看到。
        sw = short_weight(row["text"])

        # 来源分层权重（弹幕 < 评论 < 内容）—— 见 KIND_WEIGHT 的说明
        kw = KIND_WEIGHT.get(row["kind"], 1.0)

        # 近期加权：recency=0 时完全不启用（保持 RRF 原始行为）
        # recency>0 时按半衰期插值，0.5 表示新旧各占一半权重
        #
        # ★ 这里原本写的是 `_tp.recency_weight(ts)`，而 ts 【从未定义】——
        #   也就是说 recency 这条路一走就 NameError。它此前没被触发过，
        #   因为默认 recency=0.0（短路掉了），而没人试过传正值。
        #   我是在写评估工具、想用 recency 扰动做「多路入池」时才撞上的。
        #   修：从行里取时间戳，按 time_field 选字段（与 since/until 的
        #   过滤字段保持一致，否则「按发布时间过滤、按收藏时间加权」会自相矛盾）。
        rw = 1.0
        if recency > 0:
            ts = (row["saved_at"] if time_field == "saved_at"
                  else row["published_at"])
            rw = (1.0 - recency) + recency * _tp.recency_weight(ts)

        out.append({
            "block_id": row["id"], "item_uid": row["item_uid"],
            "kind": row["kind"], "offset_sec": row["offset_sec"],
            "text": row["text"], "author": row["author"], "weight": row["weight"],
            "title": row["title"], "url": row["url"], "item_id": row["item_id"],
            "platform": row["platform"], "uploader": row["author_name"],
            "saved_at": row["saved_at"], "published_at": row["published_at"],
            "score": sc * boost * rw * sw * kw,
        })
    out.sort(key=lambda x: -x["score"])
    res = out[:top_k]
    # 查询级的向量相似度：融合分只有相对次序（实测有/无内容的融合分
    # 完全重叠），而这个量能大致区分（中位数 0.82 vs 0.55）。
    # 放在首条上（它描述的是整个查询，不是某一条）。
    if res:
        res[0] = dict(res[0], query_vec_sim=round(top_vec_sim, 4))
    return res


def auto_top_k(question: str, base: int = DEFAULT_TOP_K) -> int:
    """按问题复杂度动态定 top-k

    固定值会漏掉关键长评（实测：一条讲透路线的长评曾因固定 top-8 被挤掉）。

    ★ 2026-10 复核「加大 k 会不会只是灌噪声」：
        8 条查询，比较前 8 条与第 9~24 条的语义相似度（对查询本身）。
        落差平均 +0.057（逐条 0.018~0.111），而判据线是 0.15 ——
        也就是说后段【语义上仍贴近】，不是噪声。
        对照 Know Before You Fetch（arXiv 2606.29959）里「k=10 比 k=5 更差」：
        那是把 k 个 passage 塞进 prompt 的场景，干扰会直接伤害生成；
        本项目是把结果列给用户看，多出来的只是列表更长。两者不可照搬。
        同条目占比也会随 k 下降（k=8 时 53.1% → k=24 时 34.9%），
        说明加大 k 确实在引入别的条目，而不是堆同一视频的相邻段。
    """
    import re
    k = base
    marks = len(re.findall(r"[、和及与]|还是|或者", question))
    k += min(marks, 3) * 3
    if re.search(r"为什么|原因|关系|区别|对比|分别|各自", question):
        k += 4
    if len(question) > 24:
        k += 3
    if len(question) > 40:
        k += 3
    return max(base, min(k, base * 3, 24))


def heuristic_rerank(hits: list[dict], question: str) -> list[dict]:
    """启发式重排（无 LLM 时用）

    维度：字面重合 / 长度归一 / 赞数对数压缩 / 来源权重。
    字幕与长评的内容密度高于短弹幕，给轻微加成。
    """
    toks = fts_tokens(question)
    for h in hits:
        t = h["text"]
        lit = sum(1 for x in toks if x in t) / max(len(toks), 1)
        n = len(t)
        if n < 10:
            ls = n / 10 * 0.5
        elif n <= 200:
            ls = 1.0
        else:
            ls = max(0.6, 1.0 - (n - 200) / 800)
        likes = h["weight"] if h["kind"] == KIND_COMMENT else 0
        social = min(math.log10(max(likes, 1) + 1) / 2.0, 1.0)
        src = {KIND_SUBTITLE: 1.15, KIND_COMMENT: 1.05,
               KIND_META: 1.10, KIND_DANMAKU: 1.0}.get(h["kind"], 1.0)
        h["rerank"] = (lit * 1.0 + ls * 0.35 + social * 0.25 + 0.10) * src
    hits.sort(key=lambda x: -x["rerank"])
    return hits


def fmt_hit(h: dict) -> str:
    """格式化为带定位的一行"""
    if h["kind"] in (KIND_SUBTITLE, KIND_DANMAKU) and h["offset_sec"] is not None:
        m, s = divmod(int(h["offset_sec"]), 60)
        tag = "字幕" if h["kind"] == KIND_SUBTITLE else "弹幕"
        return f"[{tag} {m:02d}:{s:02d}] {h['text']}"
    if h["kind"] == KIND_COMMENT:
        return f"[评论 👍{int(h['weight'] or 0)} {h['author'] or '匿名'}] {h['text']}"
    return f"[{h['kind']}] {h['text']}"


def rebuild_all(con: sqlite3.Connection, vindex_path: str | Path,
                dtype: str = "f32", verbose: bool = True) -> dict:
    """全量重建：FTS + 向量索引

    用于分词方案变更或索引损坏后的恢复。
    """
    from core_schema import ensure_fts, index_block
    mode = ensure_fts(con, force=True)
    if verbose:
        print(f"  FTS 重建，方案 {mode}")

    n = 0
    for r in con.execute("SELECT id,text,item_uid,kind FROM content_block"):
        index_block(con, r["id"], r["text"], r["item_uid"], r["kind"])
        n += 1
    con.commit()
    if verbose:
        print(f"  已重建全文索引 {n} 条")

    vi = VectorIndex(vindex_path, dtype=dtype, rebuild=True)
    st = index_chunks(con, vi, verbose=verbose)
    return {"fts_mode": mode, "fts_blocks": n, **st}


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="检索核心工具")
    ap.add_argument("db", nargs="?", default="knowledge.db")
    ap.add_argument("--index", metavar="VEC_PATH", help="建/更新向量索引")
    ap.add_argument("--rebuild", metavar="VEC_PATH", help="全量重建 FTS + 向量")
    ap.add_argument("--dtype", default="f32", choices=["f32", "f16", "i8"])
    ap.add_argument("--search", metavar="QUERY", help="试检索")
    ap.add_argument("--top-k", type=int, default=DEFAULT_TOP_K)
    a = ap.parse_args()

    c = connect(a.db)
    if a.rebuild:
        r = rebuild_all(c, a.rebuild, dtype=a.dtype)
        print(f"  完成 {r}")
    elif a.index:
        vi = VectorIndex(a.index, dtype=a.dtype)
        print(f"  向量索引后端 {vi.mode}，当前 {vi.size} 条")
        r = index_chunks(c, vi)
        print(f"  完成 {r}  内存 {vi.memory_mb():.1f}MB")
    elif a.search:
        vi = VectorIndex("vectors.usearch")
        if not vi.size:
            raise SystemExit("向量索引为空，先跑 --index")
        hits = hybrid(c, vi, a.search, top_k=a.top_k)
        for i, h in enumerate(hits, 1):
            print(f"  [{i}] {fmt_hit(h)}")
    else:
        print(__doc__)
    c.close()
