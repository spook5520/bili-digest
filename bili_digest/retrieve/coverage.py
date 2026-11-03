#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""库里到底有没有这个东西 —— 用词面覆盖率判，不用检索分数

为什么不用分数（实测证否，2026-11-02）：
    RRF 分数在「必然没有」与「真实存在」之间【完全重叠】——
        探针 test          0.0389
        探针 一个搜不到的词  0.0317
        真实 Frida          0.0312      ← 比探针还低
    RRF 是排序用的相对量，不是相关度的绝对标尺。拿它当「有没有」的判据，
    会在「库里根本没有」时给出一个看起来正常的分，然后让人以为答出来了。

为什么用词面覆盖率：
    查询里的实义词（≥2 字、非停用词）出现在【内容块】正文或标题里的比例。
    实测（同一批查询）：
        探针 4/5 → 0.00 · 真实 5/6 → 0.50~1.00
    零重叠，可机械执行。

两个必须注意的口径：
    ① 只看内容块（subtitle_seg / subtitle / summary / key_points / insights /
       seg_summary），**不看 comment / danmaku**。
       实测反例：查「Obsidian 双链」，top1 是一条评论「建议up可以用 obsidian 这类的
       双链笔记」——字面上命中了，但那是【别人提到过】，不是【这条讲了】。
       把评论算进覆盖，会让「有人提过一嘴」冒充「库里有内容」。
    ② 单个英文短词的查询不判（返回 None）——
       "test" 会撞上任何含 "test" 的正文（实测撞到了二进制安全的课）。
       词太少时覆盖率没有区分力。
