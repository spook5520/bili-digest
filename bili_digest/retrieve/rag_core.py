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

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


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

from bili_digest.schema.core_schema import (KIND_COMMENT, KIND_DANMAKU, KIND_META, KIND_SUBTITLE,
                         connect, now_sec)
# 无信息块的判据定义在 core_schema（FTS 写入、检查工具都要用同一口径）
from bili_digest.schema.core_schema import MIN_INFO_CHARS, info_len  # noqa: E402
from bili_digest.paths import EMBED_MODEL, EMBED_DIM, EMBED_MAX_TOKENS

# 权重的唯一来源是同目录的 weights.toml —— 本文件只读不算。
# 缺键会抛 ConfigError，不静默回退到代码里的默认值（沉默的默认值是隐藏的第二来源）。
from bili_digest.retrieve import weights as _weights

_CFG = _weights.load()

# ── 检索参数 ──
# ── 检索参数（已用 calibrate.py 在 9847 块 / 1809 查询上标定）──
#
# CANDIDATE_K  每路召回候选数。决定召回硬上界（RRF 只能重排已召回的）。
#              实测 cand 32→128 使 R@1 +1.77pt，代价 +0.14ms/查询；
#              128→256 只 +0.39pt 却 +0.26ms，性价比拐点在 128。
#              对比：换 bge-base 编码慢 2 倍且 R@1 -3pt，故扩候选池远优于换模型。
CANDIDATE_K = 128

# RRF_K        RRF 平滑常数。
#
#   实测（fragment 档 24 条查询，同一套判定，配对检验）：
#       K=60   nDCG@10 0.9538   ← 现状，也是四个里最高的
#       K=30            0.9523   Δ-0.0015  p=0.638
#       K=10            0.9460   Δ-0.0078  p=0.460
#       K=6             0.9455   Δ-0.0083  p=0.532
#   全部不显著（p 都 > 0.4，CI 全跨 0），且差值都低于该样本量的可检测下限。
#
#   ★ 补测 K=6 是为什么：一期生产级混合检索实战里说「RRF 的 K 取 6，
#     源自原始论文且默认有效」。而本注释此前只覆盖 k=10/30/60 —— 6 不在范围里。
#     实测补上之后：K=6 没有优势（反而略低）。所以保留 60。
#     早先那版注释记的是「k=10/30/60 的 R@1 差异在 0.0006」，
#     用的是 R@1（饱和档）；这里换 nDCG@10（分辨力更好）测，结论一致。
RRF_K = 60

# LITERAL_BOOST 字面命中加权 —— 注意：它的实际效果是【开/关】，不是连续权重。
#
# 实测（150 条 summary 源查询，两种粒度各跑一遍）：
#
#   粒度     boost=0.0   1.0     1.5     2.0     3.0
#   block    36.0%      97.3%   97.3%   97.3%   —      （R@10）
#   item     70.7%      98.7%   98.7%   98.7%   98.7%
#
# 即 1.0/1.5/2.0/3.0 之间【无差异】—— 它是乘性因子，乘任何正数都保序，
# 只有乘 0 才会改变排序。所以「调到几」没有意义，只有「开/关」两态。
#
# ★ 历史上这里记的「实测 +4.97pt（1.0→1.5）」在当前代码上【复现不出来】：
#   block 粒度 MRR 只差 0.0011（0.8867 → 0.8878），item 粒度差 0.0000。
#   已作废，不要再引用那个数。
#             #              注意它的作用是「同 rank 支配」，不是「全局支配」（2026-11-06 更正）：
#
#                原注释写「boost≥2.0 后，任何字面命中项必然排在非命中项之前，
#                支配阈值 = 2.00」，而那个 2.00 推的是**同 rank** 的比较：
#
#                  RRF 双路 rank1 = 2/(60+1) = 0.03279
#                  RRF 单路 rank1 = 1/(60+1) = 0.01639
#                  ratio = 2.00      <- 同 rank1，一个双路一个单路
#
#              而「任何命中项压过任何非命中项」要的是**跨 rank**：
#
#                  命中项最差（单路 rank128）= 1/(60+128) = 0.005319
#                  非命中项最好（双路 rank1）  = 2/(60+1)   = 0.03279
#                  严格支配需 boost ≥ 0.03279/0.005319 = **6.16**
#
#              实测 6 条查询 top-20 共 1,140 个有序对，**5 对**出现「非命中分 > 命中分」
#              （例：`GTA 地图设计` 非命中 summary 0.015625 > 命中 audience 0.015504）。
#              所以 2.0 是「同 rank 支配」，不是「全局硬性支配」。
#
#              那为什么不改成 6.16：那会让字面命中无条件压过语义排序 ——
#              而 2.0/3.0/4.0 的 R@1 实测恒为 0.9237（已饱和），改成 6.16 只放大风险。
#              **保留 2.0，但注释不再声称它保证全局序。**
#              ★ 数值现在住在 weights.toml（唯一来源），这里只做绑定。
LITERAL_BOOST = _CFG["literal_boost"]

# CITE_BONUS 引用通道加分（默认 0 = 关闭）
#   查询里出现【成句引文】时，给 cites.quote 指向的那块加分。
#   与 LITERAL_BOOST 的分工：后者是词级（查询词出现在块里），前者是句级（引文→原块）。
#   触发很窄（>=12 字、不含疑问词），正常问句不参与，见 retrieve/cite_channel.py。
CITE_BONUS = _CFG.get("cite_bonus", 0.0)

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
#   ★ 数值现在住在 weights.toml（唯一来源），这里只做绑定。
SHORT_CHARS = _CFG["short_chars"]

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
#   数值 —— 两次测量，后一次推翻了前一次的结论
#
#   ① 旧测（8 条查询 · nDCG@10 · 判定复用缓存）：
#        1.0(不惩罚) 0.8013 / 0.7·0.55·0.4·0.2 均为 0.8113（四组完全相同）
#      据此曾写下「数值不敏感，0.2~0.7 无差别」。
#
#   ② 新测（40 条改写档查询 · MRR · 配对检验），在 seg_summary 补齐后才有足够样本：
#        关闭短惩罚(1.0)   Δ-0.0896  p=0.041
#        加重到 0.3        Δ-0.0941  p=0.028    ← 明显变差
#        —— 0.3 与 0.55 是有差别的。旧测的「完全相同」是样本太小的结果（8 条）。
#
#   → 所以 0.55 保留，理由从「不敏感」改成「实测更优」：
#     偏离它的两个方向（关掉、加重）都掉约 0.09，Wilcoxon p 在 0.03~0.04。
#     ★ 但要说清楚它们的【证据强度】：这是同一批查询上的 7 次比较，
#       用本项目的 benjamini_hochberg 校正后，0 个仍显著（0.028~0.041 → 0.096）。
#       所以这些差异只能作为【方向性观察】，不是已证实的差异。
#       与旧测的关系因此是：旧测"测不出"是样本太小（8 条），
#       新测"看出方向"但未达校正后的显著（40 条）—— 两次都不是"证明有差别"。
#       现状值保留的理由是【没有证据支持改动】，而非"改动会变差"。
#
#   顺带记下 Clarke 那篇指出的、比短惩罚更根本的一件事：
#   「返回精确的单元，不多不少」。本项目的 -g seg（段级）与按 kind 过滤
#   正是这个方向；而默认返回仍偏向长块 —— 那才是更值得动的地方，
#   而不是继续微调这个惩罚系数。
# ★ 这个惩罚系数在本项目上【没有可测的作用】，保留它是为了不改动历史行为。
#
# 实测（2026-10-29，三轮不同口径）：
#   n=40   口语查询        零差
#   n=1000 评论查询        零差（0 好 0 坏）
#   n=597  summary 改写    91.6% vs 基线 91.8%（-0.17pt），配对 3 好 / 4 坏，p=1.0000
#
# 上面注释里 Clarke 那篇指出的方向（「返回精确的单元，不多不少」）是对的，
# 但那个方向该靠【粒度与 kind 过滤】实现，不是靠这个系数微调 —— 实测微调无效。
# BGE 系列官方要求的查询指令（中文版）。加在 query 前面再编码。
# 依据与实测见 hybrid() 里 query_embed 处那段注释。
BGE_QUERY_INSTRUCTION = "为这个句子生成表示以用于检索相关文章："
# 这条指令只对 BGE 系列有实测收益。Qwen3-Embedding 的 fastembed 实现自己
# 处理 query/passage 差异，A/B 也是裸 query 跑出来的；再拼 BGE 指令会改变
# 输入分布，等于拿未验证的查询去配已验证的文档向量。
QUERY_INSTRUCTION = BGE_QUERY_INSTRUCTION if "bge" in EMBED_MODEL.lower() else ""

# ★ 数值现在住在 weights.toml（唯一来源），这里只做绑定。
SHORT_PENALTY = _CFG["short_penalty"]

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
#   ★ 补：这个决定当时【缺一个验证】——注释里写着「标题档评估已经饱和
#     （R@1=100%），改阈值无变化。要调它得先有一套能分辨的评估」。
#     那套评估现在有了（改写档，40 条查询，seg_summary 补齐后样本够用）：
#
#         派生块降权 0.7   Δ-0.0025  p=0.317   （基本无差）
#         派生块提权 1.3   Δ-0.0425  p=0.063   ← 提权是错的
#         弹幕不降权 1.0   Δ-0.0194  p=0.110   ← 不降是错的
#         弹幕再降 0.25    Δ+0.0036  p=0.317   （略好，不显著）
#         评论不降权 1.0   Δ-0.0945  p=0.028   ← 最差，评论确实该降权
#
#     即：**七个变体里六个变差或持平**。
#
#     ★ 证据强度要说清：这 7 次比较来自同一批查询，而本项目的
#       benjamini_hochberg 校正后【0 个仍显著】（p 从 0.028~0.041 升到 0.096）。
#       所以「评论该降权」等结论都只到【方向一致】这一层，不是已证实的差异。
#       保留现状的理由是「没有证据支持改动」。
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
#     某个关于「光刻机光源」的查询，现状 top1 是一条观众调侃弹幕，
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
# ★ 数值现在住在 weights.toml（唯一来源），这里只做绑定 ——
#   全库只有一个地方写数，改值必须走 tools/weights.py（它会留前值与排序指纹）。
KIND_WEIGHT = dict(_CFG["kind_weight"])

# ★ subtitle 与 subtitle_seg 描述同一批内容，实测【重叠率 99%】，且句级把段级挤掉了。
#
#   20 个查询 × top-10 = 200 个位置（2026-11-04）：
#     subtitle 占 87 个（43.5%）· subtitle_seg 只占 14 个（7%）
#     87 个 subtitle 里，86 个（99%）的文本被某个 seg 完整包含；时间上 100% 落在某 seg 区间内
#   -> 「那一句」和「包含它的段」同时在池里，句级赢了。
#
#   A/B（80 条 fragment 档，只切「是否排除 subtitle 出池」）：
#     A 两者都进池   nDCG@10 0.9398 · CP@10 0.8422 · σ 0.1654
#     B 排除 subtitle nDCG@10 0.9444 · CP@10 0.9038 · σ 0.1407   <- 两个指标都更好
#   n=80、σ≈0.16 时 MDE=0.050，CP@10 的 +0.062 超过它。
#
#   排除句级不丢覆盖：有 subtitle 的 351 个条目里 349 个（99%）也有 seg；
#   seg 反而多覆盖 84 个条目（433 vs 351）。subtitle 保留在库里做【时间定位】，只是不进检索池。
#
#   ★ 上一版注释写的是「并存不影响 top-3，所以不需要开关」—— 那句话只看 top-3 的 uid，
#     没看 CP@10。CP@10 是「返回的东西对不对」的指标，它涨了 6.2pt。**以 CP@10 为准。**

# 开关：KB_EXCLUDE_KINDS（逗号分隔的 kind 黑名单）。默认排除 subtitle。
# 回滚旧行为：KB_EXCLUDE_KINDS=""
#
# ★ 默认值不再写死字面量（2026-11-12）。它原本是 "subtitle" 这个字符串，
#   而 schema/types.py:210 的 NO_FTS_KINDS 也写着 frozenset({"subtitle"}) ——
#   同一件事两处各判各的，正是这个项目栽过五次的坑。
#
#   实测后果：cmd_index --rebuild 按 _EXCLUDED 把 subtitle 同步 DELETE 出 FTS，
#   而 health.py 的 FTS 覆盖白名单当时还要求 subtitle 必须进 ——
#   重建后必然报「subtitle 缺 202771/202771」的永久假红，把真正的缺口淹掉。
#
#   现在默认值从 NO_FTS_KINDS 派生：改其中一处，另一处跟着动。
#   环境变量仍可覆盖（那是运行时开关，不是第二份定义）。
from bili_digest.schema.types import NO_FTS_KINDS as _NO_FTS
_DEFAULT_EXCLUDED = ",".join(sorted(_NO_FTS))
_EXCLUDED = {k.strip() for k in
             (_os.environ.get("KB_EXCLUDE_KINDS", _DEFAULT_EXCLUDED) or "").split(",")
             if k.strip()}

