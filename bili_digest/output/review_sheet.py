#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
review_sheet —— 把一篇笔记重组为「可复习」的形态

为什么不是换个排法：
    现有笔记的每一段（摘要 / 要点 / 洞察 / 证据）都在给答案，读者全程处在
    识别态（recognition）—— 看着眼熟，合上笔记就说不出来。复习要的是提取态
    （retrieval）：答案必须先不可见，人才会真的去回想。所以这一层不复制任何
    已有段落，只做三件现有笔记做不到的事：

    ① 遮挡：自测题的题干写进 callout 标题，答案在折叠体里。收起时只看得见题。
       这一条不靠排版，靠「默认不可见」——答案摊开的复习稿无效。
    ② 挖空：把要点里判别性最强的术语（型号 / 数字 / 专名）替成 ____，
       让「补全」成为一个可判定的动作，而不是又读一遍要点。
    ③ 回跳：每个答案挂原视频时间戳（或原文引用）。卡壳时一秒回到原话 ——
       这是本库独有的能力（210 条字幕时间轴），纯笔记工具给不了。

    分层三档，与渐进式摘要同构：一句（最抽象）→ 自测（提取）→ 锚点（原文）。
    更细的层指回正文段落，不复制内容 —— 同一段话印三遍的「分层」是排版，不是分解。

不进入人写的区域：
    本模块不产出「我的思考」标记（obsidian_out._merge_user_notes 按该标记做
    正则提取），所以重导不会冲掉批注。
