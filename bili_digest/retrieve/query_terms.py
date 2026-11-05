#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
query_terms —— 查询词的处理（去噪 / IDF 加权）

为什么单独成模块
    这段逻辑原本住在 aggregate.py 里（聚合功能），但 rag_core.hybrid 也要用它
    （向量路需要净化后的查询）。于是出现了「基础层 import 加工层」：
        rag_core（被 10 个模块依赖的基础） → aggregate（加工）
    一次依赖结构审视里数出来的反向边之一。

    没有构成循环（aggregate 不反过来 import rag_core），但仍是层次倒置：
    改 aggregate 可能波及 rag_core，而 rag_core 是 10 个模块的地基。
    更根本的是「归属错了」—— 「中文查询里哪些词是意图词」是【领域的常识】，
    不是「聚合」这个功能专有的。

    所以抽出来放在基础位置，由需要的人 import：
        rag_core   用 strip_generic 净化送进向量路的查询
        aggregate  用两者做证据筛选与去噪
        expand     用 QUERY_STOP 过滤扩展词（此前它用 keywords 的停用词表，
                   两份词表不一致导致「我们」「的话」漏过）

    这也顺带修掉一个隐患：「同一份词表在两处各写一份」时必然漂移
    （实测 expand 与 aggregate 的停用词就不一致）。现在只有一份。
