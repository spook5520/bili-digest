#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
seg_boundary —— 按语义边界切字幕段（替代按时间窗口）

为什么要重做（前一版的两个错误）：
  错误 1：按固定时间窗口（30s）切
    30 秒可能跨越话题转换，切出来的段落不是一个语义单元
    真正该切的位置是「讲话人换气/话题转换处」，标志是时间停顿或语义突变

  错误 2：段落块与原始细块「并存」
    实测后果（同口径 A/B）：
      literal  85.7% → 78.5%  (-7.2pt)
      partial  80.1% → 72.9%  (-7.2pt)
      semantic 71.4% → 77.6%  (+6.2pt)
    并存让语料从 936 涨到 1329（+42%），干扰翻倍，字面档净受损。
    正确做法是「替代」：段落块参与检索，细块只保留用于时间定位。

本版的切分规则（三重边界）：
  ① 时间停顿  相邻字幕间隔 > pause（默认 1.5s）→ 切
  ② 语义突变  相邻块余弦距离 > semantic_jump（默认 0.25）→ 切
  ③ 长度约束  段长超过 max_chars（默认 400）强制切；低于 min_chars 与前段合并

  停顿是主信号（B站 AI 字幕无标点，停顿是唯一的显式边界），
  语义突变是补充（处理连续语流中的话题漂移）。

★ 外部对照（2026-10 读 Beyond Chunk-Then-Embed, arXiv 2602.16974）
    那篇统一评估了各切分策略，主结论是「最优策略依任务而定」：
      · in-corpus（跨文档找相关内容）→ 【结构式】方法最好（段落 / 固定大小），
        而 LLM 引导的方法没有优势，成本却高出许多
        （原文原话是 "paragraph-based segmentation achieves comparable
          effectiveness at a fraction of the cost"，只给定性、没有倍数。
          2026-10 逐句核对全文后确认：此处原先写的「约 2000 倍」在原文里
          找不到出处，已删 —— 保留无出处的数字比不写更糟，因为它会被
          后续判断当成依据引用）
      · in-document（长文档内定位）→ LLM 引导的 LumberChunker 最好（+10~30%）
      · chunk size 与 in-corpus 效果只是【弱相关】（r=0.08~0.18），
        与 in-document 中等相关（r=0.41~0.57）
    本项目是 in-corpus —— 但【不能照搬「用段落切」】：那篇的「文档」有段落
    结构（论文/新闻），而这里的「文档」是 B站 AI 字幕流，没有标点也没有段落。
    所以①时间停顿就是这个场景下的「结构式信号」，是必需的替代而非可选。
    而③的两条长度约束按那条弱相关结论看，不必过分调参 —— 这一点与注释里
    「min_chars 定小会切成碎片、定大会并回一坨」的实测并不矛盾：
    避开两个极端即可，中间地带本就不敏感。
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

from bili_digest.schema.core_schema import block_hash, connect, now_sec  # noqa: E402
from bili_digest.paths import DB, VEC, EMBED_MODEL  # noqa: E402

DEFAULT_PAUSE = 1.5          # 秒（_adapt_pause 会按实际间隔中位数的 1.8 倍上浮）

# 相邻行余弦距离超过它 → 判为语义跳变，切段。
#
# ★ 0.25 这个值没有严格出处，而两次实测给的是两条不同曲线（2026-11-06）：
#
#   取随机 20 条字幕序列、每序列 60 行（n=1,073 对，bge-small-zh-v1.5）：
#     相邻距离 中位 0.5292 · p25 0.4489 · p75 0.5973 · 精确为 0 的 1.4%
#     阈值 0.15/0.20/0.25/0.30/0.40 触发率 98.0/97.6/96.9/93.3/84.2%
#
#   而 TAOCP 审计报告（docs-TAOCP审计-distill.md）取「长字幕条目」样本，给的数是：
#     同一组阈值 触发率 49.8/49.2/48.3/46.5/40.5%，并称相邻行完全相同占 50.0%
#
#   **两者差一倍。** 差异来源是样本：「长字幕条目」的相邻行重复率远高于随机序列
#   （我这边精确为 0 的只有 1.4%，它那边 50%）—— 重复行距离为 0，不触发跳变，
#   于是它的触发率天然低一截。
#
#   那这告诉我们什么：0.25 在【随机序列】上触发 96.9%（几乎每行都切），
#   在【重复率高的长字幕】上触发 48.3%（一半）。**它不是「近空区间」，而是「视样本而变」。**
#
#   为什么不改：默认值之上还有 DEFAULT_MIN=40 字的合并，所以「切得太碎」会被并回去；
#   实测的最终段长分布才是判据，而那个没有随 0.25 显著变化（改它会牵动 pause 的比较优先级）。
#   留 0.25，但**不要再用「不敏感」描述它** —— 两组数据都不支持那个说法。
DEFAULT_JUMP = 0.25          # 余弦距离
DEFAULT_MIN = 40             # 段最少字数
DEFAULT_MAX = 400            # 段最多字数


def _cos_dist(a, b, na: float | None = None, nb: float | None = None) -> float:
    """1 - cosine similarity。`na`/`nb` 可传入预算好的模长。

    为什么加参数（2026-11-06 TAOCP 审计）：

      调用点是 `_cos_dist(vecs[i-1], vecs[i])` 在循环里 —— 于是 `vecs[i]` 的模长
      被算两次（本轮当 b、下轮当 a）。实测 1000 行调了 1896 次 norm = **1.90×n**。
      而向量部分占切分耗时 87%（30.4/34.8 ms），**省一半就是全库 256 秒 CPU**。

    不缓存是故意的：传进来就不要内部再猜。模长由调用方一次算好，
    **责任在哪一侧是显式的**，而不是靠 lru_cache 去猜对象身份。
    """
    import numpy as np
    if na is None:
        na = float(np.linalg.norm(a))
    if nb is None:
        nb = float(np.linalg.norm(b))
    if na < 1e-9 or nb < 1e-9:
        return 1.0
    return 1.0 - float(np.dot(a, b) / (na * nb))