"""

import re

MARK = "____"

# 专名候选。顺序有意义：
#   _PHRASE 两个大写词连写的复合专名（VMware Workstation）
#   _MODEL  带编号的型号（Type 1 / Type 1.5）
#   _ALNUM  数字开头的标识符（8Store / 3T3R / 5G）
#   _LATIN  普通技术标识符（KVM / Hyper-V / GPUPV / AP）
_PHRASE = re.compile(r"[A-Z][A-Za-z0-9.+#_\-]*(?:[ ][A-Z][A-Za-z0-9.+#_\-]*)+")
_MODEL = re.compile(r"[A-Za-z]+[ ]\d+(?:\.\d+)?(?![\d.]|\s?%)")
_ALNUM = re.compile(r"(?<![A-Za-z0-9./])[0-9][A-Za-z0-9.+#_\-]*[A-Za-z][A-Za-z0-9.+#_\-]*")
_LATIN = re.compile(r"[A-Za-z][A-Za-z0-9.+#_\-]{1,}")
_PCT = re.compile(r"\d+(?:\.\d+)?%")
_QUOTED = re.compile(r"「([^「」]{2,12})」")
_BOUND = "，。；！？,;!?"

# 挖了等于没挖的词：上下文一猜就中，不构成检索练习
_EN_STOP = {
    "the", "and", "for", "with", "you", "this", "that", "from", "are", "was",
    "video", "bilibili", "bv", "up", "pc", "app", "ok", "vs", "etc", "www",
    "bug", "http", "https", "com", "true", "false", "null",
}
_CN_STOP = {
    "视频", "内容", "作者", "观众", "建议", "问题", "东西", "部分", "情况",
    "方式", "时候", "过程", "地方", "后面", "前面", "这里", "那里", "什么",
    "怎么", "为什么", "可以", "需要", "一个", "这个", "那个", "以及", "包括",
}
# 以这些字开头的分句缺主语，单独成题没有信息量，要向前并一句
_FUNC_HEAD = "是而并为要对把被与和的了在从由把以之地得即再又"


def _first_sentence(text: str, limit: int = 72) -> str:
    """摘要的第一句 —— 渐进式摘要的最抽象一层

    取到第一个句号为止；没有句号或过长时截断。不重新生成摘要：
    重写要一次模型调用，而首句本来就是写摘要的人挑过的「最重要的一句」。
    """
    s = (text or "").strip().replace("\n", " ")
    if not s:
        return ""
    cut = len(s)
    for ch in "。！？":
        i = s.find(ch)
        if 0 <= i < cut:
            cut = i + 1
    s = s[:cut].strip()
    if len(s) > limit:
        s = s[:limit].rstrip() + "……"
    return s


def _latin_terms(text: str) -> list:
    """英文/型号候选：[(start, term, score)]

    复合专名要先于单词匹配，否则 "VMware Workstation" 会被拆成两个纯词，
    挖掉后半个只剩 "VMware ____ 理论上介于…" —— 题干看着完整，答案却唯一
    可猜（就是后面那个词），题就废了。同样 "8Store" 不能拆成 "Store"。
    """
    out = []
    taken = []

    def free(a, b):
        return not any(a < y and x < b for x, y in taken)

    for m in _PHRASE.finditer(text):
        if not free(m.start(), m.end()):
            continue
        taken.append((m.start(), m.end()))
        out.append((m.start(), m.group(0), 4 if len(m.group(0)) >= 6 else 3))
    for m in _MODEL.finditer(text):
        if not free(m.start(), m.end()):
            continue
        taken.append((m.start(), m.end()))
        out.append((m.start(), m.group(0), 4))
    for m in _ALNUM.finditer(text):
        if not free(m.start(), m.end()):
            continue
        taken.append((m.start(), m.end()))
        out.append((m.start(), m.group(0), 4))
    for m in _LATIN.finditer(text):
        if not free(m.start(), m.end()):
            continue
        t = m.group(0).strip(".-_")
        if len(t) < 3 or t.lower() in _EN_STOP:
            continue
        taken.append((m.start(), m.end()))
        # 大写开头 / 含数字 / 含连字符 / 足够长 —— 才是专名而不是普通词
        score = 3 if (t[0].isupper() or any(c.isdigit() for c in t)
                      or "-" in t or len(t) >= 5) else 2
        out.append((m.start(), t, score))
    return out


def _candidates(text: str, topics: list) -> list:
    """一处文本里所有可挖的术语，按分数降序、同分长的优先"""
    cand = []
    for _pos, t, sc in _latin_terms(text):
        cand.append((sc, t))
    for m in _PCT.finditer(text):
        cand.append((4, m.group(0)))
    for m in _QUOTED.finditer(text):
        cand.append((3, m.group(1)))
    for t in topics or []:
        t = str(t).strip()
        if 2 <= len(t) <= 6 and t not in _CN_STOP and t in text:
            cand.append((1, t))
    seen = set()
    out = []
    for sc, t in sorted(cand, key=lambda x: (-x[0], -len(x[1]))):
        if t in seen:
            continue
        seen.add(t)
        out.append((sc, t))
    return out


def _prompt(text: str, term: str, limit: int = 72) -> str:
    """含 term 的题干（术语替成 ____）

    分句起点是虚词或过短时向前并一句：把 "是 ____ 中损耗最低" 补成
    "KVM 采用半虚拟化方案……是 ____ 中损耗最低"。缺主语的题干不是线索，是残句。
    """
    i = text.find(term)
    if i < 0:
        return ""
    bounds = [j for j, ch in enumerate(text) if ch in _BOUND]
    left = max([b + 1 for b in bounds if b < i], default=0)
    right = min([b for b in bounds if b >= i + len(term)], default=len(text))
    if left > 0 and (text[left] in _FUNC_HEAD or (right - left) < 10):
        prev = [b + 1 for b in bounds if b < left - 1]
        if prev:
            left = max(prev)
    seg = text[left:right].strip()
    if left > 0:
        seg = "…" + seg
    if len(seg) > limit:
        k = seg.find(term) if term in seg else 0
        half = max((limit - len(term)) // 2, 10)
        a = max(k - half, 0)
        b = min(k + len(term) + half, len(seg))
        seg = ("…" if a else "") + seg[a:b] + ("…" if b < len(seg) else "")
    return seg.replace(term, MARK, 1)


def _find_by_text(blocks: list, quote: str, min_len: int = 8):
    """按引文内容回查块 —— 引用里的块 ID 会失效，原话不会

    块被 seg_boundary 重建过（DELETE + 重插），derived.cites 里存的旧 ID 指不到
    任何块了。实测 238 条有引用的条目里 49% 至少一条失效；而 cites 里的 quote
    是写引用时抄下来的原话，按它做一次同条目内的文本匹配，能把时间戳找回来 ——
    复习时「卡住回跳原视频」依赖的正是这个时间戳。
    """
    q = (quote or "").strip()
    if len(q) < min_len:
        return None
    best, best_score = None, 0
    for b in blocks:
        if b.get("offset_sec") is None:
            continue
        t = str(b.get("text") or "").strip()
        if len(t) < min_len:
            continue
        # 命中越具体越好：长块里包含整句，比短块被整句包含更可信
        score = len(q) if q in t else (len(t) if t in q else 0)
        if score > best_score:
            best, best_score = b, score
    return best


def _loc(block) -> str:
    """证据块定位串：有 offset_sec 才能回跳原视频"""
    if not block:
        return ""
    off = block.get("offset_sec")
    if off is None:
        return ""
    m, s = divmod(int(off), 60)
    return "`%02d:%02d`" % (m, s)


def _kp_text(kp) -> str:
    if isinstance(kp, dict):
        return str(kp.get("point") or "").strip()
    return str(kp or "").strip()


def _kp_cites(kp) -> list:
    from bili_digest.distill import extract as _ex
    if isinstance(kp, dict):
        return _ex.cite_ids(kp.get("cites"))
    return []


def make_questions(ctx: dict, provided: dict, limit: int = 4) -> list:
    """从要点造自测题：一条要点最多一题，同一术语全篇只挖一次

    术语须在句里唯一出现 —— 出现两次时补全有多个位置，对错无法判定，
    题就不成题。一条要点若挑不出合格术语，那条就不出题（宁可少，不出废题）。
    """
    blocks = {b["id"]: b for b in ctx.get("blocks") or []}
    topics = provided.get("topics") or []
    pool = []
    for idx, kp in enumerate(provided.get("key_points") or []):
        text = _kp_text(kp)
        if len(text) < 12:
            continue
        best = None
        for sc, term in _candidates(text, topics):
            if len(term) < 2 or text.count(term) != 1:
                continue
            best = (sc, term)
            break
        if not best:
            continue
        pool.append((best[0], idx, best[1], text, kp))
    # 判别力强的先出题：分数降序，同分取靠前的要点
    pool.sort(key=lambda x: (-x[0], x[1]))

    used = set()
    out = []
    for sc, _idx, term, text, kp in pool:
        if term in used or len(out) >= limit:
            continue
        prompt = _prompt(text, term)
        if not prompt or MARK not in prompt:
            continue
        used.add(term)
        loc = ""
        for cid in _kp_cites(kp):
            loc = _loc(blocks.get(cid))
            if loc:
                break
        out.append({"prompt": prompt, "term": term, "full": text, "loc": loc})
    return out


def _anchors(ctx: dict, provided: dict, limit: int = 4, min_len: int = 10) -> list:
    """原文锚点：引用原话 + 时间戳

    用 cites 里的 quote 而不是块正文：块被重建过，ID 会失效（实测 49% 的
    引用已找不到块），而 quote 是写引用时抄下来的原话，不随块重建消失。
    有时间戳的排前面 —— 锚点的用处是「一秒回到原话」，回不去的只是又一句摘录。
    """
    blist = ctx.get("blocks") or []
    blocks = {b["id"]: b for b in blist}
    seen = set()
    cand = []
    from bili_digest.distill import extract as _ex
    sources = list(provided.get("insights") or []) + list(provided.get("key_points") or [])
    for src in sources:
        if not isinstance(src, dict):
            continue
        raw = src.get("cites")
        for cid in _ex.cite_ids(raw):
            q = ""
            if isinstance(raw, list):
                for c in raw:
                    if isinstance(c, dict) and c.get("id") == cid:
                        q = str(c.get("quote") or "").strip()
                        break
            b = blocks.get(cid)
            if not q and b:
                q = str(b.get("text") or "").strip()
            # 指针失效、或指到的块没有时间轴（评论 / 弹幕之外的派生物），
            # 再按引文回查一次 —— 锚点的用处是跳回视频，没有时间戳等于没有
            if (b is None or b.get("offset_sec") is None) and q:
                nb = _find_by_text(blist, q)
                if nb is not None:
                    b = nb
            if len(q) < min_len or q in seen:
                continue
            seen.add(q)
            loc = _loc(b)
            cand.append((0 if loc else 1, loc, q[:120]))
    cand.sort(key=lambda x: x[0])
    hot = [c for c in cand if c[0] == 0][:limit]
    cold = [c for c in cand if c[0] == 1][:2]
    # 同一段落最多留两句：段落块常 30~120 秒，同一个时间戳挂三条只是重复
    out = []
    per_loc = {}
    for _k, loc, q in hot + cold:
        if loc:
            per_loc[loc] = per_loc.get(loc, 0) + 1
            if per_loc[loc] > 2:
                continue
        out.append((loc, q))
    return out


def build_review_section(ctx: dict, provided: dict) -> list:
    """复习段的 Markdown 行（不含二级标题）

    三层：一句 → 自测 → 锚点。任一层没材料就不出，不硬撑空标题 ——
    空壳条目（592 条无内容块）不该出现一个什么都答不了的「复习」段。
    """
    body = []
    one = _first_sentence(provided.get("summary") or "")
    if one:
        body += ["> [!abstract] 一句（先只看这句）", "> " + one, ""]

    qs = make_questions(ctx, provided)
    if qs:
        body += ["**自测 %d 题**　先自己想，想不起来再展开。" % len(qs), ""]
        for i, q in enumerate(qs, 1):
            body.append("> [!question]- %d. %s" % (i, q["prompt"]))
            tail = ("　" + q["loc"]) if q["loc"] else ""
            body.append("> 答案：**%s**%s" % (q["term"], tail))
            if q["full"]:
                body.append("> 原句：%s" % q["full"])
            body.append("")

    an = _anchors(ctx, provided)
    if an:
        body.append("> [!quote]- 原文锚点（卡壳时对照）")
        for loc, q in an:
            body.append("> - " + ((loc + " ") if loc else "") + q)
        body.append("")

    while body and not body[-1].strip():
        body.pop()
    if not body:
        return []
    # 用法一行，说明这条路怎么走 —— 没有它，折叠块会被当成装饰
    head = ["*看一句 → 答自测 → 卡住看锚点 → 要细节再往下读。"
            "批量抽查走 `kb quiz --due`（FSRS 排程）。*", ""]
    return head + body