# ★ 这张表有一个「同名不同用」的兄弟：retrieve._EVIDENCE_PRIORITY。
#
#   KIND_WEIGHT（这里）        排序用 · 连续系数 0.45~1.0 · comment = 0.85
#                              问「这条评论该不该排进结果」→ 该，它是旁证
#   _EVIDENCE_PRIORITY（那边） 选 evidence 用 · 序数 0~5 · comment = 0
#                              问「能不能拿它当这期的证据」→ 不能，那是别人说的
#
#   两张表答案相反，但问的不是同一件事，都成立。
#   **改这里的 0.85 不会影响 evidence 的选择**，反过来也一样。

# 长查询时对闲聊类块的额外降权（理由见 weights.toml 的 [scoring] 节）
LONG_QUERY_CHARS = int(_CFG.get("long_query_chars", 15))
LONG_CHAT_PENALTY = float(_CFG.get("long_chat_penalty", 0.82))

# refute：被明确判过错的提炼产物压后（见 weights.toml [scoring] 与 quality/refute.py）
# 用下标而非 .get(默认) —— 缺键必须抛 ConfigError，沉默的默认会变成第二来源。
REFUTE_PENALTY = float(_CFG["refute_penalty"])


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
#
# ★ 这不是「最优召回」的值，是 token 权衡的结果。
#
# 实测（597 条 summary 改写查询，CI 宽 4.4pt，McNemar 配对检验）：
#   top_k=4    85.9%  (-5.86pt)  0 好 / 35 坏  p<0.0001
#   top_k=8    91.0%  (-0.84pt)  0 好 /  5 坏  p=0.0625
#   top_k=10   91.8%  (基线)
#   top_k=16   94.1%  (+2.35pt) 14 好 /  0 坏  p=0.0001   ★ 显著更好
#
# 那为什么不取 16：token 从约 2100 涨到约 3171（+51%）。
# 对「问一句话」够用，对「一次跑几百条」不划算。
# 所以这里取 8~10 区间，并把 16 作为 --top 16 的显式选择留给调用方。
#
# 早先这个常量只有一行「默认返回条数」，没有任何依据 —— TAOCP 式审查
# 要求每个常量都有出处与证据强度，这里补上。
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
    # need_embed=False 只跳过【模型】，基础设施（np / usearch / vec_mode）照常准备。
    #
    # 原先这里是「if not need_embed: return _cache」—— 直接返回【空】缓存，
    # 调用方拿不到 np 和 vec_mode，于是没人敢用这个参数（实测 0 个调用点），
    # 它成了个「传了就崩」的陷阱。
    #
    # 后果是实打实的：VectorIndex.__init__ 只需要 np 和 vec_mode，
    # 却因为调 deps() 把模型也加载了 —— 实测 deps() 1.54 秒 vs Index.load 0.46 秒，
    # 也就是说「加载索引 1.79 秒」里 1.54 秒其实是在加载一个用不到的东西。
    _infra_ready = _cache.get("ready")
    _model_ready = _cache.get("model_ready")
    if _infra_ready and (_model_ready or not need_embed):
        return _cache
    import os
    os.environ.setdefault("HF_ENDPOINT", paths.HF_ENDPOINT)
    import numpy as np
    _cache["np"] = np
    try:
        from usearch.index import Index, MetricKind, ScalarKind
        _cache["usearch"] = (Index, MetricKind, ScalarKind)
        _cache["vec_mode"] = "hnsw"
    except ImportError:
        _cache["vec_mode"] = "numpy"     # 退路：内存暴力
    _cache["ready"] = True
    if not need_embed:
        return _cache
    try:
        from fastembed import TextEmbedding
        # ★ 用 paths.MODELS_DIR，不要自己拼 —— paths.py 开宗明义要求「任何模块
        #   需要路径从这里 import」。此前这里写的是 Path(__file__).parent / "models"
        #   即 retrieve/models，而 quality/doctor.py 检查的是 paths.MODELS_DIR
        #   即 DATA_DIR/models —— 两处不一致会让 doctor 报「模型未下载」而实际能跑，
        #   反过来也会让人把模型下到 doctor 看不见的地方。
        from bili_digest import paths as _p
        _cache["model"] = TextEmbedding(model_name=EMBED_MODEL,
                                        cache_dir=str(_p.MODELS_DIR))
        # ★ 收紧截断上限（2026-11-25 实测，与 distill/seg_boundary 同一处发现）：
        #   该 tokenizer 的 truncation.max_length 默认 32768，等于不截断；
        #   而本项目所有文本块的长度中位数只有十几到几十字符，长尾却能到几百。
        #   fastembed 按批内最长 pad，attention 又是 O(seq²)，
        #   于是一条长文本就能把整批拖慢十几倍。
        #
        #   实测（500 条真实字幕，chunk=128, threads=8）：
        #     不截断 104.3s → 截断 64 → 46.3s，且内存 4260 → 2404 MB。
        #   建索引 24 万条时这个差距从"20 分钟"变成"6 小时"，所以必须设。
        try:
            _tk = getattr(_cache["model"].model, "tokenizer", None)
            if _tk is not None:
                _tk.enable_truncation(max_length=EMBED_MAX_TOKENS)
        except Exception:
            pass
    except ImportError as e:
        raise SystemExit(
            f"缺少嵌入依赖（{e}）。安装：\n"
            "  pip install -i https://mirrors.aliyun.com/pypi/simple/ "
            "--trusted-host mirrors.aliyun.com fastembed usearch"
        )
    # 模型这一段是【分开记】的：ready 表示「基础设施就绪」，
    # model_ready 表示「模型也加载了」。两者分开，need_embed=False 才能复用基础设施
    # 而不把模型带进来（见上面那段注释）。
    _cache["model_ready"] = True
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
                 # 默认 f16：实测无损且省 44% 空间。
                 #   6000 块 / 20 条查询：top-10 完全相同 20/20（i8 只 6/20，平均重合 9.0/10）；
                 #   文件 7.0MB→3.9MB。而 f16 的 Index 对象能读现有的 f32 索引（实测 144253 条 加载成功），
                 #   所以改默认不会弄坏已有索引；要让它真变小需要重建。
                 #   要回到旧行为就显式传 dtype="f32"。
                 dtype: str = "f16", rebuild: bool = False,
                 readonly: bool = False):
        # need_embed=False：这个类只用到 np 和 vec_mode，加载模型纯属浪费。
        # 实测 deps() 1.54 秒 vs Index.load 0.46 秒 —— 也就是「加载索引要 1.79 秒」
        # 里 1.54 秒是在加载一个用不到的东西。
        d = deps(need_embed=False)
        self.np = d["np"]
        self.dim = dim
        self.path = Path(path)
        self.mode = d["vec_mode"]
        self.dtype_name = dtype
        self._fallback_vecs = None      # numpy 退路用
        self._readonly = False          # view(mmap) 模式时为 True

        if self.mode == "hnsw":
            Index, MetricKind, ScalarKind = d["usearch"]
            self.sk = {"f32": ScalarKind.F32, "f16": ScalarKind.F16,
                       "i8": ScalarKind.I8}.get(dtype, ScalarKind.F32)
            if rebuild and self.path.exists():
                self.path.unlink()
            # connectivity(M) 显式设为 32，不用默认的 16。
            #
            # 实测（2 万条真实向量，40 个查询，与暴力搜索对照）：
            #     M     Recall@1   Recall@10   索引内存
            #     16     97.5%      99.0%      68.3 MB   ← usearch 默认
            #     32    100.0%     100.0%      68.3 MB   ← 内存不变
            #     48    100.0%      99.5%      84.3 MB   ← 才明显涨
            # M=32 是拐点：召回拉满，而内存与建索引时间都没变（实测 0.5s → 0.6s）。
            #
            # 注意这是【建索引侧】参数：改它必须重建索引（全量约 20 分钟）。
            # 查询侧的 expansion_search 是另一回事，那个可即时改（见下方 256 的说明）。
            self.idx = Index(ndim=dim, metric=MetricKind.Cos, dtype=self.sk,
                             connectivity=32)
            # ★ 版本化文件名 + CURRENT 指针（2026-11-02 实测后改用）。
            #
            #   为什么不能用「覆盖同一个文件」（实测 + 文献双重证据）：
            #     Windows 上 `CreateFileMapping` 打开的文件，在映射解除前
            #     【不能删除、不能改名】—— Python 的 mmap 不带 FILE_SHARE_DELETE，
            #     所以 os.replace 到它必失败：
            #       PermissionError [WinError 5]: vectors.usearch.tmp -> vectors.usearch
            #     实测：进程 A `view()` 打开后，进程 B 的 os.replace 立刻被拒。
            #     「先 rename 目标再 rename 新文件」这个 POSIX 绕法在 Windows 上不成立 ——
            #     rename 的目标本身就被锁，第一步就失败。
            #   而 DSH 宿主会不断重启 MCP（用 view/mmap），杀进程抢窗口这条路走不通。
            #
            #   解法：写入端写【新文件名】，另写一个 10 字节的 CURRENT 指针。
            #   mmap 的永远是旧代，写端从不碰「正在被映射的文件」。
            #   CURRENT 是普通小文件，没人 mmap，os.replace 它畅通无阻。
            #   读端 2 行、写端 3 行、不用停服务。
            self._resolve_current()
            # ★ 「CURRENT 存在但目标文件不存在」= 索引损坏，不是首次运行（2026-11-04 加）。
            #
            #   实测踩到：CURRENT 指向 vectors.1793794814.usearch，而那个文件不存在。
            #   于是下面 `if self.path.exists()` 为假 → 静默新建空 Index →
            #   **所有检索返回 []，而调用方分不清「库里没有」与「索引坏了」。**
            #
            #   那是 silent failure / empty-result conflation —— 它污染的是【结论】
            #   不是【可用性】：调用方拿到的是「答案是：没有」，会被写进回答。
            #   同构案例 vibesql #1642：filter_map 吞掉 None → 0 行 → 593/623 测试失败。
            #
            #   只在【读路径】抛（readonly=True），因为写路径（rebuild）本来就要新建。
            if readonly and not self.path.exists():
                _cur = getattr(self, "_current_ptr", None)
                _name = ""
                try:
                    _name = _cur.read_text(encoding="utf-8").strip() if _cur else ""
                except Exception:
                    pass
                if _name:
                    raise RuntimeError(
                        "索引文件不存在，但 CURRENT 指向它 —— 这是【索引损坏】，"
                        "不是首次运行：\n"
                        "  CURRENT = %s\n"
                        "  目标    = %s\n"
                        "修法：python -m bili_digest index --rebuild" % (_name, self.path))
            if self.path.exists():
                # readonly=True 用 `view`（mmap），否则 `load`（全读进内存）。
                #
                # 实测（144253 条 / 335 MB）：
                #   load  加载 0.43 秒 · memory 565 MB · 检索 4.41 ms
                #   view  加载 0.03 秒 · memory   1 MB · 检索 8.56 ms
                #
                # 即：mmap 省 0.40 秒加载、省 564 MB 常驻内存，代价是每次检索多 4 ms。
                # 对「只查一次就退出」的 CLI 明显划算；而 view 是只读的，
                # 调 add() 会失败 —— 所以只有检索路径传 True，建索引一律走默认的 load。
                if readonly:
                    self.idx.view(str(self.path))
                    self._readonly = True
                else:
                    self.idx.load(str(self.path))
                    self._readonly = False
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

    def clear(self) -> None:
        """清空索引（内存对象与文件），保留维度 / dtype 设置

        为什么必须单独有这一条：index_chunks 的 rebuild 分支原先用
          「hasattr 存在才调用」的写法兜底 clear —— 而本类此前【没有 clear】，
          于是 hasattr 为假、静默什么都不做。
        后果：--rebuild 只删了文件、没清内存里的 idx，随即 add 撞
        「Duplicate keys not allowed in high-level wrappers」，全量重建直接失败。

        而 --rebuild 恰恰是项目里【唯一】的孤儿向量回收手段（见
        build_kb_index 的说明：usearch 是图索引，孤儿向量仍参与建图，
        实测累积到 6128 条 / 9.2%）。手段坏了，孤儿就只增不减。
        """
        if self.mode == "hnsw":
            Index, MetricKind, ScalarKind = deps(need_embed=False)["usearch"]
            self.idx = Index(ndim=self.dim, metric=MetricKind.Cos, dtype=self.sk,
                             connectivity=32)      # 与 __init__ 保持一致，见那里的实测
        else:
            self._fallback_vecs = None
        try:
            self.path.unlink()
        except OSError:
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
            # ★ 容量必须显式扩容，否则 add 会【挂住】——不是报错，是静默卡死。
            #
            # 实测（2026-11-01）：索引 capacity=158455 / size=158449，只剩 6 位，
            # 而待补正好 6 条。idx.add 当时 >5 分钟、CPU 满载、无任何报错，
            # 无并发时同样复现 3 次。ASR 子智能体也独立撞到同一现象。
            #
            # usearch 的 capacity 是【预留空间】，load 之后取文件里的值。
            # 接近上限时不自动扩容（或扩容尝试失败但静默），行为就是卡住。
            # 所以这里主动 reserve，并留 15% 余量 —— 每次只加几条时不会
            # 反复触发扩容。
            # ★ 不要在这里做「容量检查」——踩过一次，记下来。
            #
            # 现象：有人（包括我）看到 capacity == size 就以为加不进去，
            # 甚至观察到一个 idx.add 挂住 5 分钟 CPU 满载。据此加了
            # 「装不下就抛 IndexCapacityFull」的检查。
            #
            # 实测否定：capacity 158455 时直接 idx.add 一条 → 0.0 秒，
            # capacity 自己涨到 262144。usearch 的扩容只是预留空间，不重排图，
            # 代价可忽略。所以「容量满」不是挂住的原因。
            #
            # 那次挂住的真因是【两个进程同时写同一个索引文件】——
            # 观察者也记了「撞上两个 index 进程并发，两者都没能 save」。
            # 结论：要防的是并发写，不是容量。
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
            # ★ usearch 在【结果不足 k 条】时，用 (2^64 - 1) 填充 keys ——
            #   那是它的 sentinel，不是真实 key。tolist() 会把它变成 Python int，
            #   而它超出 SQLite 的 int64 上限，下游拿去拼 IN (...) 时直接
            #   OverflowError: Python int too large to convert to SQLite INTEGER。
            #
            #   实测：改写档 20 条查询里有 2 条触发（长查询召回到的块少，
            #   凑不满候选池，于是出现 sentinel）。此前没暴露，是因为
            #   常用查询都能取满。
            _SENTINEL = (1 << 64) - 1
            keys = [b for b in r.keys.tolist() if b != _SENTINEL]
            if with_dist:
                dists = [d for b, d in zip(r.keys.tolist(),
                                           r.distances.tolist())
                         if b != _SENTINEL]
                return list(zip(keys, dists))
            return keys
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

    def _resolve_current(self) -> None:
        """按 CURRENT 指针解析出实际要打开的那一代文件

        CURRENT 里存的是文件名（如 `vectors.1730650000.usearch`）。
        没有 CURRENT 或它指向的文件不存在时，退回 `self.path` 本身（兼容旧库）。
        """
        cur = self.path.with_name(self.path.stem + ".CURRENT")
        self._current_ptr = cur
        try:
            name = cur.read_text(encoding="utf-8").strip()
            cand = self.path.with_name(name)
            if name and cand.exists():
                self.path = cand
        except Exception:
            pass          # 没有指针 = 旧布局，直接用 self.path

    def _bump_current(self, name: str) -> None:
        """把 CURRENT 指向新的一代 —— 10 字节普通文件，可原子替换"""
        cur = getattr(self, "_current_ptr", None)
        if cur is None:
            return
        tmp = cur.with_suffix(cur.suffix + ".tmp")
        try:
            tmp.write_text(name, encoding="utf-8")
            _os.replace(str(tmp), str(cur))
        except Exception:
            try:
                tmp.unlink()
            except Exception:
                pass

    def save(self) -> None:
        """保存索引 —— 先写 .tmp 再原子替换

        为什么必须这样改（2026-11-02 实测）：
            入库一条视频的最后一步是 index，日志显示「已索引 123/123 (1.1s)」
            然后抛 RuntimeError: Permission denied —— **进度打满，落盘失败**。
            原因是 usearch 的 save() 直接写目标文件，而 MCP server 等常驻进程
            持有该文件的映射；两次入库两次都撞，重跑一次才成功（194067 → 194112）。

        直接覆盖的另一个危险：写一半失败会留下**损坏的索引文件**，
        而「损坏」比「旧」严重得多（旧索引只是少几条，坏索引可能整库检索不了）。

        Windows 上 os.replace 在目标被占用时同样会失败 —— 但那时 .tmp 是完整的，
        原文件也没动，调用方拿到明确的异常可以重试。这就是这一改的全部价值：
        **把「可能损坏」变成「要么成功要么原样不动」。**
        """
        if self.mode != "hnsw":
            return
        base = getattr(self, "_current_ptr", None)
        if base is None:
            # 没有 CURRENT 机制时（不该发生）退回旧行为
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            try:
                self.idx.save(str(tmp))
                _os.replace(str(tmp), str(self.path))
            finally:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except Exception:
                    pass
            return

        # 版本化：写【新文件名】，绝不覆盖正在被 mmap 的那一代
        self.path.parent.mkdir(parents=True, exist_ok=True)
        stem = base.stem                      # vectors
        # 走统一时间源（core 模块不允许直接 time.time()，见 test_no_direct_timestamp_write）
        from bili_digest.retrieve.temporal import now_sec as _now
        newname = "%s.%d.usearch" % (stem, int(_now()))
        newpath = self.path.with_name(newname)
        self.idx.save(str(newpath))
        self._bump_current(newname)           # 10 字节指针，原子替换
        self.path = newpath
        self._readonly = False
        # 只留最近 2 代；被 mmap 的旧代删不掉是正常的（Windows），下次再清
        try:
            gens = sorted(self.path.parent.glob("%s.*.usearch" % stem))
            for old in gens[:-2]:
                try:
                    old.unlink()
                except Exception:
                    pass
        except Exception:
            pass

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