def _adapt_pause(subs: list[dict], pause: float) -> float:
    """自适应停顿阈值

    实测 B站 AI 字幕的间隔中位数是 2.44s，若固定用 1.5s，
    155/199 的间隔都会触发切分 → 切出满屏 1 行小段（18~36 字），
    再被 min_chars 合并逻辑并回一大坨。等于没切。

    改用「该视频自身间隔分布的倍数」：
      阈值 = max(给定 pause, 间隔中位数 × 1.8)
    这样一个视频内部的比例关系自适应，不同语速的视频也不会失衡。
    """
    if len(subs) < 5:
        return pause
    import statistics
    gaps = []
    for i in range(1, len(subs)):
        g = (subs[i].get("offset_sec") or 0) - (subs[i - 1].get("offset_sec") or 0)
        if g > 0:
            gaps.append(g)
    if len(gaps) < 4:
        return pause
    med = statistics.median(gaps)
    return max(pause, med * 1.8)


# 每次交给 fastembed 的条数上限 —— 这是内存的唯一开关（2026-11-25 实测）。
#
#   batch=256：进程稳定在 7655 MB（系统 27.7 GB 只剩 1.4 GB，之前的多次 kill 都源于此）
#   batch=32 ：进程稳定在 2075~2083 MB，全程一条不涨
#
#   8 倍 batch 换 3.7 倍内存，接近线性 —— 因为这块内存不是"缓存"，是
#   单次前向的 attention 矩阵：batch × heads × seq² × 4 B。
#   256 × 12 × 512² × 4 = 3.2 GB，加上 FFN 中间态 256×512×1536×4 = 805 MB，
#   一层就够把机器顶到 7 GB 量级；降到 32 后同样的量除以 8。
#
#   第二轮试过更"正统"的解法：关掉 ORT 的 CPU memory arena
#   （enable_cpu_mem_arena=False，headroomlabs/headroom 与 sherpa-onnx #4142
#   都记录过这招）。**在 fastembed 0.9.0 上它不生效**：
#   传进去之后 TextEmbedding().model.session_options 仍是 None，
#   即参数没有到达 ORT 的 SessionOptions。实测曾看到一次 1703 MB，
#   那是测量假象（上一个用例的模型没被 ONNX 真正释放，RSS 被复用）。
#   真实 build() 路径下仍是 7375 MB。
#
#   ★★★ 第三轮：真正的模型是「固定开销 + 线性边际」，batch 越大越快。
#
#   前两轮都在"内存"这一侧找答案，忽略了吞吐。用递增长度实测（threads=8）：
#
#     embed(1)   = 1.006s      ← 每次调用的固定开销约 1 秒
#     embed(2)   = 1.061s
#     embed(8)   = 1.502s
#     embed(32)  = 3.291s
#     embed(128) = 10.168s
#
#   边际成本恒为 ~0.072 s/条，与 batch 无关；固定开销 ~1.0 s/次。
#   决定性对照：同样 32 条文本，
#     分 32 次 embed(1)  → 32.264s（单次 1.008s）
#     1 次 embed(32)     → 3.233s
#   差 10 倍。所以 batch 越小，固定开销摊得越薄不了。
#
#   由此推 4103 条的总耗时：
#     batch=32  → 128 次调用 × 3.3s  ≈ 7.0 分钟（内存 1304 MB）
#     batch=128 →  32 次调用 × 10.2s ≈ 5.4 分钟（内存 1533 MB）  ← 选它
#     batch=256 →  16 次调用 × 19.4s ≈ 5.2 分钟（内存 7655 MB）
#
#   128 的速度基本等于 256，内存却只有 1/5 —— 这才是内存与吞吐的帕累托点。
#   32 那个值是上一轮只盯着内存定下的，代价是 30% 的额外耗时，已纠正。
EMBED_CHUNK = 128

# ★ 截断长度 —— 真正决定内存与耗时的是它，不是 batch（2026-11-25 实测）。
#
#   字幕行的字符长度方差极大：实测 500 条里 min=2、中位=12、max=234。
#   fastembed 会把整批 pad 到批内最长，attention 又是 O(seq²)，于是
#   一条长字幕就能把整批的成本放大近 20 倍，且 ONNX 的 arena 一旦按
#   最长序列分配就不释放 —— 峰值 4248 MB 就是这么来的（分桶只能缓解批内
#   padding，救不了峰值，实测 CPU 872s 仍跑不完 500 条）。
#
#   而中位数只有 12 字符。截断到 64 对绝大多数行零损失，
#   却让 seq 从 234 级降到 64 级：(234/64)² ≈ 13 倍的 attention 减免。
#   超长行被截断后语义向量仍由前 64 token 决定 —— 对"判断这句和上句
#   是不是同一个语义段"这个用途，前 64 token 已经足够。
#
#   ★ 必须显式设（2026-11-25 查到）：该模型的 tokenizer 默认
#   truncation.max_length = 32768，等于不截断；padding 是 pad 到批内最长。
#   两者叠加，一条 234 字的字幕就能让整批按 234+ token 跑。
# ★ 单一真源在 paths.py（retrieve 侧建索引也用它），这里只做别名。
from bili_digest.paths import EMBED_MAX_TOKENS  # noqa: E402

