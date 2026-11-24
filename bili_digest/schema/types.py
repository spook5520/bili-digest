# -*- coding: utf-8 -*-
"""types —— extras 的键名归一与形状说明

为什么需要这个文件（2026-11-04）：

`item.extras` 是 JSON 字符串，而它经历了【三代】抓取路径，三代的键名不同。
实测 1294 条的实际分布：

```
第3代（101 条）    aid · cid · tname · desc · view
第2代（1002 条）   play · intro · danmaku_count · legacy_id
第1代（47 条）     tags · danmaku · reply · favorite · pages
```

于是同一件事出现多个键名：

```
简介   intro 1002 / desc 101 / description 0
播放   play 1187 / view 107
弹幕   danmaku_count 1247 / danmaku 47
评论   reply_count 60 / reply 47
```

**而读取方只认其中一部分** —— 实测：
```
obsidian_out.py:239   _v = _d.get("view") if ... else _d.get("play")   <- 唯一修过的一处
distill/evidence.py:75    ev["desc"] = ex.get("desc") or ""            <- 对 1002 条取空
distill/extract.py:301    if ex.get("desc")                            <- 同上
graph/chain.py:282        d.get("desc") or ""                         <- 同上
```

所以「1175 篇读不到播放量」和「简介段大面积空白」是同一个病的一体两面：
**同一事实多处表示，而只有一处被维护。**

规矩（本文件存在的意义）：
    **读 extras 一律走 item_extras() / block_extras()，不要直接 .get("play")。**
    builder 写哪个键名都行，读取方只认归一后的名字。
"""

from typing import Any, TypedDict


class ItemExtras(TypedDict, total=False):
    """item.extras 的归一后形状。全部 total=False —— 三代数据都缺键。"""

    # ── 身份（第 3 代才有，101 条）──
    aid: int
    cid: int
    legacy_id: str

    # ── 简介（归一后叫 intro；原键 desc / description 也认）──
    intro: str

    # ── 互动数（归一后统一 _count 后缀）──
    play: int
    danmaku_count: int
    reply_count: int
    like: int
    favorite: int
    share: int

    # ── 分类与标签 ──
    tname: str
    tags: list

    # ── 多 P ──
    pages: list


class BlockExtras(TypedDict, total=False):
    """content_block.extras 的形状（实测只有三个键）。"""

    page: int              # 83,636 块 —— 这段在第几 P
    page_duration: int     # 79,943 块
    sources: dict          # 886 块 —— 派生块的来源标注


# 每组的第一个是【规范名】，其余是历史别名。读取时按顺序取第一个非空值。
_ITEM_ALIASES = (
    ("intro", ("intro", "desc", "description")),
    ("play", ("view", "play")),
    ("danmaku_count", ("danmaku_count", "danmaku")),
    ("reply_count", ("reply_count", "reply")),
    ("like", ("like",)),
    ("favorite", ("favorite",)),
    ("share", ("share",)),
    ("aid", ("aid",)),
    ("cid", ("cid",)),
    ("legacy_id", ("legacy_id",)),
    ("tname", ("tname",)),
    ("tags", ("tags",)),
    ("pages", ("pages",)),
)


def _load(raw: Any) -> dict:
    """extras 可能是 JSON 字符串、dict 或 None —— 统一成 dict。"""
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        import json
        d = json.loads(raw)
        return d if isinstance(d, dict) else {}
    except (ValueError, TypeError):
        return {}


def item_extras(raw: Any) -> dict:
    """把 item.extras 的三代键名归一成一套。

    返回值里【同时】保留原始键 —— 归一只是补上规范名，不删历史键。
    这样旧代码读 play 仍然工作，新代码读 play（归一后）也工作。
    """
    d = _load(raw)
    out = dict(d)
    for canon, aliases in _ITEM_ALIASES:
        if out.get(canon) is not None:
            continue
        for a in aliases:
            v = d.get(a)
            if v is not None:
                out[canon] = v
                break
    return out


def block_extras(raw: Any) -> dict:
    """content_block.extras —— 目前只有一个键名体系，保留接口对称。"""
    return _load(raw)


# ── 块的角色（provenance）──
#
# 为什么需要（2026-11-04）：同一件事在四个地方手工表达，各说各的。
# ```
#   rag_core._DEFAULT_EXCLUDED = "subtitle"                    （出池）
#   rag_core._DERIVED = (summary/key_points/insights/audience/seg_summary)
#   server 的 --audience exclude = comment + danmaku
#   rag_core.KIND_WEIGHT（连续系数 0.45~1.0）
# ```
# 四个地方列举同一组 kind，加一个 kind 要改四处 —— 与 sources.py 当年
# 那个「来源类型硬编码在三个模块」是同一个病，而 sources 已经降维成 2 个 role。
#
# 而检索领域对这个维度的标准名是 provenance（metadata filtering 里的一条）：
#   「The attribute that matters most is provenance.」
#
# 命名注意：**不要用 audience 当 provenance 值** —— 因为 content_block.kind
# 里已经有一个 kind 叫 "audience"（观众关注点，828 块），两者同名不同义。
# 所以「观众反应」这个 provenance 叫 reaction。
PROV_PRIMARY = "primary"      # 内容本身：视频说了什么
PROV_CONTEXT = "context"      # 元信息：标题+简介+UP+时长
PROV_REACTION = "reaction"    # 观众反应：评论、弹幕
PROV_DERIVED = "derived"      # 提炼产物：摘要、要点、洞察、段落摘要
# ★ 第四个来源层（2026-11-25 加）：人的判断。
#   此前 annotation 归 derived —— 那是临时口径，语义并不贴：
#     derived 是「机器从已抓到的文本推出来的」，而批注是人亲手写的判断。
#     它的可信度【高于】两者：机器可能推错，源材料可能抓错，
#     而人写了什么就是什么。
#   为什么现在必须分开：rag_core 的 _MIX_PENALTY 会对「derived 且条目无正文」
#     的块乘 0.5。批注若落在无正文条目上，那就会压掉「这库里唯一由人写下的东西」。
#     当前 4 条批注都在有正文的条目上所以走不到，但那是数据的巧合，不是设计。
PROV_HUMAN = "human"           # 人的判断：批注