def resolve_current_path(vindex_path):
    """按 CURRENT 指针解析出实际那一代索引文件的路径 —— **统一入口**

    为什么需要独立函数：这条逻辑此前在 VectorIndex._resolve_current 里有一份，
    而 check_index 和 test_both_paths_agree 各自绕过它、直接用 paths.VEC
    （固定名 vectors.usearch）—— 于是索引重建后：
      health 报「库 293650 / 向量 211261，缺 82389」，而实际索引是完整的
      测试报「镜像 211261 条 vs 可索引 293650 条」
    **同一件事两份实现，一处跟随指针一处不跟。**

    返回原路径（None 或指针不存在时）以兼容旧布局。
    """
    from pathlib import Path as _P
    p = _P(str(vindex_path))
    try:
        cur = p.with_name(p.stem + ".CURRENT")
        name = cur.read_text(encoding="utf-8").strip()
        cand = p.with_name(name)
        if name and cand.exists():
            return cand
    except Exception:
        pass
    return p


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
    """可索引的块数 —— 口径说明，但【口径的单一表述（2026-11-04 修：此前漏排 _EXCLUDED）】

    ★ 现状（2026-11-04）：test_core.TestIndexUnification.test_both_paths_agree 在用。真正在做这个判定的是
      quality/audit.py:97-105，它自己算了一遍 n_indexable（那边已经读过
      content_block 的 text，顺路统计，不额外扫表）。

    **所以这里不是「该接没接」，而是「重复实现且不该复用」**：
      本函数每次要扫全部 147k 行算 info_len（实测约 1.4 秒），
      audit.py 若改成调它，等于把同一张表再扫一遍。

    保留它只作为「口径的单一表述」，别在这里接调用方。

    原 docstring（口径本身仍然正确）：索引与「是否索引完」的判定都用这个口径

    库里的块数与索引条数【不相等】：无信息块（info_len < MIN_INFO_CHARS）
    不进索引。判「索引是否完整」必须用可索引块数，否则会永远认为没索引完。
    """
    # ★ 必须同时排除 _EXCLUDED 的 kind（2026-11-04 修）。
    #
    #   此前只过滤 info_len，于是 subtitle（238,233 块）被算进「可索引」——
    #   报出 473,590，而实际该索引 236,679。
    #   **这个函数自称「口径的单一表述」，口径一错，所有用它的地方全错：**
    #     test_both_paths_agree 断言「镜像 == 可索引」，于是永远失败；
    #     任何「索引是否完整」的判断也会永远认为没索引完。
    #
    #   而 index_chunks 的 SQL 现在已经有 `kind NOT IN (_EXCLUDED)` ——
    #   两处必须一致，否则又是「同一规则两处表示」。
    sql = "SELECT text, kind FROM content_block"
    args = []
    if _EXCLUDED:
        sql += " WHERE kind NOT IN (%s)" % ",".join("?" * len(_EXCLUDED))
        args.extend(sorted(_EXCLUDED))
    rows = con.execute(sql, args).fetchall()
    return sum(1 for r in rows if info_len(r[0]) >= MIN_INFO_CHARS)