# ONNX 线程数（2026-11-25 实测：它**不是**内存主因，保留仅为限 CPU）。
#
#   曾经认为"每个线程一套 arena 分配器，本机 9~16 核就是 9~16 份，所以 7.47 GB"。
#   实测推翻了这条：设 OMP_NUM_THREADS=4 与不设，进程都是 7655 MB，一个字节没变。
#   真正的主因是 batch 大小（见上面 EMBED_CHUNK 的实测），与线程数无关。
#
#   留着它是因为限 4 核能让出 CPU 给 MCP server 和编辑器，代价可接受。
# 实测（2026-11-25，256 条样本，batch=32）：
#   threads=4 → 0.215 s/条（5 条/秒）
#   threads=8 → 0.157 s/条（6 条/秒，快 27%）
# 8 是本机收益拐点；再往上要跟 MCP server 抢核，留余量。
EMBED_THREADS = int(_os.environ.get("KB_EMBED_THREADS", "8"))

# setdefault 而不是赋值：调用方显式传了 KB_EMBED_THREADS 时尊重它。
#
#   必须在 import onnxruntime 之前生效，所以放在模块级而不是构造 TextEmbedding 时。
#   注意它只影响线程数，**不影响内存峰值**（那由 EMBED_CHUNK 决定，见上）。
_os.environ.setdefault("OMP_NUM_THREADS", str(EMBED_THREADS))


def _apply_truncation(model) -> None:
    """把 tokenizer 的截断上限压到 EMBED_MAX_TOKENS。

    tokenizers 的 enable_truncation 是原地改配置，所以对复用的 model 只调一次即可。
    失败时静默跳过：不同版本的 tokenizer 接口可能不同，截断只是优化，
    拿不到它也不该让切段整体失败。
    """
    try:
        tk = getattr(getattr(model, "model", None), "tokenizer", None)
        if tk is not None:
            tk.enable_truncation(max_length=EMBED_MAX_TOKENS)
    except Exception:
        pass


def _embed_dedup(texts: list, model):
    """按文本去重再嵌入，然后按原顺序映射回 —— 省的是重复行那部分计算。

    为什么（2026-11-06 TAOCP 审计）：全库 249,862 个字幕块里只有 200,021 种文本，
    **19.9% 是重复行**（长字幕条目相邻行完全相同的占 50%）。
    而 `model.embed(texts)` 对每一行都算一遍 —— 重复行得到的是同一个向量。

    实测 2.05 ms/行 × 19.9% → 全库白算约 102 秒 CPU。

    只省计算，不改存储：这里的 pvecs 是给 segment_item 的临时数组，
    不落盘。所以去重后映射回原长度即可，schema 不动。
    （真要省空间得让多个 block_id 共享一个向量 —— 那要动 vec_state，不在本条范围。）

    返回 None 表示嵌入失败（调用方按「无向量」降级，行为与原来一致）。

    ★ EMBED_CHUNK：必须分批交给 fastembed（2026-11-25 实测）。
      一次把 7398 条丢进 model.embed() 会让内部中间张量失控：
      进程内存从 2.9 GB 涨到 8 GB 且仍在爬，系统 27.7 GB 只剩 2.2 GB 空闲，
      只能中途 kill —— 而那时 subtitle_seg 已被删到只剩 18 个。
      按 256 条分块后单块峰值可控，总调用次数 29 次（vs 按条目调的 975 次），
      仍然保有 30 倍以上的次数收益。
    """
    import numpy as np
    if not texts:
        return None
    uniq = {}
    for t in texts:
        if t not in uniq:
            uniq[t] = len(uniq)
    def _embed_chunked(seq):
        """按长度排序后分批 embed —— 分桶（length bucketing）。

        ★ 为什么要排序（2026-11-25 实测，这是最大的一个坑）：

          fastembed 会把**整批 pad 到批内最长那条**，而 attention 是 O(seq²)。
          字幕长度跨度极大（实测 2~234 字符），所以只要一批里混进一条长字幕，
          整批 128 条都按它的长度算 —— 一条长的拖慢一整批。

          实测同一个调用 embed(128)：
            全部是 29 字符的短句      → 10.2s
            全是同一条真实长字幕      → 57.5s
          只因为长度不同就差 5.6 倍，内容本身不参与计算。

          按长度排序后，每批内部长度相近，pad 浪费被压到最小，
          而输出顺序用索引映射还原，调用方无感知。

        内存同理：长序列的 attention 矩阵是 128 × heads × seq² × 4 B，
        seq 从 150 涨到 400 就是 7 倍 —— 这也是 4455 MB 峰值的来源。
        """
        order = sorted(range(len(seq)), key=lambda i: len(seq[i]))
        out = [None] * len(seq)
        for i in range(0, len(order), EMBED_CHUNK):
            idx = order[i:i + EMBED_CHUNK]
            vecs = list(model.embed([seq[j] for j in idx]))
            for j, v in zip(idx, vecs):
                out[j] = v
        return np.array(out, dtype=np.float32)

    if len(uniq) == len(texts):
        try:
            return _embed_chunked(texts)
        except Exception:
            return None
    try:
        keys = list(uniq.keys())
        uv = _embed_chunked(keys)
    except Exception:
        return None
    return uv[[uniq[t] for t in texts]]