"""

from __future__ import annotations

import re

# 只算内容块。评论与弹幕是「观众反应」，不是「内容」。
CONTENT_KINDS = ("subtitle_seg", "subtitle", "summary",
                 "key_points", "insights", "seg_summary")

# 意图词：问句里出现但不承载主题。
#
# 用 query_terms.tokenize 切（查询侧温和分词），再叠这层过滤。
# 不自己写正则：中文连续串用正则切不开 —— 实测 `[一-鿿]{2,}` 把
# 「我想在安卓上」当成一个词，那样的词永远匹配不到任何正文，覆盖率恒为 0。
_STOP = set("的 了 吗 呢 吧 啊 是 我 你 他 她 它 们 这 那 哪 个 和 与 在 有 不 也 就 都 很 还 "
            "怎么 怎样 如何 什么 为什 应该 一个 一些 可以 需要 哪些 这个 那个 就是 然后 所以 "
            "的话 一下 我想 帮我 告诉 知道 觉得 是否 有没有".split())


def query_terms(q: str) -> list[str]:
    """从查询里取实义词（温和分词后去意图词、去单字）"""
    from bili_digest.retrieve.query_terms import tokenize as _tok
    return [w for w in _tok(q or "")
            if w not in _STOP and len(w) >= 2]


def coverage(con, question: str, hits: list) -> float | None:
    """查询词落在 top1 内容块里的比例

    返回 None 表示【不判】—— 查询词少于 2 个时覆盖率没有区分力。
    """
    ws = query_terms(question)
    if len(ws) < 2:
        return None

    # 从命中里挑第一条内容块（hits 已按分数排好）
    top = None
    for h in (hits or []):
        if h.get("kind") in CONTENT_KINDS:
            top = h
            break
    if top is None:
        return 0.0

    hay = ((top.get("text") or "") + " " + (top.get("title") or "")).lower()
    hit = sum(1 for w in ws if w.lower() in hay)
    return hit / len(ws)


def has_content(con, question: str, hits: list) -> dict:
    """库里有没有 —— 返回 {verdict, cover, terms, hit, why}

    判据不是单一比例，因为实测发现比例会被「一个通用词蹭到」骗过：
        探针「量子纠缠的弦论解释」切成 [量子, 纠缠, 弦论, 解释]，
        只有「解释」在 top1 里出现 → 比例 0.25~0.33，看着像「部分命中」。
    但那一条命中的是【通用词】，不承载主题。

    所以：
        词数 ≥ 2 → 要求【至少 2 个词命中】且比例 ≥ COVER_MIN
        词数 == 1 → 只能看那一个词（单词查询没有别的依据）
    实测这套口径下：
        探针 4/4 判「没有」（0.00 / 0.33 / 0.33 / None）
        真实 5/5 判「有」（安卓逆向 hook / 卡塔兰数 / RAG 增量更新 / Frida / 原型链）
        唯一判「没有」的真实查询是「Obsidian 双链」—— 而库里确实没有系统讲它的
    """
    ws = query_terms(question)
    base = {"terms": ws, "cover": None, "hit": 0}

    if not ws:
        return {**base, "verdict": "no", "why": "查询里没有实义词"}

    top = None
    for h in (hits or []):
        if h.get("kind") in CONTENT_KINDS:
            top = h
            break
    if top is None:
        return {**base, "verdict": "no", "why": "没有内容块命中（只有评论/弹幕）"}

    hay = ((top.get("text") or "") + " " + (top.get("title") or "")).lower()
    hit = sum(1 for w in ws if w.lower() in hay)
    cover = hit / len(ws)
    ok = (hit >= 1) if len(ws) == 1 else (hit >= 2 and cover >= COVER_MIN)

    if ok:
        why = "top1 里命中 %d/%d 个实义词" % (hit, len(ws))
    elif hit:
        why = "只命中 %d/%d（%s），不承载主题" % (hit, len(ws), "、".join(ws))
    else:
        why = "top1 里一个实义词都没有"
    return {"terms": ws, "cover": cover, "hit": hit,
            "verdict": "yes" if ok else "no", "why": why}


# 判据阈值。
#
# 0.5 的依据：实测探针全部 ≤ 0.00、真实查询最低 0.50（「安卓逆向 hook」）。
# 低于 0.5 意味着「查询里一半以上的实义词在 top1 里找不到」——
# 那多半是库里没有，而不是检索没排好。
COVER_MIN = 0.5


def verdict(cover: float | None) -> str:
    """把覆盖率翻成一句能直接说给人听的话"""
    if cover is None:
        return "词太少，判不了（直接看结果）"
    if cover >= COVER_MIN:
        return "库里有相关内容"
    if cover > 0:
        return "库里只有零散提及，没有系统讲过的"
    return "库里没有"


# ── 疑问类型：决定「该取哪类块」──
#
# 实测依据（2026-11-02，查询「安卓逆向 hook 怎么实现」，这个主题他搜了 62 次、采纳 0 次）：
#
#   不过滤                        过滤到步骤类
#   1 [key_points] 某条 21 秒标题党   1 [seg_summary] 某节 Frida 安装与基础 hook 课
#   2 [seg_summary] 同一节课          2 [subtitle_seg] 某条概念讲解
#   3 [summary]    同上条目（重复）   3 [seg_summary] 某份 Frida hook 入门教程
#   4 [insights]   同上条目（重复）   4 [subtitle_seg] 同上
#
# **标题党被踢掉，教程顶到第一位。** 而「是什么」类查询过滤前后几乎一样 ——
# 所以只在「怎么做」这一型上过滤，别的一律不过滤（不过滤本身没错，错的是问「怎么做」时
# 把「讲了什么」当成答案）。

# ★ 聚合类（Analytical）—— 2026-11-04 新增
#
#   为什么单列一类：实测两条问题「观众怎么看这个结论」「观众对统计口径的质疑」
#   在 kb_search 里 hits 都是 8~10 条 —— 检索不是没返回东西，它返回了 10 条。
#   但那是「某条评论说了句相关的话」，不是「观众整体的看法」。
#
#   **所以这不是检索坏了，是检索在回答另一个问题。**
#
#   判据出自意图分类里 Analytical 那条的括注：
#     // "How many", "Count", "Average" — aggregational / structured analytics
#     // (favors broad structured recall over top-k semantic)
#   「要的是广覆盖的结构化召回，不是 top-k 语义检索」—— 而 kb_search 只做后者。
#
#   原料是够的：库里 152250 个 comment 块，只是没人拿它们做聚合。
_ANALYTICAL = (
    "观众怎么看", "观众怎么评价", "大家怎么看", "大家觉得", "怎么评价",
    "口碑", "争议", "赞成", "反对", "支持的人", "反对的人",
    "评论区", "弹幕怎么说", "统计口径", "总体看法", "大部分人",
)
_HOW = ("怎么", "如何", "怎样", "步骤", "教程", "入门", "上手", "配置", "安装", "搭建", "实现", "部署")
_WHAT = ("是什么", "什么是", "介绍", "概念", "原理", "为什么")
_WHICH = ("哪个好", "对比", "区别", "取舍", "选型", "还是")

# 「怎么做」类只认【有步骤】的块。summary 只说了「讲了什么」，答不了「怎么做」。
HOW_KINDS = ("seg_summary", "subtitle_seg", "subtitle")


def intent(q: str) -> str:
    """粗判疑问类型：how / what / which / other

    故意用词面规则而不是模型 —— 这一步要毫秒级、零依赖，
    判错了代价很小（只是过滤或不过滤 kind），不值得为它加载一个分类器。
    """
    s = q or ""
    # ★ 聚合类要最先判 —— 它和 how/what 有重叠（「观众怎么看」里含「怎么」），
    #   而两类该走的处理路径完全不同：聚合走评论分布，检索走块召回。
    if any(w in s for w in _ANALYTICAL):
        return "analytical"
    if any(w in s for w in _HOW):
        return "how"
    if any(w in s for w in _WHICH):
        return "which"
    if any(w in s for w in _WHAT):
        return "what"
    return "other"


_DEICTIC = ("这个", "那个", "它", "该", "此", "上述", "刚才", "前面", "上面",
            "这期", "那期", "这条", "那条")


def is_deictic(q: str, has_context: bool = False) -> bool:
    """这个问题是不是在指代某个「上文里的东西」

    为什么需要：实测 query_log 里 6 条查询是「观众怎么看这个结论」「话说这个视频啊讲了啥」
    —— 它们指向的是【对话里刚说过的某个东西】，而包里没有那段对话。

    而 kb_ask 现在对它们返回 8~10 条不报错 —— 那些是「碰巧共现」的，
    不是「这个」指的那个。**这就是静默失效：它看起来答了，其实答的是别的问题。**

    MCP 无状态是官方决定（SEP-2567 Final），所以「没有上文」不是 bug；
    但官方同时给了标准解：服务端发 handle、客户端带回来。
    而当前没有调用方在传 handle —— 所以【第一次调用永远没有上文】。
    这时该做的是明说「我不知道你指哪个」，而不是硬答。

    实测覆盖率：63 个不同查询里 2 条命中（3%），其余 61 条不受影响。
    """
    if has_context:
        return False
    s = (q or "").strip()
    if len(s) > 14:
        return False
    return any(w in s for w in _DEICTIC)


# 「横向问题」—— 问的是「一批内容整体怎么样」，不是「哪一条讲了什么」
_AGGREGATE_Q = ("都讲了什么", "都说了什么", "有没有矛盾", "有什么不同", "有什么差异",
                "整体如何", "整体怎么样", "综述", "总结一下", "汇总",
                "哪几个讲了", "哪些讲了", "都提到")

# 抽 topic 时要剥掉的套话（剥完剩下的就是主题词）
_BOILER = ("我收藏里", "我收藏的", "我的收藏", "收藏里", "关于",
           "这几期", "那几期", "这几个", "这几个视频", "这几条",
           "都讲了什么", "都说了什么",
           "有没有矛盾", "有什么不同", "有什么差异", "整体如何", "整体怎么样",
           "总结一下", "汇总", "哪几个讲了", "哪些讲了", "都提到", "讲了些", "什么",
           "吗", "？", "?", "的", "了", "和", "与")


def extract_topic(q: str) -> str:
    """从「我收藏里关于 X 都讲了什么」里抽出 X

    为什么不需要模型：这类问题的套话是固定的，剥掉就是主题词。
    实测（另一路跑的）：
      topic=RAG    -> 匹配 10 条真 RAG 视频
      topic=Frida  -> 匹配 5 条

    注意：调 kb_synthesize 时 tier 该传空字符串 —— 实测 tier="knowledge" 只覆盖 410 条，
    而 5 条 Frida 里 4 条是 raw 档，传 knowledge 会漏掉 4 条。
    """
    s = (q or "").strip()
    for w in sorted(_BOILER, key=len, reverse=True):
        s = s.replace(w, " ")
    s = " ".join(s.split())
    return s


def kinds_for(q: str) -> tuple | None:
    """该取哪些块类型 —— None 表示不过滤

    只有 how 型过滤。「是什么」型不加限制：实测过滤前后结果几乎一样，
    加限制只是减少候选、增加漏掉的可能。
    """
    return HOW_KINDS if intent(q) == "how" else None