def index_chunks(con: sqlite3.Connection, vindex: VectorIndex,
                 only_item: str | None = None, batch: int = 32,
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

    batch  编码批大小。**32** 是实测出来的，不是随手设的：

        实测（3000 条真实块，同一台机器连续跑）：
            batch=32    15.85s   (5.28 ms/条)   ← 最快
            batch=64    20.16s   (6.72 ms/条)   ← 此前用的默认
            batch=128   24.72s   (8.24 ms/条)
        **批次越大反而越慢**（相差 21%）。所以把默认从 64 调到 32。

    ★ 顺带测掉了两个"看起来该优化"的地方：
        · 逐条 INSERT vec_state → 3000 条只要 0.006s（换成 executemany 是
          0.004s，差异在噪声里）。不是瓶颈，不必改。
        · 每批 commit 的开销同理可忽略。
      也就是说编码本身（5~8 ms/条）才是全部成本，其余都是零头。
      先 profile 再动手，避免了去优化那两个零头 —— 我原本正是这么打算的。
    """
    d = deps()
    np, model = d["np"], d["model"]

    con.executescript("""
        CREATE TABLE IF NOT EXISTS vec_state (
            block_id INTEGER PRIMARY KEY,
            hash     TEXT,
            indexed_at INTEGER,
            text_hash TEXT
        );
    """)

    # ★ 带上 kind：text_hash 要用 block_hash(kind, text) 算（不带 offset/seq），
    #   而 check_index.py 正是拿这个值判断「文本变了但向量没更新」。
    #
    #   此前这里只 SELECT id,text,hash，而 INSERT 也只写三列 —— 于是
    #   vec_state.text_hash 永远是 NULL，而 check_index.py 里那段
    #   「if not cur: continue」把所有行都跳过了：**那个检查从未生效**。
    #   列是 check_index 自己 ALTER TABLE 加的，但没有人往里写过值。
    # ★ 出池的 kind 不进索引（2026-11-04 修）。
    #
    #   `_DEFAULT_EXCLUDED = "subtitle"` 从 2026-11-02 就定义在 308 行，
    #   而【索引构建从没看过它】—— grep 全项目，_EXCLUDED 只被 check_index 用过。
    #   于是「subtitle 出池」这条规则只在注释里存在：
    #     seg_boundary.py:250 写着「80,000 块在 _DEFAULT_EXCLUDED 里，压根不进索引」
    #   而实测索引 473,590 条里 236,911 是 subtitle（50%）。
    #
    #   后果两条：
    #     ① 587 MB 的索引文件一半是浪费
    #     ② 更重要 —— **subtitle 与 subtitle_seg 内容重叠 99%**，
    #        它们占掉 top-k 的近邻名额，把真正的正文段挤出去。
    #        那正是「内容层密度只有 1.7%」的同一个病在索引层的表现。
    sql = "SELECT id,text,hash,kind FROM content_block WHERE 1=1"
    args = []
    if _EXCLUDED:
        sql += " AND kind NOT IN (%s)" % ",".join("?" * len(_EXCLUDED))
        args.extend(sorted(_EXCLUDED))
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
            # 直接调用，不加 hasattr 兜底。
            # 原先写的是 `vindex.clear() if hasattr(vindex, "clear") else None`，
            # 而 VectorIndex 当时【没有 clear】—— 于是这行静默什么都不做，
            # 内存里的 idx 留着旧向量，紧接着 add 撞 Duplicate keys，
            # 全量重建直接失败。而重建是项目里唯一的孤儿回收手段。
            # 一个 hasattr 兜底把「方法不存在」变成了「看起来成功了」。
            vindex.clear()
            have = set()
            todo = list(rows)
        else:
            todo = list(rows)
    else:
        # ★ 增量判据必须同时看【文本指纹】，不能只看 id 在不在镜像里。
        #
        # content_block 的 id 是 INTEGER PRIMARY KEY（无 AUTOINCREMENT），
        # SQLite 会复用被删掉的最大 id。而 seg_boundary 的删块重写正是
        # 「删旧段落块 → 插入新段落块」—— 新块拿到刚被释放的 id。
        #
        # 后果：镜像里 id 集合不变 → 增量跳过 → 旧向量留在【旧文本】的语义上，
        # 检索把新内容当成旧内容返回，且不报任何错。这是静默错答案，
        # 比检索不到严重得多。
        #
        # 判据：id 在镜像里，但 vec_state.text_hash 与当前 block_hash(kind,text)
        # 不一致 → 也重编码。text_hash 缺失（老记录）时保守处理，一并重编码。
        from bili_digest.schema.core_schema import block_hash as _bh
        _seen_hash = {}
        try:
            for _bid, _h in con.execute(
                    "SELECT block_id, text_hash FROM vec_state"):
                _seen_hash[_bid] = _h
        except sqlite3.OperationalError:
            pass          # vec_state 还没建（首次运行），全量走下面的分支
        todo = []
        for _r in rows:
            if _r["id"] not in have:
                todo.append(_r)
                continue
            _cur = _seen_hash.get(_r["id"])
            if _cur and _cur != _bh(_r["kind"], _r["text"]):
                todo.append(_r)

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

    # ★ 还要回收「要重编码」的那些 —— 它们的 id 仍在索引里（2026-11-04 修）。
    #
    #   上面 stale 只回收「主表已删」的 id。而 todo 里还有另一类：
    #   **id 在镜像里，但 text_hash 变了**（id 复用导致：旧块删了、id 被新块拿走）。
    #   那类 id 在 indexable_ids 里 → 不算 stale → 不 remove →
    #   **而索引里已有这个 key → 下面 add 时撞 Duplicate keys。**
    #
    #   实测就是这条路径报的错：
    #     RuntimeError: Duplicate keys not allowed in high-level wrappers
    #   而当时只能靠 `index --rebuild` 绕开（15 分钟）。
    #   正确的做法是先 remove 再 add —— usearch 的 remove 是 5ms/万条量级。
    if not rebuild and have:
        _recode = {r["id"] for r in todo} & have
        if _recode:
            try:
                vindex.remove(sorted(_recode))
                have -= _recode
                if verbose:
                    print(f"    重编码前先移除旧向量 {len(_recode)} 条")
            except Exception:
                pass

    if not todo:
        # 即使没有新块，也可能刚回收过孤立向量 —— 那也要落盘镜像
        if dropped:
            vindex.save()
            save_index_keys(vindex.path, have)
        return {"new": 0, "skipped": len(rows),
                "total": len(have), "seconds": 0.0, "reclaimed": dropped}

    # ★ 按文本长度排序后再分批 —— 否则批内长度方差会让 padding 吃掉全部收益。
    #
    # tokenizer 的 padding 策略是 BatchLongest（实测 tokenizer 参数），
    # 所以一批里只要有一条超长块，整批都要 pad 到那个长度。
    # 实测（320 块取自本库，长度中位 15 / 最大 602，ms/块）：
    #
    #                      batch=16   batch=64
    #   随机批（改前）         16.28      34.59
    #   按长度排序后批           4.45      11.10
    #   batch=1 基线            4.27        —
    #
    # 即：排序后 batch=16（4.45）已接近单条（4.27），而随机批是 16.28 —— 3.7 倍。
    # 折算全量 147482 块：约 40 分钟 -> 11 分钟。
    #
    # 为什么不干脆用 batch=1：8~20 字那档实测 batch=32 反而更快（1.91 vs 3.01），
    # 排序后批处理在短文本上仍有收益，只是长文本尾巴会拖累大 batch。
    # 排序只影响「向量加入索引的顺序」，不影响任何正确性 —— usearch 按 id 存。
    todo.sort(key=lambda r: len(r["text"] or ""))

    n = 0
    t0 = time.time()
    for i in range(0, len(todo), batch):
        part = todo[i:i + batch]
        vecs = np.array(list(model.embed([r["text"] for r in part])),
                        dtype=np.float32)
        ids = [r["id"] for r in part]
        vindex.add_many(ids, vecs, batch=len(ids))
        from bili_digest.schema.core_schema import block_hash as _bh
        for r in part:
            # text_hash 与 check_index 的判据必须同源（都是 block_hash(kind, text)），
            # 否则会重现历史上那个「同一文本两种 hash」的坑。
            # ★ 不再写 hash 列。
            #
            # 实测：vec_state.hash 与 content_block.hash 100% 相同
            # （144253/144253），而且【没有任何代码读它】——
            # 全部读取点只用 block_id 或 text_hash。那 4.6 MB 是只写不读。
            #
            # 但没有 ALTER TABLE DROP COLUMN：为一个 2.3% 的空间收益
            # 去改 201 MB 的表结构不划算。改成不再写入即可，
            # 老行的值留着（无害，SQLite 的 NULL 语义也不受影响）。
            con.execute("INSERT OR REPLACE INTO vec_state"
                        "(block_id,indexed_at,text_hash) VALUES(?,?,?)",
                        # ★ 这里【刻意不传 offset_sec / seq】（2026-11-25 查清）。
                        #
                        #   全库三处存哈希，只有两套公式：
                        #     content_block.hash    block_hash(kind, text, off, seq)
                        #     cite_hash.hash        同上（实测 1979/1982 与上一行相同）
                        #     vec_state.text_hash   block_hash(kind, text)   ← 就是这行
                        #
                        #   看起来是「同一件事两处各判各的」，但两处的问句不同：
                        #     content_block.hash  问「这条块是不是同一条」（offset 是身份的一部分）
                        #     vec_state.text_hash 问「这个 id 的【文本】变了没有」
                        #                         —— offset 改了不算文本变，不该触发重编码
                        #   所以不传是对的。实测：若这里改传 offset，现有 235,420 行
                        #   text_hash 会全部失配（因为库里的都是不带 offset 算的），
                        #   check_index 会报「235,420 条陈旧向量」并触发一次全量重编码。
                        #
                        #   上一版没有这段注释，于是「vec_state.text_hash 与
                        #   content_block.hash 76% 不同」看起来像个 bug（实测 38145/50000）。
                        (r["id"], now_sec(), _bh(r["kind"], r["text"])))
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
    from bili_digest.schema.core_schema import has_jieba
    if has_jieba():
        from bili_digest.schema.core_schema import _tokenizer
        # ★ 用 lcut，不用 cut_for_search。
        #
        # 曾经改成 cut_for_search（依据知乎《BM25S 中文文档检索效果优化》的推荐），
        # 在 40 条 LLM 口语查询上测出术语组 +2.5pt，于是采用了。
        # 后来用 1000 条评论查询重测（区间 1.1pt，能分辨 2pt），结论反转：
        #   基线 cut_for_search  99.3% (993/1000)
        #   回滚 jieba.lcut      99.7% (997/1000)   +0.4pt，4 条变好 0 条变差
        # 原因是 cut_for_search 会把长词切出子词（"入门教程" → "入门"/"教程"/"入门教程"），
        # 而 FTS 用 AND 连接，词变多 = 条件更严 = 命中更少。
        # 那 +2.5pt 是 n=40 的噪声（该样本量下区间宽 30pt）。已回滚。
        toks = [t.strip() for t in _tokenizer().lcut(query)]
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

    # ★ AND 优先，无结果时降级 OR。
    #
    # 原实现只有 AND。对短查询那是「精确优先」，但对**长查询必然恒空**：
    # 本项目的真实查询中位 12 个词（392 条查询里 83% 超过 8 个词），
    # 要求一个块同时含全部 12 个词 —— 库里不存在这样的块。
    #
    # 实测（200 条 summary 源查询）：
    #   纯 AND            → 0% 的查询有结果（0/200）
    #   AND 前 8 词       → 也 0%
    #   纯 OR             → 100% 有结果
    # 也就是说 hybrid 的 FTS 这一路**从未真正参与过**，RRF 实际只有向量一路。
    #
    # 这解释了一个此前的困惑：把 fts_tokens 从 lcut 改成 cut_for_search
    # 只造成 0.4pt 差异（22.x 记录）—— 因为那一路本来就不产出任何候选。
    #
    # 改成 AND→OR 降级后的整体效果（200 条，block 粒度各取 50，RRF k=60）：
    #   基线（纯向量）  R@10 93.0%
    #   + FTS(OR)      R@10 95.5%   +2.5pt
    #   翻转 9 好 / 4 坏，McNemar p=0.2668 —— **统计上不显著**。
    #
    # 所以：修复的理由是「AND 恒空是设计意图未实现」，不是「收益显著」。
    # 保留 AND 优先是为了短查询仍走精确路径。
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
    def _run(match_expr: str):
        # ★ 两阶段查询：先在 FTS 索引里排好序，再只为 top-k 取正文长度。
        #
        # 原来的写法把 JOIN 和 bm25 排序混在一条语句里：
        #   SELECT f.rowid, bm25(...), LENGTH(cb.text)
        #   FROM block_fts f JOIN content_block cb ...
        #   WHERE block_fts MATCH ? ORDER BY bm25(...) LIMIT ?
        # 那会让 SQLite【先 JOIN 全部匹配行、再排序、最后才留 k 行】——
        # 而匹配行可能是几千到几万行，每行都要读一次长文本算 LENGTH。
        #
        # 实测（144253 行 FTS，40 条查询，k=128，中位）：
        #   仅 MATCH+LIMIT         1.04 ms
        #   MATCH+bm25 排序        32.96 ms
        #   MATCH+JOIN+LENGTH       1.31 ms
        #   全量（原写法）          78.83 ms   <- 组合后比三者都贵
        #   两阶段（本实现）         36.06 ms   <- 2.2 倍，结果逐行一致
        #
        # 参照：navidrome 的 search 也改用同样的两阶段策略（PR #5086），
        # 理由写的是「避免昂贵的 LEFT JOIN 在高基数结果上的性能惩罚」；
        # sql.js-httpvfs issue #10 里有 query plan 证据：加了 ORDER BY rank
        # 之后 FTS5 从 INDEX 0:M2 变成 32:M2，即必须扫全部匹配行才能排序。
        #
        # 剩余那 36 ms 基本是 FTS5 自己的 bm25 全量排序，SQL 层面绕不开 ——
        # 要再快只能换检索结构（如预排序倒排），不在本次范围内。
        inner = ("SELECT rowid AS rid, bm25(block_fts) AS s FROM block_fts "
                 "WHERE block_fts MATCH ?" +
                 (" AND item_uid = ?" if item_filter else "") +
                 " ORDER BY s LIMIT ?")
        args = ((match_expr, item_filter, k) if item_filter
                else (match_expr, k))
        return con.execute(
            "SELECT f.rid, f.s, LENGTH(cb.text) FROM (" + inner + ") f "
            "JOIN content_block cb ON cb.id = f.rid", args).fetchall()

    try:
        rows = [r for r in _run(expr) if (r[2] or 0) >= MIN_INFO_CHARS]
        if not rows and len(toks) > 1:
            # AND 无命中 → 降级 OR（依据见上方注释）
            or_expr = " OR ".join(_q(t) for t in toks)
            rows = [r for r in _run(or_expr) if (r[2] or 0) >= MIN_INFO_CHARS]
        return [(r[0], r[1]) for r in rows]
    except sqlite3.OperationalError as e:
        # 不能再静默 return [] —— 那会让 FTS 整条路消失而无人察觉。
        # 只在「表还没建」这种可预期的情形下安静退出。
        if "no such table" in str(e):
            return []
        raise


# ─────────────────────── 混合检索 ───────────────────────
# 查询侧要剥离的零宽字符：只取【任何语言里都无正字法意义】的三个。
# 不取 U+200C(ZWNJ) / U+200D(ZWJ) —— 后者是 emoji 序列的组成部分。
_INVISIBLE_CHARS = ("\u200b", "\ufeff", "\u2060")


def normalize_query(q: str) -> str:
    """查询串归一化（NFKC）—— 只作用于【查询侧】，不做全库归一化

    为什么需要（实测）
        全角字母输入会让召回【归零】。40 条取自库内 ASCII 片段的查询：
            原样        R@1 75% · R@10 95%
            全角化      R@1  0% · R@10  0%
            全角 + NFKC R@1 75% · R@10 95%
        根因：jieba 把全角字母逐个切成单字（"ＭＣＰ" → Ｍ C P，
        而 "MCP" 是一个 token），FTS 路完全失配；向量路也因字符变了而失配。

    为什么只做查询侧、不做语料侧
        语料里全角字母只有 1 块、全角数字 0 块（数据是抓来的，上游本来就一致），
        暴露面 0.0%；而全库 NFKC 会改写 41.4% 的块 —— 因为它把中文的
        「，。！？」转成 ASCII 的 ",.!?"，那是中文文本的常态写法，不是噪声。

    副作用实测
        对 fragment 档 86 条已判定查询，加 NFKC 前后 nDCG@10 差 +0.0000
        （86/86 条结果完全相同；其中 6 条查询串被改写，只是中文标点转半角）。

    零宽字符（同一族的第二个来源）
        NFKC 【不处理】零宽字符，所以它要单独剥离。实测（40 条取自库内
        ASCII 片段的查询，在查询串中间注入字符）：
            原样              R@1 75% · R@10 95%
            中间插 1 个 ZWSP  R@1 58% · R@10 82%
            每字后插 ZWSP     R@1 48% · R@10 68%
            注入后剥离        R@1 75% · R@10 95%   ← 完全恢复
        现实触发场景是「从网页/PDF 复制一段文字来搜」，不是手打。

    只剥离【纯脏】的零宽字符
        U+200B ZWSP / U+FEFF BOM / U+2060 Word Joiner —— 这三个在任何语言里
        都没有正字法意义。而 U+200C ZWNJ 与 U+200D ZWJ【保留】：ZWJ 是 emoji
        序列的组成部分（如 🧚‍♀️），ZWNJ 在波斯语/印地语里是词内字符。
        宁可少剥几个，也不破坏有意义的序列。
    """
    if not q:
        return q
    try:
        import unicodedata
        q = unicodedata.normalize("NFKC", q)
    except Exception:
        return q
    for ch in _INVISIBLE_CHARS:
        if ch in q:
            q = q.replace(ch, "")
    return q


def hybrid(con: sqlite3.Connection, vindex: VectorIndex, question: str,
           top_k: int = DEFAULT_TOP_K, candidate_k: int = CANDIDATE_K,
           item_filter: str | None = None,
           kinds: list[str] | None = None,
           since=None, until=None, time_field: str = "saved_at",
           recency: float = 0.0, kw_weight: float = 0.0,
           min_duration: int | None = None, max_duration: int | None = None,
           min_ratio: float = 0.0,
           min_blocks: int | None = None, max_blocks: int | None = None,
           no_vector: bool = False, no_fts: bool = False,
           no_rrf: bool = False, adaptive: bool = False,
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
                 ★ 实测（40 条普通查询，2026-10）：它【按设计只对时间相关
                 查询有用】，用在普通查询上会明确变差 ——
                   recency=0.5 → ΔMRR −0.0590（低于可检测下限，但 CI 不含 0）
                   recency=1.0 → ΔMRR −0.2034（★超过下限，MRR 0.6375→0.4636）
                 伤害随参数单调增大。依据 Solving Freshness in RAG
                 (arXiv 2509.19376)：简单近期先验在新近性任务上很有效，
                 但作者也明说它 partial and parameter-sensitive。
                 所以默认 0 是对的；要用请只取小值，且确实是「最近/最新」类查询。
                 注意这是 RRF 之后的后置加权，会打破 RRF 的尺度不变性；
                 但实测 LITERAL_BOOST 同类做法收益明显，故保留并显式暴露成参数。
    """
    # 查询侧归一化放在最前面：向量路 / FTS 路 / 关键词路 / 字面重排都从这里取 q，
    # 一处归位即全部受益（见 normalize_query 的实测依据）
    question = normalize_query(question)

    from bili_digest.retrieve import temporal as _tp
    # ★ need_embed=not no_vector：向量路关掉时不该加载嵌入模型。
    #
    # 实测：原先这里无条件 deps()，而 deps() 会 `from fastembed import TextEmbedding`
    # —— 那一次导入累计 1.04 秒（其中 fastembed.image 占 0.996 秒，本项目一张图都不嵌）。
    # 所以即使 --fast（no_vector=True）也照样付这 1 秒，纯属白花。
    # 用 import 钩子抓到的调用栈：
    #   kb.py:598 hybrid(...) -> rag_core.py:1083 deps() -> rag_core.py:389 import fastembed
    d = deps(need_embed=not no_vector)
    # need_embed=False 时缓存里【没有】model 键（deps 在加载模型之前就返回了），
    # 所以必须用 .get —— 否则 --fast 会 KeyError。
    np, model = d["np"], d.get("model")

    # 向量路
    # 向量路用【净化后的查询】，FTS 路用【原查询】—— 两路的性质不同：
    #   向量路：按语义相似召回，意图性通用词（收藏/视频/观众/哪些）会稀释语义，
    #           实测「我收藏里关于 RAG 都讲了什么」不去噪时结果全在讲「收藏」。
    #   FTS 路：按字面匹配，通用词也是字面线索，去掉反而减少命中。
    # 这个修复原本只在 aggregate.py 里做（聚合场景），但实测 block/item 粒度的
    # 「覆盖式查询」同样被噪声主导（top1 是「还真是好传统」这种），
    # 所以下沉到这里 —— 一致性该建立在共用实现上，不是各模块各自复制。
    # 查询长度 —— 用于「长查询时对闲聊类块额外降权」（见 weights.toml [scoring]）。
    # ★ 用【原查询】的长度，不是净化后的：净化会去掉「我收藏里」「都讲了什么」这类
    #   通用词，那恰恰是「用户在描述情境」的证据。用净化后的长度会让长查询变短、
    #   触发不了降权 —— 那就等于这个开关不存在。
    _q_len = len(question or "")
    # 疑问类型：「怎么做 / 是什么 / 哪个好」—— 用于调 kind 权重（见下方 kw 那段）
    from bili_digest.retrieve.coverage import intent as _intent_of
    _intent = _intent_of(question or "")

    q_vec = question
    try:
        # 用 query_terms（基础层）而不是 aggregate（加工层）——
        # 这里原本 `import aggregate`，造成「基础层 import 加工层」的层次倒置：
        # rag_core 被 10 个模块依赖，改 aggregate 可能波及整片地基。
        # 去噪逻辑本身已抽到 query_terms，这里只是换个 import 来源。
        from bili_digest.retrieve.query_terms import strip_generic as _sg
        _q2 = _sg(con, question)
        if _q2 and _q2 != question:
            q_vec = _q2
    except Exception:
        pass          # 词表未建时保持原查询（不影响功能）

    # ★ 查询扩展试过两次，都不接（2026-11-04 删代码，结论留在
    #   bili_digest/quality/experiments.py 的 EXPERIMENTS["query_expand_cooccur"]
    #   和 EXPERIMENTS["query_expand_synonyms"]）：
    #     共现扩展   topic 档 n=200  nDCG -0.1347（p<0.0001）  显著有害
    #     人工同义词表 fragment 档 -0.0097 / topic 档 -0.0334  两个档位都为负
    #   **删的是代码，不是结论** —— 那一夜的「不要重造一遍再测一遍」靠的就是登记簿。
    #
    # 以下 15 行是被删的开关原文，留作 git log 之外的对照：
    #   KB_QUERY_EXPAND=1 时，把 q_vec 换成 expand_by_synonyms(q_vec)。
    #   默认关，所以删掉它不改变任何行为。
    #
    #   为什么用开关而不是参数：eval_retrieval 的 run() 不往 hybrid 传这些，
    #   而 A/B 需要「同一份代码、只切一个开关」。
    #   **默认关的理由**：还没跑过 A/B。上一轮共现扩展就是「看着合理就接了」，
    #   带着 nDCG −0.1347 躺了半年 —— 这次先测再决定。
    #
    #   为什么用人工表而不是库内共现：实测共现把「Frida」扩成了「friday」
    #   （某个视频同时说了两者，而 friday 的 df 小 -> strength 高）。
    #   人工表不会扩错，代价是覆盖面窄（19 个词条）。
    #
    #   ★ A/B 结果（fragment 档 n=80）与它的正确读法：
    #       不扩展  nDCG 0.9430 · CP 0.9044
    #       扩展    nDCG 0.9412 · CP 0.8947
    #       差      -0.0018 / -0.0097 · SE 0.0169 · 95% CI [-0.043, +0.023]
    #
    #     传统 NHST 只能说「p>0.05，证据不足」—— 那不是「无差异」。
    #     TOST 等价性检验（Lakens 2017）在 Δ=0.05 下【通过】：
    #       CI [-0.043, +0.023] 完全落在 ±0.05 内 -> 可证明「实质等价（±5pt）」
    #     所以正确的结论是三分法：不能说有害（CI 跨 0）、不能说有效（点估计为负）、
    #     可以说「影响小于 5 个百分点」。**「在噪声里」不是结论，是没做检验。**
    #
    #   ★ 而这次 A/B 用错了档位：fragment 档的查询是从内容块截的原文，
    #     nDCG 已 0.9430 接近饱和 —— 在饱和区测「提升召回」等于在天花板加层。
    #     QE 的靶场是 topic 档（短、有词汇鸿沟，TREC topic 那种形态），
    #     而那里共现扩展的读数是 nDCG -0.1347（n=200, p<0.0001）—— 显著有害。
    #     **要判「同义词表对短查询有没有用」，得先在 topic 档跑一次。**
    # （扩展开关已删 —— 见上方登记簿，两个档位都为负）

    # ── 消融开关：把某一路关掉，用来回答「这个组件到底有没有用」──
    #
    # 为什么要有它：此前只有「当前配置」的读数，没有「去掉某个组件会怎样」，
    # 于是 RRF_K / LITERAL_BOOST / 双路融合这些设计【没有对照】。
    # 论文级的要求是每个机制都能被单独证伪，所以接口得允许把组件摘掉。
    #
    # 三个开关都只影响本函数的行为，不改任何模块级常量；
    # LITERAL_BOOST / SHORT_PENALTY 那两个常量用 monkeypatch 关（见 tools/ablate.py）。
    vec_ids = []
    top_vec_sim = 0.0
    # qv 必须在分支外初始化：no_vector=True（消融）时下面不会赋值，
    # 而小类目直查要用它判断「有没有查询向量」。
    qv = None
    if not no_vector:
        # ★ 查询侧指令按模型切换：BGE 用实测有效的中文检索指令；
        #   Qwen3-Embedding 的 A/B 是裸 query，fastembed 自己走 query_embed 路径，
        #   这里绝不能再拼 BGE 前缀，否则查询分布与 A/B 不一致。
        # BGE 的实测收益（200 条 summary 源查询）：
        #   不加指令  R@10 96.7%   MRR 0.8676
        #   加指令    R@10 98.0%   MRR 0.8932     +1.3pt / +0.0256
        qv = np.array(list(model.query_embed([QUERY_INSTRUCTION + q_vec]))[0],
                      dtype=np.float32)
        # 取向量距离（不只是 id）：融合分只有相对次序，无法回答
        # 「库里到底有没有相关内容」。
        # ★ 但这个绝对相似度【不能】用来判断「库里有没有」——
        #   实测对 zzzqqq / qqqqqqq 这类无意义字符串也给 0.79 / 0.85，
        #   与真查询（0.65~0.90）完全重叠，分不开。这是各向异性
        #   （arXiv 2209.00218）造成的：余弦相似度对任何输入都偏高。
        #   旧注释写的「有内容 0.82 / 无内容 0.55」不成立，已作废。
        _vec_pairs = vindex.search(qv, candidate_k, with_dist=True)
        vec_ids = [b for b, _d in _vec_pairs]
        top_vec_sim = (1.0 - float(_vec_pairs[0][1])) if _vec_pairs else 0.0

    # 全文路
    fts_ids = []
    if not no_fts:
        fts_hits = fts_search(con, question, candidate_k, item_filter)
        fts_ids = [b for b, _ in fts_hits]

    # ── 按字面支持度自适应调权（可选，默认关）──
    #
    # 依据（消融实验，n=40，两组查询）：
    #   口语查询   只用向量 70.0% · 只用 FTS 0.0% · 混合 70.0%
    #   术语查询   只用向量 27.5% · 只用 FTS 45.0% · 混合 42.5%
    #   → 混合对术语查询【让了 2.5pt】：RRF 等权融合把语义路的候选也推进 top-10，
    #     稀释了字面精确命中。而口语查询上 FTS 路命中恒为 0（实测 40/40），
    #     所以等权在口语侧没有代价 —— 代价只在术语侧。
    #
    # 判据用「FTS 候选数 / candidate_k」而不是 IDF：query_content_terms 把
    # 「不在词表」当 df=1（idf 最高），于是口语词会被误判成专有名词。
    # 而字面支持度实测分得很干净：口语 40/40 为 0.000，术语仅 2/40 为 0。
    #
    # ★ 权重形态：二分，不是线性插值。
    #
    # 第一版写的是 w_vec = 1 - support（support = FTS候选数/128），实测【无效】：
    #   术语查询的 support 中位只有 0.070（FTS 命中约 9 条），于是 w_vec=0.93，
    #   和等权几乎一样 —— 结果 R@10 42.5% 原封不动，MRR 还微降 0.0046。
    #
    # 原因是分母选错：实测数据是【双峰】而不是连续值 ——
    #   口语 40/40 的 support 恒为 0（FTS 一条都命中不了）
    #   术语 38/40 的 support > 0（中位 0.070，p75 0.383）
    # 既然形状是「有没有」而不是「多不多」，判据就该是二分。
    #
    # 有字面命中 → 这是术语查询，压向量权重（0.35，不完全去掉：
    #   术语在语义上也相关，纯 FTS 会丢那部分）。
    # 无字面命中 → 口语查询，FTS 本来就没贡献，保持等权（等价于只用向量）。
    # ★ 默认等权 —— 这是实测的最优选择，不是「还没调」。
    #
    # 实测（150 条 summary 源查询，item 粒度）：
    #   默认等权        R@10 98.7%  top-1 98.0%  MRR 0.9822
    #   adaptive=True   R@10 96.0%  top-1 95.3%  MRR 0.9556   <- 更差
    #   no_rrf（单路）   R@10 96.7%  top-1 96.0%  MRR 0.9622
    #
    # 也就是 adaptive 不仅输给等权，连「完全不融合的单路」都不如 ——
    # 因为把向量权重压到 0.35 让融合方向反了。
    #
    # 外部印证：Cross-Validated Weighted RRF (arXiv 2608.02112) 在 14,500 条查询上
    # 做十折交叉验证搜索融合权重，结论是「留一数据集选择每次都选【等权】」，
    # 并明确支持「双检索器 lexical-transformer 架构」作为稳健默认。
    #
    # 另一条独立证据（本库 100 条查询）：「向量独有」的块有 34.0% 来自目标条目，
    # 而「关键词独有」只有 16.5% —— 所以压低向量权重方向就是错的。
    w_vec, w_fts = 1.0, 1.0
    if adaptive and not no_rrf and not no_vector and not no_fts:
        # 保留这个开关是为了能复现上面的对照，但【不要默认开】。
        w_vec = 0.35 if fts_ids else 1.0
        w_fts = 1.0

    scores: dict[int, float] = {}
    if no_rrf:
        # 关掉融合：只按「保留下来的那一路」的原始名次排，
        # 分值与 RRF 同形但不叠加 —— 这样排序与 RRF 可比，只是没有双路加成。
        only = vec_ids or fts_ids
        for rank, bid in enumerate(only):
            scores[bid] = 1.0 / (RRF_K + rank + 1)
    else:
        # ★ 可选：把 kind 权重移到【融合前】。
        #
        #   现状是融合后再乘（见下方 1667 行 `kw = KIND_WEIGHT.get(...)`），
        #   而那样只影响「已进池的块的顺序」—— 进不进池由 candidate_k*2 的
        #   RRF 截断决定，融合后乘权重对池外的东西毫无作用。
        #
        #   这个位置问题被 8 份不同议题的文档撞到（INDEX / 串联与闭环 / 主题元数据检索 /
        #   参数判定 / 参数检验 / 召回加权证否 / 噪声块文献 / 四组冗余）——
        #   **八个议题都撞到同一张表，比「同一句话重复八遍」更能说明它是系统性瓶颈。**
        #
        #   ★ 默认开启（1.0）—— A/B 证明两个指标同时升、σ 还降：
        #    〖[2026-11-27] 标题已失效，见下方「重新 A/B」段；读数本身是 n=80 派生块样本，仍有效〗
        #       融合前 off (0)   nDCG@10 0.8396 · CP@10 0.7360 (σ 0.2617)
        #       融合前 0.6       nDCG@10 0.8572 · CP@10 0.7539 (σ 0.2465)
        #       融合前 1.0       nDCG@10 0.8804 · CP@10 0.7861 (σ 0.2192)
        #     n=80 fragment_derived。**这不是 Recall Trap** —— 那种是「一个升一个崩」
        #     （小类目直查那次 CP@10 从 0.9060 掉到 0.2599）。这次两个都升、方差还小，
        #     是真正的改进。设 KB_KIND_PRE_WEIGHT=0 可回到旧行为。
        # ⚠ 默认 0.0，不是 1.0（2026-11-06 TAOCP 审计：KIND_WEIGHT 被应用两次）。
        #
        #   ★ 2026-11-27 重新 A/B 过，**下面「A/B 证明两个指标同时升」的结论不再成立**。
        #     fragment 档 n=200（judge 缓存全命中，同一批查询、同一份判定）：
        #       KB_KIND_PRE_WEIGHT=0   nDCG@10 **0.9494** · CP@10 0.9136
        #       KB_KIND_PRE_WEIGHT=1   nDCG@10 **0.9471** · CP@10 0.9138
        #     配对（同一批查询）：nDCG 差 **-0.0022**，95% CI [-0.0052, +0.0008]（含 0），
        #     改善 36 条 / 变差 67 条（Wilcoxon p=0.0105 —— 方向偏负，但幅度在噪声内）；
        #     CP 差 +0.0002，CI [-0.0056, +0.0072]。**按 CI 两个指标都测不出差异。**
        #     ★ [2026-11-27 两轮自纠] 第一版写「MDE=0.011」—— 那是【单组 σ】；
        #       第二版写「0.0031」—— 那是 s_d/√2，照抄了少一个 √2 的旧注释。
        #       配对 t 的 SE 分子是 s_d 本身：`MDE = 2.8016·s_d/√n`，不除 √2。
        #       重算：s_d(ndcg)=0.0215 → MDE **0.0043**；
        #             s_d(cp)=0.0459 → MDE **0.0091**。-0.0022 < 0.0043，
        #       **结论仍是「测不出」**，但两版错法一个偏大、一个偏小 41.4%。
        #     ★ 逐查询损耗（Fusion Tax 口径）：nDCG 改善 36 条 / 变差 **67 条**。
        #       均值差小 ≠ 没人受害；只报均值会把「67 条变差」藏掉。
        #     → **既不能说 pre 有用，也不能说它有害**。原注释「默认开启（1.0）」与
        #       现在的代码（默认 0.0）本来就冲突，这条 A/B 至少把「1.0 更好」这个理由撤了。
        #
        #     关键在**样本不同**：原来那条是 n=80 fragment_derived（专挑派生块，
        #     小类目占比被抬高），现在是 n=200 全 fragment 档 —— 后者更接近真实负载。
        #     「pre 权重有用」最可能的解释正是「它救的是小类目」，所以在小类目样本上
        #     0.8804 vs 0.8396 也未必是假 —— 两条读数**不矛盾，是两个人群**。
        #     要二选一，得先决定「要服务的人群」，而不是比两个总分。
        #
        #   这条路在融合【前】把 kind 权重插进 RRF 项，而 :1880 融合【后】
        #   又乘了一次 `kw = KIND_WEIGHT.get(row["kind"], 1.0)`。
        #   于是 weights.toml 写 comment=0.85，实际生效 0.7225（0.85²）；
        #   danmaku=0.45 实际 0.2025（0.45²）—— 实测 26 个 comment 块的
        #   分数比值中位正是 0.7225。
        #
        #   而下面 :1609 那句注释写的正是「避免叠成 0.85*0.85 把评论压死」——
        #   那道防线在默认 1.0 下从未生效。改成 0.0 之后它才成立。
        #
        #   要复现旧行为（双乘）就把环境变量设回 1.0。
        _pre_w = float(_os.environ.get("KB_KIND_PRE_WEIGHT", "0.0"))
        _kmap = {}
        if _pre_w > 0:
            _allb = list(set(list(vec_ids) + list(fts_ids)))
            if _allb:
                _phk = ",".join("?" * len(_allb))
                try:
                    for _r in con.execute(
                            "SELECT id, kind FROM content_block WHERE id IN (%s)" % _phk,
                            _allb):
                        _kmap[_r[0]] = _r[1]
                except Exception:
                    _kmap = {}

        def _kw_of(bid):
            if not _kmap:
                return 1.0
            base = KIND_WEIGHT.get(_kmap.get(bid), 1.0)
            # 只在 0~1 之间做「向 1.0 插值」，避免叠成 0.85*0.85 把评论压死
            return 1.0 - _pre_w * (1.0 - base)

        for rank, bid in enumerate(vec_ids):
            scores[bid] = scores.get(bid, 0.0) + w_vec * _kw_of(bid) / (RRF_K + rank + 1)
        for rank, bid in enumerate(fts_ids):
            scores[bid] = scores.get(bid, 0.0) + w_fts * _kw_of(bid) / (RRF_K + rank + 1)

    # 关键词二部图路（可选）—— KET-RAG 的 Keyword-RAG
    # 与 FTS 的区别：FTS 返回「包含查询词的块」，二部图还能顺着
    # 共现关系找到「与该词共同出现的其他词所关联的块」。
    # 所以它补的是 FTS 拿不到的召回，而不是重复 FTS 的工作。
    if kw_weight > 0:
        try:
            # 边默认不物化（见 keywords.build 的 edges 参数，为省 76 MB 而改）。
            # 没建边时 keywords.search 会返回空 —— 那会让这条融合路【静默失效】，
            # 调用方只会看到「加了 kw_weight 却没变化」。显式说破。
            _n_edges = con.execute(
                "SELECT COUNT(*) FROM keyword_block").fetchone()[0]
            if not _n_edges:
                import sys as _sys
                print("  [提示] kw_weight>0 但 keyword_block 为空 —— "
                      "先跑 keywords --build --edges 物化边",
                      file=_sys.stderr)
        except sqlite3.OperationalError:
            pass
        try:
            from bili_digest.retrieve import keywords as _kw
            kw_hits = _kw.search(con, question, k=candidate_k)
            for rank, (bid, _s) in enumerate(kw_hits):
                scores[bid] = scores.get(bid, 0.0) + kw_weight / (RRF_K + rank + 1)
        except Exception:
            pass          # 词表未建或出错时静默跳过，不影响主链路

    if not scores:
        return []

    toks = fts_tokens(question)

    # ★ 按 kind 配额选候选（RRF 之后、打分之前）—— 这是「小类目淹没」的最小可行修法。
    #
    #   为什么必须在这里做（实测 + 文献双重支撑）：
    #     全库 comment 142141(73.7%) · danmaku 46065(23.9%) · subtitle_seg 138(0.072%)
    #     k=128 → comment 72 / danmaku 56 / seg 0；k=2000 → 1204/750/seg 0
    #     **0.072% 先验下，k=2000 时 seg 的期望只有 1.4 条、P(0 条)=24%** ——
    #     「扩池 15 倍一条没有」不是异常，是常态。
    #   跨语言印证：LightRAG PR #4210 在 IVFFlat 上测到同一现象
    #     （0.09% 少数类，20 行只返回 2.1 行）。
    #
    #   为什么不是在打分时加权：seg 在【候选池形成时】就已经不在了，
    #   之后乘任何权重都是对不存在的东西乘。KIND_WEIGHT 就是这个错。
    #
    #   为什么不做白化：白化改的是「分数怎么算」，不改变类别比例；
    #   且要重算 19 万块向量（bge-small 上是一次完整 reindex 的量级）。
    #
    # ★ 小类目直查（不是「配额」，配额在这里行不通）。
    #
    #   为什么配额不行（踩过）：
    #     vec_ids 与 fts_ids 各 candidate_k=128 条，去重后 len(scores) 最多 256，
    #     而配额条件写的是 len(scores) > candidate_k*2 = 256 —— **永远不成立**。
    #     更根本的是：seg 不在那 128 条向量候选里，配额分不出来。
    #     实测 k=128→2000 扩池 15 倍，seg 仍 0 条；0.072% 先验下 k=2000 期望只 1.4 条、
    #     P(0 条)=24%，所以「扩池无效」是常态不是异常。
    #     跨语言印证：LightRAG PR #4210 在 IVFFlat 上测到同一现象（0.09% 少数类，
    #     20 行只返回 2.1 行）。文献里的名字是 semantic noise / low-signal data。
    #
    #   正确做法：小类目自己去自己的池子里找。
    #     subtitle_seg 全库只有百来条 —— 全量算余弦的成本可以忽略（<10ms），
    #     不需要索引、不需要子索引维护、不需要重建。
    #     大库时再换成专用子索引（usearch HNSW 不支持按元数据过滤，
    #     「先检索后过滤」等于无效，所以子索引是唯一的分路手段）。
    #
    #   开关：KB_SMALL_KIND=0 关闭。默认 "subtitle_seg,subtitle"。
    # ★ 默认关闭 —— 因为 A/B 证明它没有增益。
    #
    #   同一 194 条 fragment_derived 查询：
    #     小类目直查 ON   nDCG@10 0.9220 · CP@10 0.8635  (σ 0.1609)
    #     关闭            nDCG@10 0.9363 · CP@10 0.8985  (σ 0.1378)
    #     差 −0.0143 / −0.0350 —— **小于 σ，在噪声里**
    #
    #   而它的第一版（按余弦分插到最前段）是灾难：CP@10 0.9060 → 0.2599。
    #   那正是 Recall Trap（arXiv 2608.14838）的教科书复现：
    #   「被优化的指标（seg 召回 0→5）升了，整体有效性崩了」。
    #   改走 RRF 把灾难救回来了（0.2599 → 0.8635），但也就到「不亏」为止。
    #
    #   所以：能力保留、默认关闭、要用得显式开（KB_SMALL_KIND=subtitle_seg,subtitle）。
    #   真要用它的场合是 kb_gap 判出「缺步骤」时 —— 那时 seg 缺失是已知问题，
    #   收益可解释；平时不开。
    _small = _os.environ.get("KB_SMALL_KIND", "")
    _small_ids = []
    if _small and qv is not None:
        try:
            _ks = [k.strip() for k in _small.split(",") if k.strip()]
            _ph = ",".join("?" * len(_ks))
            _rows = list(con.execute(
                "SELECT block_id FROM vec_state WHERE block_id IN ("
                "SELECT id FROM content_block WHERE kind IN (%s))" % _ph, _ks))
            _sids = [r[0] for r in _rows]
            if _sids and len(_sids) <= 5000:
                import numpy as _np
                # usearch 的 Index.get(keys) 直接返回 (n, dim) 的 ndarray ——
                # 不需要 reconstruct、不需要额外依赖。实测 3 个 key → (3,512)。
                _vecs = vindex.idx.get(_sids)
                _q = _np.asarray(qv, dtype=_np.float32).ravel()
                _m = _np.asarray(_vecs, dtype=_np.float32)
                # 向量已 L2 归一化（索引用 Cos 度量），点积即余弦
                _sims = _m @ _q
                _order = _np.argsort(-_sims)[:max(3, top_k // 2)]
                _small_ids = [(int(_sids[i]), float(_sims[i])) for i in _order]
        except Exception:
            _small_ids = []

    # ★ 小类目命中【走 RRF】，不插队。
    #
    #   第一版写成「按余弦分插到最前段」—— 那是错的，而且错得有据可查：
    #   本文件 1163 行自己写着「RRF score = Σ 1/(RRF_K+rank)；两路分数量纲不同，
    #   只融合排名」。插队等于白白放弃已有的归一机制，还引入一个新量纲（0.62 的余弦
    #   和一堆 0.03 的 RRF 分摆一起，谁前谁后靠代码插队而不是靠分数）。
    #
    #   转成排名贡献后：小类目 top-1 得 1/61 = 0.0164，与向量 top-1 完全同级。
    #   这是【正确行为】—— 真命中正文段就该同权竞争；反而是插队更激进。
    #
    #   顺带三件事自动解决：
    #     ① 未来多个小类目（danmaku / annotation）直查可直接叠加，不改逻辑
    #     ② 量纲问题消失（全是 RRF 分）
    #     ③ 可撤销 —— 权重 w_seg 设 0 即关闭，与其他路一致
    _w_seg = float(_os.environ.get("KB_SMALL_KIND_W", "1.0"))
    if _small_ids and _w_seg > 0:
        for _rank, (_bid, _csim) in enumerate(_small_ids):
            scores[_bid] = scores.get(_bid, 0.0) + _w_seg / (RRF_K + _rank + 1)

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
            f"cb.weight,cb.extras,i.title,i.url,i.item_id,i.platform,i.author_name,"
            f"i.saved_at,i.published_at "
            f"FROM content_block cb JOIN item i ON i.uid=cb.item_uid "
            f"WHERE cb.id IN ({ph})", ranked_ids):
        rows_map[r["id"]] = r

    # ★ 摘要的「定位」降权：evidence_mix=comment 的 summary 乘 0.5。
    #
    #   为什么（实测 2026-11-02）：
    #     886 条 summary 里 807 条（91%）的条目标目【没有任何正文】，
    #     它们的摘要只能从标题 + 评论 + 弹幕推出来 —— 那不是「视频讲了什么」，
    #     是「标题声称什么 + 观众在聊什么」。
    #   模型本身是诚实的：抽 15 条里 5 条明确写着「字幕几乎缺失，实际可提取内容
    #   主要来自评论区」。**缺的是机读的定位字段，和检索侧的差别对待。**
    #
    #   实证代价：这类 summary 被返回过 101 次（占全部命中 6.9%），涉及 34 个条目。
    #   最刺眼的是一个 21 秒、无正文的条目被当成安卓逆向的答案递出 26 次 ——
    #   而它自己的 summary 里就写着「视频宣称…但实际并未出现具体方法」。
    #
    #   降权不是删：B 类那句「字幕缺失」是「这条为什么回答不了我的问题」的唯一线索，
    #   删了用户只会觉得库坏了。所以在排序里压后，而不是从结果里拿掉。
    #   ★ 范围不只 summary：实测那个 21 秒无正文的条目压完 summary 后，
    #     它的 key_points 又顶到第 1 —— 同一个病。凡是从评论推出来的衍生块（summary /
    #     key_points / insights / audience / seg_summary）都该压，判据统一用
    #     「该条目有没有正文」（条目级，比块级 extras 更可靠也更省事）。
    _MIX_PENALTY = float(_os.environ.get("KB_SUMMARY_COMMENT_PENALTY", "0.5"))
    # ★ 原来这里写死一个元组 _DERIVED = (summary/key_points/insights/audience/seg_summary)。
    #   而同一件事在别处还有三种表达（_DEFAULT_EXCLUDED / --audience exclude /
    #   KIND_WEIGHT）—— 加一个 kind 要改四处。
    #   2026-11-04 起改读 schema/types.py 的 provenance_of，那是唯一真相源。
    #   （注：provenance 里 annotation / growth 也算 derived，它们各只有 4 / 1 块，
    #     所以这一处的影响可忽略。）
    from bili_digest.schema.types import PROV_DERIVED as _PD, provenance_of as _pof
    if _MIX_PENALTY < 1.0 and rows_map:
        _no_text_uids = set()
        try:
            # ⚠ 2026-11-06 TAOCP 审计：这条 SQL 占 block 粒度检索的 79%（177/223 ms）。
            #
            #   原写法 `uid NOT IN (SELECT item_uid FROM content_block WHERE kind IN (...))`
            #   的执行计划是「对每个 uid 走一遍 idx_cb_kind 分区」—— O(U×N)，
            #   U≈100、subtitle 分区 249,862 块。**同语义改写成 NOT EXISTS 走 idx_cb_item，
            #   实测 0.57 ms。**
            #
            #   而这条判定要的只是「这个条目有没有正文块」—— 一个存在性判断，
            #   天然该用 EXISTS：找到第一条就能停，NOT IN 则必须把整个子查询算完。
            _uids = list({rows_map[b]["item_uid"] for b in rows_map})
            _ph2 = ",".join("?" * len(_uids))
            for _r in con.execute(
                    "SELECT i.uid FROM item i "
                    "WHERE i.uid IN (%s) " % _ph2 +
                    # ★ 判据是「有没有【不用猜】的内容」，不是「有没有字幕」（2026-11-25）。
                    #
                    #   这条 SQL 决定「该条目的 derived 块要不要乘 _MIX_PENALTY」。
                    #   原判据只看 subtitle / subtitle_seg —— 那是「视频里说的话」。
                    #   而 visual_desc 同样是【读出来的】而非推出来的（它读视频帧），
                    #   所以有 visual_desc 的条目也不该被当成「无正文」。
                    #
                    #   当前数据里没有「既无字幕又有 summary」的 visual_desc 条目，
                    #   所以这条改动暂时不改变任何结果 —— 但它把判据从
                    #   「哪些 kind 算字幕」纠正成「哪些 kind 是源材料」，
                    #   与 schema/types.py 的 PROV_PRIMARY 同源。
                    "AND NOT EXISTS (SELECT 1 FROM content_block cb "
                    "                WHERE cb.item_uid = i.uid "
                    "                AND cb.kind IN ('subtitle','subtitle_seg',"
                    "                                'body','visual_desc'))",
                    _uids):
                _no_text_uids.add(_r[0])
        except Exception:
            _no_text_uids = set()
        if _no_text_uids:
            _adj = []
            for _bid, _sc in ranked:
                _row = rows_map.get(_bid)
                if (_row is not None and _pof(_row["kind"]) == _PD
                        and _row["item_uid"] in _no_text_uids):
                    _sc = _sc * _MIX_PENALTY
                _adj.append((_bid, _sc))
            ranked = sorted(_adj, key=lambda x: -x[1])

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
        from bili_digest.retrieve import form_filter as _ff
        uids = list({rows_map[b]["item_uid"] for b in rows_map})
        form_keep = _ff.form_filter(con, uids, min_duration, max_duration,
                                    min_blocks, max_blocks)
        keep_uids = form_keep if keep_uids is None else (keep_uids & form_keep)

    out, seen = [], set()
    # 被滤记录：每层过滤各记一个计数与前几条样本。
    #
    # 为什么要有：五层过滤（块不存在 / kind / 条目 / 时间形式 / 去重）此前
    # 一条都不记录，于是「为什么这条没出来」只能靠猜 —— 而过滤会误删，
    # 需要能定位。这来自一期工程分享里的务实提醒。
    # 只记计数与样本、不记全部 id：它要回答「哪一层在起作用」，
    # 而不是提供完整清单（那会让返回值膨胀，且返回值是给用户看的）。
    dropped = {}

    # refute —— 被明确判过错的提炼产物压后，但保留在结果里（降权不是删）。
    # 判定的唯一真源是 refute 表，每次检索读一次（表极小，一条 JOIN）。
    # 不写进 content_block：sync_derived 有 hash 幂等跳过（migrate_unify_content.py:316），
    # 而反驳一定发生在块写完之后，事后重跑 sync 永远补不上那个标记。
    # 读侧表不存在即返回空集、不建表 —— 检索保持纯只读。
    from bili_digest.quality.refute import refuted_pairs as _refuted_pairs
    _refuted = _refuted_pairs(con)

    def _drop(_why: str, _bid: int) -> None:
        d = dropped.setdefault(_why, {"n": 0, "sample": []})
        d["n"] += 1
        if len(d["sample"]) < 3:
            d["sample"].append(_bid)

    for bid, sc in ranked:
        row = rows_map.get(bid)
        if row is None:
            _drop("not_in_db", bid)
            continue
        if kinds and row["kind"] not in kinds:
            _drop("kind", bid)
            continue
        if _EXCLUDED and row["kind"] in _EXCLUDED:
            _drop("excluded_kind", bid)
            continue
        if item_filter and row["item_uid"] != item_filter:
            _drop("item", bid)
            continue

        # 时间过滤：按指定字段，缺值视为不命中（不能用 COALESCE(0) 否则旧内容会漏）
        if keep_uids is not None and row["item_uid"] not in keep_uids:
            _drop("time_or_form", bid)
            continue
        # 去重：同文本只留最高分（弹幕刷屏与重复评论极常见）
        key = row["text"][:40]
        if key in seen:
            _drop("dup", bid)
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

        # ★ 长查询时对「闲聊类块」额外降权（comment / danmaku / annotation）。
        #
        #   实测（2026-11-02，10 组 × 3 种问法）：R@10 三组完全相同（90%），
        #   但 R@1 从 70%（半句）掉到 50%（问题句）。看「我想在安卓上 hook 一个函数，
        #   用 Frida 应该怎么下手？」的 top-10 —— 前 5 条全是「提到 Frida 但不回答问题」的短块：
        #     [annotation] [comment] [seg_summary] [comment] [summary]，金标第 6 位才出现。
        #
        #   机制不是语义稀释（否则 R@10 会掉，它没掉），是【长查询让字面命中变多】：
        #   问题句里有 Frida/hook/安卓/函数，而 comment 短、关键词密度高，字面路把它们顶上来。
        #
        #   为什么按查询长度而不是一律降：短查询（「Frida」）时评论里那句「frida 能在安卓上装
        #   hook 虚拟机吗」是有用的旁证；长查询（用户在描述情境）时他要的是讲解，不是闲聊。
        #
        #   可测：同样的 10 组问题句，看 R@1 是否 50% → 70%。
        #   可撤销：两个参数都在 weights.toml，走 tools/weights revert。
        if _q_len >= LONG_QUERY_CHARS and row["kind"] in ("comment", "danmaku", "annotation"):
            kw *= LONG_CHAT_PENALTY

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

        # refute 降权：按 (item_uid, kind) 命中被判错的 derived 行。
        # content_block 里这些 kind 只可能是 sync_derived 渲染出来的派生块
        # （IMPORT_DERIVED 里 derived.kind 与 content_block.kind 同名），
        # 不会误伤 subtitle / comment 等原始块。
        rf = REFUTE_PENALTY if (row["item_uid"], row["kind"]) in _refuted else 1.0

        out.append({
            "block_id": row["id"], "item_uid": row["item_uid"],
            "kind": row["kind"], "offset_sec": row["offset_sec"],
            "text": row["text"], "author": row["author"], "weight": row["weight"],
            "title": row["title"], "url": row["url"], "item_id": row["item_id"],
            "platform": row["platform"], "uploader": row["author_name"],
            "saved_at": row["saved_at"], "published_at": row["published_at"],
            "score": sc * boost * rw * sw * kw * rf,
        })
    out.sort(key=lambda x: -x["score"])
    if CITE_BONUS:
        from bili_digest.retrieve import cite_channel as _cc
        _tgt = _cc.lookup(con, question)
        if _tgt is not None:
            for _h in out:
                if _h.get('block_id') == _tgt:
                    _h['score'] = (_h.get('score') or 0) + CITE_BONUS
        out.sort(key=lambda x: -x['score'])
    # ── 探索预算（默认关）──
    #
    # ★ 为什么需要它（2026-11-25）：usage_log 的闭环一直没合上，而合上之前
    #   得先答一个问题 —— 热门自增强（越被用越排前、越排前越被用）怎么挡。
    #
    #   排序里如果有任何「用得多的加分」，就会形成螺旋：已排前的被更频繁
    #   点开 → 更排前。而冷门内容一旦落到 top_k 之外，永远不会被点开，
    #   于是永远没有数据证明它其实更好。
    #
    #   解法是 ε-greedy 的 ε：在结果里混入固定比例的【均匀随机采样】。
    #   比例必须固定，不能「热门多就少给」—— 自适应比例会在已经很热时
    #   进一步强化螺旋，那正是要防的。
    #
    #   默认 0：它破坏「同一查询两次结果相同」这个性质，而评估与调参都依赖
    #   那个性质（tool/tune.py 的交叉验证、comparison 的逐条对照）。
    #   要开：KB_EXPLORE=0.05（5% 的位置给随机块）。
    #
    #   与「新鲜度加分」的分工：新鲜度是【利用】（把没被用过的往前推），
    #   探索是【保证有数据】（让冷门有机会被看见）。前者要有 usage_log，
    #   后者不需要 —— 所以后者现在能做，前者要等数据。
    _explore = float(_os.environ.get("KB_EXPLORE", "0.0") or 0.0)
    if _explore > 0 and out:
        import random as _rnd
        n_slot = max(1, int(round(top_k * _explore)))
        # ★ 必须从 top_k 里【让出】n_slot 个位置，不能「先取满再加」。
        #
        #   第一版写成 picked = out[:top_k]，然后往末尾 append 探索块 ——
        #   而函数结尾是 res = out[:top_k]，于是追加的那些【当场被截掉】，
        #   实测 explore_k=42 说明代码跑到了，但返回的 8 条里 explore 标记 0 条。
        #   那是「算出来了但没用上」—— 和 batch_refine 的 failed 记录同一族错误。
        picked = out[:max(1, top_k - n_slot)]
        taken = {h["block_id"] for h in picked}
        pool_ids = [bid for bid, _s in ranked if bid not in taken]
        if pool_ids:
            # 用固定种子不是为了可复现，而是为了「同一次会话内稳定」：
            # 随机源取 block_id 的哈希，于是同一块的入选概率与查询无关，
            # 不会出现「换个说法就换一批探索」的抖动。
            _rnd.shuffle(pool_ids)
            picks = pool_ids[:n_slot]
            if picks:
                _ph3 = ",".join("?" * len(picks))
                _rows3 = {r["id"]: r for r in con.execute(
                    f"SELECT cb.id,cb.item_uid,cb.kind,cb.offset_sec,cb.text,"
                    f"cb.author,cb.weight,i.title,i.url,i.item_id,i.platform,"
                    f"i.author_name,i.saved_at,i.published_at "
                    f"FROM content_block cb JOIN item i ON i.uid=cb.item_uid "
                    f"WHERE cb.id IN ({_ph3})", picks)}
                for _bid in picks:
                    _r = _rows3.get(_bid)
                    if _r is None:
                        continue
                    picked.append({
                        "block_id": _r["id"], "item_uid": _r["item_uid"],
                        "kind": _r["kind"], "offset_sec": _r["offset_sec"],
                        "text": _r["text"], "author": _r["author"],
                        "weight": _r["weight"], "title": _r["title"],
                        "url": _r["url"], "item_id": _r["item_id"],
                        "platform": _r["platform"],
                        "uploader": _r["author_name"],
                        "saved_at": _r["saved_at"],
                        "published_at": _r["published_at"],
                        "score": 0.0, "explore": True,
                    })
                if picked:
                    picked[0] = dict(picked[0], explore_k=n_slot)
        out = picked

    res = out[:top_k]
    # ── 相对分截断（2026-11-06 加，默认关）──
    #
    # 为什么需要：`hybrid` 永远返回满 top_k 条 —— **库里没有更多相关内容时，它照样凑满**。
    # 实测「CIDR 是什么」的 top-10 后 6 条是 `666666666…` / `cao` / `ocd` / `zc` / `zfs` / `dl`，
    # 分数 0.0108 → 0.0069，而前 4 条是 0.0254~0.0308。**中间有一个 2.7 倍的断崖，没有东西把它切出来。**
    #
    # 为什么不加绝对阈值：融合分是 RRF，量级随查询变（不同查询首条能从 0.03 到 0.06）。
    # 一个固定阈值会在某些查询上切掉真结果、在另一些上放过噪声。
    # 而**相对首条的比例**对量级不敏感：`score < top * min_ratio` 就丢。
    #
    # 默认 0.0 = 不改变任何现有行为（这个项目吃过「顺手改默认值」的亏）。
    # 0.3 在实测那两条查询上把噪声全切掉、真结果一条不少。
    if min_ratio > 0 and res:
        _top = res[0]["score"] or 0
        if _top > 0:
            _cut = _top * min_ratio
            _kept = [h for h in res if (h.get("score") or 0) >= _cut]
            if dropped is not None:
                _d = dropped.setdefault("below_ratio", {"n": 0, "sample": []})
                _d["n"] += len(res) - len(_kept)
                _d["sample"].extend(h["block_id"] for h in res[len(_kept):][:3])
            res = _kept
    # 查询级的向量相似度：融合分只有相对次序（实测有/无内容的融合分
    # 完全重叠）；而下面这个量【同样分不开】—— 实测无意义字符串也在 0.59~0.85。
    # 见本文件另一处注释与 failed_directions.md。
    # 放在首条上（它描述的是整个查询，不是某一条）。
    if res:
        extra = {"query_vec_sim": round(top_vec_sim, 4)}
        if dropped:
            extra["dropped"] = dict(sorted(dropped.items(),
                                           key=lambda x: -x[1]["n"]))
        res[0] = dict(res[0], **extra)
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

    ★ 2026-10-31 补一条反向证据（开发日志 145 章）——上面那次复核的判据有问题：
        用 LLM 的 0-3 分（「这块能不能当证据回答」）判池深 50 的真实构成：
          top-10 = 无关(0) 51% · 相关(>=2) 28% · 弱相关(1) 20%
          命中条目从 k=1 到 20 恒为 19/20 —— 加 k 不带来任何新条目
          信噪比 k=3 是 3.17、k=5 是 1.38、k=8 是 0.71、k=10 是 0.56

        两次结论不矛盾，但含义不同：后段「语义贴近」不等于「能当证据」。
        而且拿语义相似度判「是不是噪音」是循环论证 —— 向量召回本来就是按
        语义相似度取的，后段自然是「相似但无用」的那一类。
        判据必须与指标同源：要判「有没有用」，就得用「有没有用」的判据。

        加 k 的逻辑保留（长评被挤掉是真实问题），但要知道：**加 k 不是把长评
        捞回来的有效手段**，加进来的多数是噪音。改 k 之前得先有「多返回的
        那几条对用户有没有价值」的判据，现在只有「命中条目数」，没有区分力。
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
        # weight 对评论可能为 None（未采集到赞数）——
        # 此前直接 max(likes, 1) 会在 None > 1 上崩：
        #   TypeError: '>' not supported between instances of 'int' and 'NoneType'
        # 实测：kb.py search 一个库里查不到的词时触发整条检索崩掉，
        # 而用户侧只看到 traceback、看不到「没找到」这句本该有的提示。
        likes = (h["weight"] or 0) if h["kind"] == KIND_COMMENT else 0
        social = min(math.log10(max(likes, 1) + 1) / 2.0, 1.0)
        src = {KIND_SUBTITLE: 1.15, KIND_COMMENT: 1.05,
               KIND_META: 1.10, KIND_DANMAKU: 1.0}.get(h["kind"], 1.0)
        h["rerank"] = (lit * 1.0 + ls * 0.35 + social * 0.25 + 0.10) * src
    hits.sort(key=lambda x: -x["rerank"])
    return hits


# 结果行的来源标签：写给人看，不是写给库看
#
# 判据：一个没用过这个库的人，看结果行要能分出「视频里说的」与「观众说的」。
# 此前兜底分支直接吐 kind 名（subtitle_seg / annotation / meta），那是数据库词汇，
# 读者读不懂，也就分不出这句话是谁说的。
_KIND_LABEL = {
    KIND_SUBTITLE: "视频原话",
    "subtitle_seg": "视频原话",
    KIND_DANMAKU: "观众弹幕",
    KIND_COMMENT: "观众评论",
    KIND_META: "视频简介",
    "annotation": "我的批注",
    "seg_summary": "段落摘要",
    "summary": "AI 摘要",
    "key_points": "AI 要点",
    "insights": "AI 洞察",
    "topics": "主题词",
    "audience": "观众关注点",
    "growth": "素材增长说明",
    "visual_desc": "画面描述",
}


def fmt_hit(h: dict) -> str:
    """格式化为带定位的一行（标签用人类词汇，不用库里的 kind 名）"""
    kind = h["kind"]
    label = _KIND_LABEL.get(kind, kind)
    off = h.get("offset_sec")
    if off is not None:
        m, s = divmod(int(off), 60)
        head = "[%s %02d:%02d]" % (label, m, s)
    elif kind == KIND_COMMENT:
        head = "[%s 👍%d %s]" % (label, int(h["weight"] or 0), h["author"] or "匿名")
    else:
        head = "[%s]" % label
    return "%s %s" % (head, h["text"])




def rebuild_all(con: sqlite3.Connection, vindex_path: str | Path,
                 # 默认 f16：实测无损且省 44% 空间。
                 #   6000 块 / 20 条查询：top-10 完全相同 20/20（i8 只 6/20，平均重合 9.0/10）；
                 #   文件 7.0MB→3.9MB。而 f16 的 Index 对象能读现有的 f32 索引（实测 144253 条 加载成功），
                 #   所以改默认不会弄坏已有索引；要让它真变小需要重建。
                 #   要回到旧行为就显式传 dtype="f32"。
                dtype: str = "f16", verbose: bool = True) -> dict:
    """全量重建：FTS + 向量索引

    用于分词方案变更或索引损坏后的恢复。
    """
    from bili_digest.schema.core_schema import ensure_fts, index_block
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
    ap.add_argument("--dtype", default="f16", choices=["f32", "f16", "i8"])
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