def segment_item(subs: list[dict], vecs=None, pause: float = DEFAULT_PAUSE,
                 jump: float = DEFAULT_JUMP, min_chars: int = DEFAULT_MIN,
                 max_chars: int = DEFAULT_MAX, adapt: bool = True) -> list[dict]:
    """把一条视频的字幕切成语义段

    返回 [{"start": 秒, "end": 秒, "text": str, "n": 块数}, ...]
    """
    if not subs:
        return []
    if adapt:
        pause = _adapt_pause(subs, pause)

    segs = []
    cur = [subs[0]]
    cur_len = len(subs[0].get("text") or "")

    # 模长一次算好（见 _cos_dist 的说明）：vecs[i] 此前被算两次，1.90×n
    _norms = None
    if vecs is not None:
        import numpy as _np
        _norms = [_np.linalg.norm(v) for v in vecs]

    for i in range(1, len(subs)):
        prev, cur_item = subs[i - 1], subs[i]
        gap = (cur_item.get("offset_sec") or 0) - (prev.get("offset_sec") or 0)
        add = len(cur_item.get("text") or "")
        new_len = cur_len + add

        # 边界判断：停顿 → 语义突变 → 长度（三者独立，不是互斥的 elif 链）
        hit = None
        if gap > pause:
            hit = f"pause={gap:.1f}s"
        elif vecs is not None and i < len(vecs) and i - 1 < len(vecs):
            d = _cos_dist(vecs[i - 1], vecs[i],
                          _norms[i - 1] if _norms else None,
                          _norms[i] if _norms else None)
            if d > jump:
                hit = f"jump={d:.2f}"
        if hit is None and new_len > max_chars:
            hit = f"len={new_len}"

        if hit:
            segs.append(cur)
            cur, cur_len = [cur_item], add
        else:
            cur.append(cur_item)
            cur_len = new_len
    if cur:
        segs.append(cur)

    # 过短的段并入前一段 —— 但必须尊重 max_chars，
    # 否则短段会被无限合并（实测把 155 段并成 1 段、7169 字）
    merged = []
    for s in segs:
        s_len = sum(len(x.get("text") or "") for x in s)
        if merged:
            prev_len = sum(len(x.get("text") or "") for x in merged[-1])
            if s_len < min_chars and prev_len + s_len <= max_chars:
                merged[-1].extend(s)
                continue
        merged.append(list(s))

    out = []
    for s in merged:
        text = " ".join((x.get("text") or "").strip() for x in s)
        text = " ".join(text.split())
        if not text:
            continue
        out.append({
            "start": float(s[0].get("offset_sec") or 0),
            "end": float(s[-1].get("offset_sec") or 0),
            "text": text,
            # content_len：段内各行的长度之和 —— 这才是 max_chars 约束的那个量。
            # 为什么不直接用 len(text)：text 是各行用空格连接的结果，
            # 它比 content_len 多出「行数-1」个连接空格。实测一段 29 行的内容量
            # 是 391 字（在 400 的限内），而 len(text)=419（超限）——
            # 拿后者当判据会误判成 bug，也会让「段太长」的检查指向错误的方向。
            # 把它显式输出，是为了让这条不变式【可观察】而不是靠心算。
            "content_len": sum(len(x.get("text") or "") for x in s),
            "n": len(s),
        })
    return out


def _delete_blocks(con, where: str, args: tuple = ()) -> int:
    """删内容块【并清掉它们的 FTS 行】

    为什么要成对做：block_fts 的 rowid 就是 content_block.id，而后者会被复用
    （content_block 没开 AUTOINCREMENT）。删块时不清 FTS，那张虚表里就会
    累积「指向已删除块」的孤儿行；等某个新块拿到同一个 id 再写 FTS 时，
    裸 INSERT 撞唯一约束 → sqlite3.IntegrityError: constraint failed，
    整条抓取链路中断。

    实测：本模块此前只删 content_block、从不清 block_fts，累积到
    51852 条孤儿（占全库 FTS 的约六成）。而 migrate_unify_content 那边
    是成对删的 —— 同一件事两种做法，这一处漏了。
    """
    ids = [r[0] for r in con.execute(
        f"SELECT id FROM content_block WHERE {where}", args)]
    if not ids:
        return 0
    ph = ",".join("?" * len(ids))
    con.execute(f"DELETE FROM block_fts WHERE rowid IN ({ph})", ids)
    con.execute(f"DELETE FROM content_block WHERE {where}", args)
    # ★ vec_state 也要清（2026-11-04 补）。
    #
    #   同一个病第三次：block_fts 是第一次（注释里那句「累积 51,852 条孤儿」），
    #   这里是第二次。表现是双写不一致（dual-write problem）：
    #     DELETE content_block 成功 -> vec_state 的记账行没删
    #     -> 索引里那个 id 上的向量也没删
    #     -> SQLite 复用那个 id -> 新块撞上旧向量 -> Duplicate keys
    #
    #   清 vec_state 不能清索引里的向量（那是 usearch 的文件），
    #   但它至少让「记账与实际索引」的差可被发现 ——
    #   见 quality/check_index.py 的 check_index_drift()。
    #   索引里的残留只能靠 index --rebuild 清，所以删块量大之后要排一次重建。
    try:
        con.execute(f"DELETE FROM vec_state WHERE block_id IN ({ph})", ids)
    except sqlite3.OperationalError:
        pass          # 老库可能没有这张表
    return len(ids)