"""

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


import math
import re
import sys
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent


# 查询意图词（虚词 / 元词 / 检索动作词）
#
# 这些词在【查询】里出现不代表用户想找它们，它们只表达「我要怎么用结果」：
#   收藏 / 视频 / 弹幕   —— 说的是数据来源
#   讲了 / 提到 / 说到   —— 说的是动作
#   哪些 / 什么 / 怎么   —— 说的是疑问形式
# 而它们在【内容】里也可能是正文词（比如视频真的在讲「收藏夹功能」）——
# 所以只在处理查询时剔除，不影响索引。
QUERY_STOP = set("""
收藏 视频 观众 问题 内容 评论 弹幕 字幕 这个 那个 这些 那些 我的 我 你
我们 你们 他们 她们 咱们 大家 自己 别人 的话 来说 之类 等等 一些 一点
关于 哪些 什么 哪个 怎么 为什么 讲了 说到 提到 提了 说了 有过 都有 在讲
里 中 的 了 是 在 和 与 或 都 有 说 看 找 想 要 能 会 可以 应该
帮我 给我 告诉 一下 一些 一点 大概 主要 整体 情况 方面 部分
东西 事儿 事情 玩意 那个 这个 吧 啊 呀 呢 嘛 哈 哦
话说 其实 就是 然后 所以 但是 因为 不过 反正 好像 可能
""".split())


def tokenize(query: str) -> list:
    """查询分词 —— 只做切分与长度过滤，【不套用】关键词抽取的停用词表

    ★ 项目里有三个分词函数，各有职责，【不要合并】（一次奥卡姆剃刀审视的结论）：
        core_schema.tokenize(text) -> str    索引侧：切词后拼成字符串喂 FTS，
                                             不过滤（索引该保留一切线索）
        keywords._tok(text) -> list          抽取侧：激进过滤（挑代表词）
        query_terms.tokenize(query) -> list  查询侧：温和过滤（还原用户意图）
      看着像重复，实际是三个不同阶段的不同目标。合并会换来耦合，
      而上一轮恰恰就是这样踩的：查询用了抽取侧的 _tok，
      导致「话说这个视频啊讲了啥」被整句清空。

    为什么不复用 keywords._tok（实测踩到）：
      keywords._tok 是给【关键词抽取】用的，它过滤单字、并套一张很激进的
      STOP 表（那张表是为了「挑出最有代表性的词」而设计的）。
      拿它处理【查询】会过狠 —— 实测：
        「话说这个视频啊讲了啥」→ 返回 []（整句被清空）
        tokenize 空 → strip_generic 只能回退到原查询 → 去噪等于没做。
      而「如果全部词都被停用表滤掉就回退原查询」这个保护，
      恰恰把问题掩盖了：看不出是「没东西可滤」还是「滤得太狠」。

    查询与关键词的差别是真实的：
      关键词抽取  目标是「用最少几个词代表整段内容」→ 该激进
      查询分词    目标「还原用户想说什么」→ 该温和，只要切得开就行
    停用词判断交给 QUERY_STOP（它专门收了查询里的意图词，语义明确）。

    仍然保留：单字过滤（单字在中文检索里噪声太大）与纯符号/数字过滤。
    """
    from bili_digest.schema.core_schema import _tokenizer
    out = []
    for w in _tokenizer().cut(query or ""):
        w = w.strip().lower()
        if len(w) < 2:
            continue
        if re.fullmatch(r"[\d\W_]+", w):
            continue
        out.append(w)
    return out


_ROWS_CACHE: dict = {}


def _table_rows(con, table: str) -> int:
    """表的行数 —— 进程内缓存一次 `COUNT(*)`，之后不再付那次扫描。

    为什么不用 `sqlite_stat1`（2026-11-06 TAOCP 审计的实测）：

        实测这个库里 sqlite_stat1.content_block = **60,281**
        而 SELECT COUNT(*) = **492,909**  —— 过时 8 倍

    它是 ANALYZE 的产物，而 ANALYZE 很久没跑。**IDF 的分母是 log((n+1)/(df+1))，
    n 差 8 倍会显著改变权重** —— 省 8 ms 换错的 IDF 不划算。

    所以：真数，但只数一次。一次检索里库不会变；同进程的后续检索共用这个数。
    8.6 ms 付一次，而不是每次检索都付。
    """
    if table in _ROWS_CACHE:
        return _ROWS_CACHE[table]
    try:
        n = int(con.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0] or 0)
    except Exception:
        return 0
    _ROWS_CACHE[table] = n
    return n


def query_content_terms(con, query: str) -> dict:
    """用关键词二部图的 df 值给查询词打权重（IDF）

    解决的问题（实测）：
      「我收藏里关于 RAG 都讲了什么」—— 结果全在讲「收藏」，
      因为「收藏」是高频通用词而「RAG」不是，但检索对两者一视同仁。
      「这个视频里观众提了哪些工程问题」同理，被「视频/观众/问题」主导。

    为什么用 keywords 表而不是另建一份 IDF：
      keywords.py 已从全部内容块统计了每个词的 df —— 那正是 IDF 需要的唯一输入。
      它此前被当作「第三路检索」用过，实测无收益；
      用在「查询词加权」上才是它的正确用途。

    返回 {词: idf}，idf = log((N+1)/(df+1))；
    不在词表里的词按 df=1 处理（未知词通常是专有名词，信息量最大 ——
    这条假设该显式说明）。
    """
    terms = [t for t in tokenize(query) if t not in QUERY_STOP]
    if not terms:
        return {}
    # ⚠ 2026-11-06 TAOCP 审计：`COUNT(*)` 全表扫 10~14 ms/次，而每次检索都要付。
    #
    #   这条 SQL 只要「总块数」这一个标量。SQLite 的 `sqlite_stat1` 里存着它，
    #   读一次 0.009 ms —— 差 1000×，而结果对 IDF 的影响可以忽略（分母是 log）。
    #
    #   退化链：`sqlite_stat1` 没有该表 → `PRAGMA page_count` 估 → 最后才 COUNT(*)。
    #   ANALYZE 没跑过时前两级都可能缺，所以保留 COUNT(*) 做兜底。
    n = _table_rows(con, "content_block") or 1
    out = {}
    for t in terms:
        r = con.execute("SELECT df FROM keyword WHERE term=?", (t,)).fetchone()
        df = (r["df"] if r else 1) or 1
        out[t] = math.log((n + 1) / (df + 1))
    return out


def strip_generic(con, query: str, min_idf_ratio: float = 0.5) -> str:
    """去掉信息量过低的查询词（意图词表 + IDF 双阈值）

    判据：
      ① 在 QUERY_STOP 里的 → 直接剔除（性质判定）
      ② idf 低于「最高 idf 词」的 min_idf_ratio 倍 → 剔除（频率兜底）

    实测阈值取值：0.25 太松（「收藏」idf 6.5 能通过），
    0.5 能拦住它，同时保住「传统」（6.9）这类虽常见但有主题含义的词。

    ★ 两个曾经踩到的坑（都写在调用方需要知道的理由里）：
      ① 「剔除后只剩 1 个词就退回原查询」这种保护是【反的】——
         「只剩 1 个内容词」恰恰是最理想的情况（查询被净化到了本质）。
      ② 限定范围（item_filter）时【不该去噪】—— 范围小、噪声风险低，
         意图词反而提供定位线索。这个判断留给调用方。
    """
    terms = tokenize(query)
    if not terms:
        return query
    weights = query_content_terms(con, query)
    content = [t for t in terms if t in weights]
    if not content:
        return query
    top = max(weights[t] for t in content)
    kept = [t for t in content if weights[t] >= top * min_idf_ratio]
    if not kept:
        return query
    return " ".join(kept)


# 兼容旧调用点（aggregate 里原有两个私有名，避免一次性改动太多地方）
_strip_generic = strip_generic