PROVENANCE = (PROV_PRIMARY, PROV_CONTEXT, PROV_REACTION, PROV_DERIVED)

_PROV_BY_KIND = {
    # 内容本身 —— 唯一该回答「视频讲了什么」的那一层
    "subtitle": PROV_PRIMARY,
    "subtitle_seg": PROV_PRIMARY,
    "body": PROV_PRIMARY,
    # ★ 画面描述也是内容本身，不是提炼产物（2026-11-25）。
    #
    #   它读的是【视频帧】——源材料在那，模型只是转写成文字；
    #   而 summary 读的是「已抓到的文本」，推的是二手结论。
    #
    #   这个区分有实际后果：hybrid() 的 _MIX_PENALTY 会对
    #   「provenance == derived 且条目没有 subtitle/subtitle_seg」的块乘 0.5。
    #   而 visual_desc 恰恰【只】给无正文的条目补 —— 归到 derived 就等于
    #   对着整个条目唯一的内容再压一半，正是那条惩罚想避免的反面。
    "visual_desc": PROV_PRIMARY,
    # 元信息 —— 一层索引用的标题块，覆盖率 100%
    "meta": PROV_CONTEXT,
    # 观众反应 —— UGC，是「别人怎么想」不是「视频说什么」
    "comment": PROV_REACTION,
    "danmaku": PROV_REACTION,
    # 提炼产物
    "summary": PROV_DERIVED,
    "key_points": PROV_DERIVED,
    "insights": PROV_DERIVED,
    "audience": PROV_DERIVED,     # ← 注意：这是 kind 名，provenance 是 derived
    "seg_summary": PROV_DERIVED,
    # ★ annotation 归 derived 是【临时口径，语义并不贴】（2026-11-25 复核）：
    #
    #   批注是【人】写的判断，不是机器提炼的产物 —— 按「derived = 推出来的」
    #   这个定义它不该在这里。而 PROV_PRIMARY 也不对（它不是「视频讲了什么」），
    #   PROV_CONTEXT 也不对（那是元信息，批注是判断）。
    #
    #   真正该有的是第四层 PROV_HUMAN：人的判断既不同于源材料，也不同于
    #   机器产出，而且它的可信度【高于】两者 —— hybrid() 的 _MIX_PENALTY
    #   恰恰会对 derived 乘 0.5，若哪天批注落在无正文的条目上，
    #   那就会压掉「这库里唯一由人写下的东西」。
    #
    #   当前无影响：4 条批注全在 BV1fWupzqEzq 上，而那条有正文，
    #   惩罚分支走不到。所以这次只把口径说清，不引入第四层 ——
    #   加一层要改 provenance_of 的所有消费点（_MIX_PENALTY / health /
    #   评估），那是另一个改动的量级。
    "annotation": PROV_HUMAN,
    "growth": PROV_DERIVED,
}


def provenance_of(kind: str) -> str:
    """一个块属于哪一层。未知 kind 归 derived（保守：不默认成 primary）。"""
    return _PROV_BY_KIND.get(kind or "", PROV_DERIVED)


def provenance_counts(con) -> dict:
    """各 provenance 的块数与条目数 —— health 与评估共用。"""
    out = {}
    for k, n, m in con.execute(
            "SELECT kind, COUNT(*), COUNT(DISTINCT item_uid) FROM content_block "
            "GROUP BY kind"):
        p = provenance_of(k)
        cur = out.setdefault(p, [0, 0])
        cur[0] += n
        cur[1] += m
    return {k: {"blocks": v[0], "items": v[1]} for k, v in out.items()}


# ── 进不进 FTS 的 kind ──
#
# 为什么放这里（2026-11-04）：
#   出池规则（subtitle 不进检索池）此前只在 rag_core._EXCLUDED 里，
#   而 core_schema.add_block 看不到它 —— 于是：
#     向量索引  排除 subtitle ✓
#     FTS       包含 subtitle ✗（244,342 行，占 FTS 的 51%）
#   两个索引用两套口径，而 subtitle 在 FTS 里几乎不被选中
#   （BM25 偏好短文本，而字幕碎片词太少）—— 占空间不干活。
#
# 放 schema/types 是因为 core_schema 与 rag_core 都要用，
# 而 schema 是 floor 层（见 .importlinter 的 schema-is-floor 契约）。
NO_FTS_KINDS = frozenset({"subtitle"})


def in_fts(kind: str) -> bool:
    """这个 kind 该不该进 FTS —— 与「进不进向量索引」同一口径"""
    return kind not in NO_FTS_KINDS