def build(pause: float = DEFAULT_PAUSE, jump: float = DEFAULT_JUMP,
          min_chars: int = DEFAULT_MIN, max_chars: int = DEFAULT_MAX,
          drop_lines: bool = False, verbose: bool = True,
          incremental: bool = False, uids: list | None = None) -> dict:
    """重建字幕段

    drop_lines 默认 False（2026-11-04 改，原来是 True）。

    ★ 为什么改：原来那个 True 的理由是「它们只用于时间定位，不该参与检索
      （并存会让干扰翻倍，实测字面档 -7.2pt）」。**但那件事已经有别的机制做了** ——
      检索池用 _DEFAULT_EXCLUDED = "subtitle" 排除它（见 rag_core）。

      **「不参与检索」和「删掉」是两件事，而它们被混在一起了。**
      为「不进池」而删掉事实层，代价是：
        · 第二次跑 --build 收集不到字幕 -> subtitle_seg 从 218 个条目掉到 22 个
        · 笔记里的块锚点失效（重建换了 id）
        · subtitle 从 80,000 块变成 0（这一夜实测到的一次）

      而按「记录层该只追加不修改」的标准（append-only fact + rebuildable view）：
        subtitle      是【事实】（B站返回的字幕行）
        subtitle_seg  是【视图】（按语义切出来的段）
      **删视图没问题，删事实不行。** 而原默认行为是删事实。

      保留 subtitle 的成本：80,000 块在 _DEFAULT_EXCLUDED 里，压根不进索引，
      所以实际成本是 0（只占 264 MB 库里的几十 MB）。

      drop_lines=True 仍可用（显式传），用于「确定不要原始行」的场合。

    ★★ 但这个默认值会造成【不可逆的数据损失】，实测踩到过：
      `drop_lines=True` 删掉 subtitle 后，第二次跑全量 `--build` 时
      `all_subs` 就收集不到任何字幕 → 段落重建不出来 →
      `subtitle_seg` 从 218 个条目掉到 22 个。**它不是幂等的**。

      原始数据本身【没丢】—— 每个视频的 raw 库都在 DIGEST_DIR/<bvid>/raw.sqlite
      （实测 334 个），里面有 subtitle/danmaku/reply 表。所以注释那句是对的；
      丢的只是【主库里的块】，可用 kb.py import <dir> 重新导入。
      （注意别只在项目根目录找：该库位于 DIGEST_DIR 的【每个视频子目录】下，
        根目录没有是正常的，不代表数据丢失。）

      → 所以现在：只有当【确实收集到了字幕】时才删原始行；
        全量模式下若一条 subtitle 都没有，就直接拒绝（见下面的检查）。

    incremental=True 时只处理「有字幕但没有段落」的条目。
    存在的理由：refine 抓完内容后需要切段，但全量重切（删所有段再重算）
    在条目多时很慢。实测有 6 条有字幕无段落 —— 它们是 seg_boundary
    跑完之后才抓的，没有经过分段处理。
    """
    import os
    os.environ.setdefault("HF_ENDPOINT", paths.HF_ENDPOINT)
    import numpy as np
    from fastembed import TextEmbedding

    con = connect(DB)
    con.row_factory = sqlite3.Row

    if uids:
        # ★ 只处理指定条目 —— 这是唯一安全的局部重建方式。
        #
        # 没有它的时候踩过两次同一个坑：想给 5 条新抓的视频切段，结果走了全量分支，
        # 把全库段落删光只重建那 5 条（subtitle_seg 从 3352 块掉到 52 块）。
        # 原守卫只拦「一条字幕都没收集到」，而新抓的视频恰好有字幕 —— 于是放行。
        # 守卫保证「不会重建出 0 段」，保证不了「不会删掉没被重建的段落」。
        targets = list(uids)
    elif incremental:
        # 只挑「有字幕、无段落」的条目
        targets = [r["uid"] for r in con.execute(
            "SELECT uid FROM item i WHERE EXISTS"
            "(SELECT 1 FROM content_block cb WHERE cb.item_uid=i.uid AND cb.kind='subtitle') "
            "AND NOT EXISTS"
            "(SELECT 1 FROM content_block cb WHERE cb.item_uid=i.uid AND cb.kind='subtitle_seg')")]
    else:
        targets = [r["uid"] for r in con.execute("SELECT uid FROM item")]

    if not targets:
        con.close()
        return {"segments": 0, "items": 0, "incremental": incremental,
                "params": {"pause": pause, "jump": jump, "min_chars": min_chars,
                           "max_chars": max_chars},
                "note": "没有需要处理的条目"}

    model = TextEmbedding(model_name=EMBED_MODEL, cache_dir=str(paths.MODELS_DIR),
                          threads=EMBED_THREADS)
    _apply_truncation(model)

    # 先把字幕读到内存，再删库 —— 反过来会读到空
    all_subs = {}
    for uid in targets:
        # ★ 必须把 extras 一起读出来 —— 里面有 page 和 page_duration。
        #   没有它，切段层只能看到「P 内相对 offset」，无法按 P 分组，
        #   也无法给第 k 个 P 加 Σ(前 k-1 个 P 时长) 让全局时间轴单调。
        rows = [dict(r) for r in con.execute(
            "SELECT id, offset_sec, text, extras FROM content_block WHERE item_uid=? "
            "AND kind='subtitle' ORDER BY offset_sec", (uid,))]
        import json as _j
        for r in rows:
            ex = {}
            try:
                ex = _j.loads(r.get("extras") or "{}")
            except Exception:
                pass
            r["page"] = ex.get("page")
            r["page_duration"] = ex.get("page_duration")
        if rows:
            all_subs[uid] = rows

    # ★ 幂等性保护：全量模式却一条字幕都收集不到时，拒绝执行。
    #
    # 为什么需要：drop_lines=True 会在重建后删掉原始字幕行，
    # 于是【下一次】全量 --build 收集不到任何东西 —— 若此时仍按老逻辑
    # 「先删所有 subtitle_seg 再重建」，就会把已有的段落也删光而重建不出。
    # 实测正是这样把 subtitle_seg 从 218 个条目砍到 22 个的。
    if not incremental and not all_subs:
        con.close()
        return {"segments": 0, "items": 0, "incremental": False,
                "note": ("全量重建需要原始字幕行，但库里一条 subtitle 都没有 "
                         "（可能已被上一次 --build 的 drop_lines 删掉）。"
                         "拒绝执行，以免把现有 subtitle_seg 也删掉。"
                         "恢复办法：重新抓取这些条目的字幕后再跑。"),
                "aborted": True}

    if uids:
        # 指定条目模式：只删这些条目的旧段落与原始字幕行，别的条目一概不碰。
        for uid in all_subs:
            _delete_blocks(con, "item_uid=? AND kind IN ('subtitle_seg','subtitle')", (uid,))
        con.commit()
    elif not incremental:
        # ★ 全量模式【只清有原始字幕的条目】，不能清全库。
        #
        #   这个 bug 实测踩到（2026-11-02）：
        #     296 行的保护只防「一条 subtitle 都没有」，一旦【部分】有 subtitle
        #     就通过保护，然后这里 `kind IN (...)` 把【全库】的 subtitle_seg 删了，
        #     而后面只能对「有 subtitle 的那些条目」重建 ——
        #     于是「本来有 seg、但 subtitle 早已被 drop_lines 删掉」的条目，
        #     seg 被删且重建不出来。实测把 Frida 那批（70/27/42/60 段）全删光了。
        #
        #   正确做法：和 uids 分支一样，只删「本次能重建的那些条目」。
        #
        # ★★ 但仍删多了（2026-11-25 修）：上面那行原来是
        #   kind IN ('subtitle_seg','subtitle') —— 连【事实层】一起删。
        #   实测后果：subtitle 207,877 → 0、subtitle_seg 7,398 → 7、
        #   全块 449,841 → 234,573，而退出码 0、输出只说「完成」。
        #   第二次跑又被 417 行「一条 subtitle 都没有」的保护拒绝 ——
        #   那个保护看着在防问题，实际在防【它自己刚删掉】的数据。
        #
        #   按 append-only fact + rebuildable view：
        #     subtitle      事实（B站返回的字幕行）—— 删了只能重抓
        #     subtitle_seg  视图（从事实切出的段）  —— 删了能重建
        #   重建视图时删事实，等于每次重建都把上游砸掉。
        #   drop_lines=True 仍可显式删（走下面那个 elif），但默认不删。
        for uid in all_subs:
            _delete_blocks(con, "item_uid=? AND kind='subtitle_seg'", (uid,))
        con.commit()
    elif drop_lines:
        # 增量模式：只删这些条目的原始字幕行（替代原则）
        for uid in all_subs:
            _delete_blocks(con, "item_uid=? AND kind='subtitle'", (uid,))
        con.commit()

    made = 0
    n_items = 0
    t0 = time.time()

    # ★ 一次性嵌入全部文本（2026-11-25）。
    #
    #   原来在 for page_no 循环里调 _embed_dedup，也就是【每个条目的每个 P】
    #   单独 embed 一次。7398 段 / 975 条 ≈ 7.6 段/条 —— 每次只喂 7 个文本，
    #   ONNX 前向的固定开销完全盖过批处理收益。
    #   实测：975 条 × 7398 段要 20~40 分钟（0.3~0.5 秒/条），改 --pause 0 不变，
    #   所以瓶颈从来不是 pause。
    #
    #   改成全局一次：去重范围也跟着变大（跨条目的相同字幕只算一次），
    #   而全库字幕本来就有 19.9% 是重复行（见 _embed_dedup 的说明）。
    #
    #   代价是内存：7398 段 × 384 维 × 4 字节 ≈ 11 MB，可接受。
    # ★★ 全量模式的已知风险（2026-11-25 实测，别再来一次）：
    #
    #   all_subs 已经把所有条目的字幕读进内存（207877 行），再叠加这层全局
    #   向量矩阵，实测进程峰值 7.46 GB，系统 27.7 GB 只剩 2.3 GB —— 被迫 kill，
    #   而全量模式是【先删后建】，kill 时 subtitle_seg 已从 7398 掉到 18。
    #   靠 knowledge.db.bak-selfheal-20261125（14:13，seg=7398）才恢复。
    #
    #   限 ONNX 线程（EMBED_THREADS=4）在增量模式有效（内存 1.7→2.5 GB），
    #   但扛不住全量的字幕本体，所以只警告不阻断 —— 真要全量请分批。
    if len(all_subs) > 200:
        print("  ! 全量重建 %d 条：字幕与向量会同时驻留内存（实测峰值 7.46 GB）。" % len(all_subs))
        print("    建议改用 --incremental（只补缺段落的条目），或分批执行。")
        print("    全量模式【先删后建】，中途失败会让 subtitle_seg 归零 —— 动手前先备份 DB。")

    _seg_index = {}          # (uid, page_no) -> (起始下标, 条数)
    _all_texts = []
    for _uid, _subs in all_subs.items():
        _bp = {}
        for _s in _subs:
            _bp.setdefault(int(_s.get("page") or 1), []).append(_s)
        for _pg in sorted(_bp):
            _ps = sorted(_bp[_pg], key=lambda x: x.get("offset_sec") or 0)
            _pt = [(x.get("text") or "").strip() for x in _ps]
            _seg_index[(_uid, _pg)] = (len(_all_texts), len(_pt))
            _all_texts.extend(_pt)
    _seg_mat = _embed_dedup(_all_texts, model) if _all_texts else None

    for uid, subs in all_subs.items():
        # ★ 必须【按 P 分组切段】，且段的 offset 加上前面所有 P 的累计时长。
        #
        #   为什么：多 P 的 `offset_sec` 是【P 内相对值】，8 个 P 都从 0 开始。
        #   全局按 offset 排序会把 8 个 P 的开场白排到一起 ——
        #   实测 Princeton 切成 1051 段，其中 7 段都是不同 P 的开场白、offset 全挤在 00:03~00:04，
        #   而检索定位 / 时间锚 / 笔记里的 00:00 全依赖它，等于整条时间轴失效。
        #
        #   偏移用「前面所有 P 的时长之和」累加，让全局时间轴单调 ——
        #   这是渲染层要的东西，所以在这里加一次（而不是让每个消费者自己算）。
        by_page = {}
        for s in subs:
            by_page.setdefault(int(s.get("page") or 1), []).append(s)
        ts = now_sec()
        acc = 0.0          # 前面所有 P 的累计时长
        segs_all = []
        for page_no in sorted(by_page):
            psubs = sorted(by_page[page_no], key=lambda x: x.get("offset_sec") or 0)
            # 向量已在上面一次性算好，这里只按下标取（不再触发模型前向）
            _st, _n = _seg_index.get((uid, page_no), (0, 0))
            pvecs = _seg_mat[_st:_st + _n] if _seg_mat is not None else None
            for sg in segment_item(psubs, pvecs, pause, jump, min_chars, max_chars):
                sg = dict(sg)
                sg["start"] = float(sg["start"]) + acc
                sg["page"] = page_no
                segs_all.append(sg)
            # 本 P 的时长用「最后一行 offset 的最大值」或 page_duration 估
            pdur = max([float(s.get("page_duration") or 0) for s in psubs] + [0])
            if not pdur:
                pdur = max([float(s.get("offset_sec") or 0) for s in psubs] + [0])
            acc += pdur
        segs = segs_all
        for sg in segs:
            # 指纹走 core_schema.block_hash（全项目唯一实现）。
            # ★ 必须把 offset_sec 一起传：该函数公式是 `kind|offset|seq|text`，
            #   而这里写入的 offset_sec 是 sg["start"]。此前没传，于是 hash 里是
            #   "None"、库里却存着真实时间 —— 两者不符，同一文本换个写法就会被
            #   当成新块（唯一索引按 (item,kind,hash) 判重）。库里 729 条走的都是
            #   「带真实 offset」的算法，所以这里是漏传，不是约定不同。
            h = block_hash("subtitle_seg", sg["text"], sg["start"])
            cur = con.execute(
                "INSERT INTO content_block(item_uid,kind,offset_sec,text,"
                "author,weight,hash,created_at,extras,info_len) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (uid, "subtitle_seg", sg["start"], sg["text"], None, None, h, ts,
                 json.dumps({"page": sg.get("page")}, ensure_ascii=False),
                 __import__("bili_digest.schema.core_schema", fromlist=["x"]).info_len(sg["text"])))
            # ★ 必须同时写 FTS —— 这条 INSERT 是绕过 add_block 直接写的，
            #   所以不会自动进 FTS。实测代价：1716 个 subtitle_seg 不在 block_fts 里
            #   （占当时全部 seg 的 34%），它们只能走向量路，字面搜索完全命中不到。
            #   而这个库的术语档 R@10 只有 0.50、本来就依赖字面路——补上是必要的。
            from bili_digest.schema.core_schema import index_block as _ib
            try:
                _ib(con, cur.lastrowid, sg["text"], uid, "subtitle_seg")
            except Exception:
                pass          # 索引失败不该让切段整体失败（同 add_block 的约定）
            made += 1
        n_items += 1
    con.commit()

    total = con.execute("SELECT COUNT(*) FROM content_block").fetchone()[0]
    by_kind = {r[0]: r[1] for r in con.execute(
        "SELECT kind, COUNT(*) FROM content_block GROUP BY kind ORDER BY -COUNT(*)")}

    # ★ 切段之后必须修引用 —— 这是 id 复用的直接后果。
    #
    # content_block.id 是 INTEGER PRIMARY KEY（无 AUTOINCREMENT），这里的做法是
    # 「删旧段落块 → 插新段落块」，被删的号会被新块复用。于是 derived.cites 里
    # 存的旧 block_id 指向了【别的块】—— 不是悬空，是错指。实测一次全量重建
    # 波及 436 个条目 / 7151 条引用 / 803 个 derived 行。
    #
    # 修复代价 1.33 秒（全库实测），所以直接在这里做，不留给人记得跑。
    # 不修的后果很隐蔽：笔记里的证据段看着有引用，其实指向别处；
    # 曾有 2 条的时间戳是文本回查巧合命中的假值。
    cites_fixed = 0
    try:
        from bili_digest.quality import fix_cites as _fc
        cites_fixed = int(_fc.repair(con).get("cites_fixed") or 0)
    except Exception as e:
        print(f"  [!] 引用修复失败（不影响切段结果）：{type(e).__name__}: {str(e)[:50]}")

    con.close()
    return {"segments": made, "items": n_items, "cites_fixed": cites_fixed,
            "params": {"pause": pause, "jump": jump,
                       "min_chars": min_chars, "max_chars": max_chars},
            "drop_lines": drop_lines, "incremental": incremental,
            "total_blocks": total, "by_kind": by_kind,
            "seconds": round(time.time() - t0, 1)}


def preview(item_id: str, pause: float = DEFAULT_PAUSE,
            jump: float = DEFAULT_JUMP):
    """预览某条视频的切分结果（不写库）"""
    con = connect(DB)
    con.row_factory = sqlite3.Row
    r = con.execute("SELECT uid,title FROM item WHERE item_id=?", (item_id,)).fetchone()
    if not r:
        print(f"  没有 {item_id}")
        con.close()
        return
    subs = [dict(x) for x in con.execute(
        "SELECT id, offset_sec, text FROM content_block WHERE item_uid=? "
        "AND kind='subtitle' ORDER BY offset_sec", (r["uid"],))]
    con.close()
    print(f"  《{r['title'][:46]}》  原始 {len(subs)} 条字幕行")
    if not subs:
        print("   （无字幕）")
        return
    # 预览也要算向量，否则 jump 判断被跳过、切分结果与 build 不一致
    import os
    os.environ.setdefault("HF_ENDPOINT", paths.HF_ENDPOINT)
    import numpy as np
    from fastembed import TextEmbedding
    model = TextEmbedding(model_name=EMBED_MODEL, cache_dir=str(paths.MODELS_DIR),
                          threads=EMBED_THREADS)
    _apply_truncation(model)
    texts = [(s.get("text") or "").strip() for s in subs]
    vecs = _embed_dedup(texts, model)
    segs = segment_item(subs, vecs, pause, jump)
    print(f"  → 切成 {len(segs)} 段\n")
    for i, s in enumerate(segs[:10], 1):
        m1, s1 = divmod(int(s["start"]), 60)
        m2, s2 = divmod(int(s["end"]), 60)
        print(f"  [{i}] {m1:02d}:{s1:02d}~{m2:02d}:{s2:02d}  {s['n']} 行  "
              f"{len(s['text'])} 字")
        print(f"      {s['text'][:70]}")


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="按语义边界切字幕段")
    ap.add_argument("--build", action="store_true")
    ap.add_argument("--uid", action="append", metavar="UID",
                    help="只重建这些条目（可重复）。**给局部条目切段时必须用它** —— "
                         "不带 --uid 的 --build 是全量重建，会先删掉全库 subtitle_seg")
    ap.add_argument("--pause", type=float, default=DEFAULT_PAUSE)
    ap.add_argument("--jump", type=float, default=DEFAULT_JUMP)
    ap.add_argument("--min-chars", type=int, default=DEFAULT_MIN)
    ap.add_argument("--max-chars", type=int, default=DEFAULT_MAX)
    ap.add_argument("--preview", metavar="BVID", help="预览切分（不写库）")
    # ★ 语义反转（2026-11-04）：原来是 --keep-lines（默认删），现在改成
    #   --drop-lines（默认保留）。理由见 build() 的 docstring ——
    #   「不参与检索」已经由检索池的 _DEFAULT_EXCLUDED 做了，
    #   不该再用「删掉事实层」来实现它。
    ap.add_argument("--drop-lines", action="store_true",
                    help="删除原始字幕行块（默认保留；保留的成本是 0，因为不进索引）")
    # ★ 加 --incremental（2026-11-04）。理由：
    #   build() 里本来就有 incremental 分支（「只挑有字幕、无段落的条目」），
    #   但 CLI 没暴露它 —— 于是只剩 --uid 一条路，而 --uid 要列全条目名。
    #   实测 350 个 --uid 拼成的命令行超过 Windows 的 8191 字符上限，
    #   被截断后 targets 为空 → 走到全量分支 → 撞上那条「全库没有 subtitle」的守卫
    #   → 报「一条 subtitle 都没有」，而实际库里有 80155 块。
    #   **这不是数据问题，是命令行长度问题。**
    ap.add_argument("--incremental", action="store_true",
                    help="只处理「有字幕、无段落」的条目（抓完新字幕后的标准用法）")
    a = ap.parse_args()

    if a.preview:
        preview(a.preview, a.pause, a.jump)
    elif a.build:
        r = build(a.pause, a.jump, a.min_chars, a.max_chars,
                  drop_lines=a.drop_lines, uids=a.uid,
                  incremental=a.incremental)
        if r.get("aborted"):
            # 幂等性保护拦下的情况（见 build 的说明）—— 这不是错误，
            # 而是「跑下去会毁数据」的判断，所以要讲清楚为什么没做。
            print(f"  [!] 未执行：{r['note']}")
            return
        # ★ 用 get 不用 []（2026-11-04 修）：早返回的分支（aborted / 无字幕）
        #   没有 seconds 键，直接取会 KeyError —— 而那个键只在正常返回时才有。
        print(f"  重建 {r.get('segments', 0)} 段（{r.get('items', 0)} 条视频）"
              f"  耗时 {r.get('seconds', '?')}s")
        # ★ 同样用 get（2026-11-04）：早返回分支没有 params / total_blocks。
        print(f"  参数 {r.get('params')}")
        print(f"  内容块 {r.get('total_blocks', '?')}:")
        # ★ 三处都是同一个 bug（早返回分支缺键）—— 2026-11-04 一起修：
        #   seconds / total_blocks / by_kind。根因是 build() 有两条返回路径
        #   （正常返回带全部键，aborted 早返回只有 note），而 main() 按正常路径写。
        for k, v in (r.get("by_kind") or {}).items():
            print(f"    {k:<16} {v:>6}")
        # 本操作删旧块插新块，向量与 FTS 索引立刻失效。
        # 不提示的后果实测过：393 条 subtitle_seg 没入索引，
        # 分区检索的 seg 分区是空的，而没有任何地方报错。
        print(f"\n  [!] 索引已失效 —— 下一步必须重建：")
        print(f"      python build_kb_index.py")
        print(f"      或 python check_index.py --fix   （检查并自动重建）")
    else:
        ap.print_help()


if __name__ == "__main__":
    main()
