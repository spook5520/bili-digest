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
_QUOTED = re.compile(r"「([^「」]{3,12})」")
_BOUND = "，。；！？,;!?"

# 挖了等于没挖的词：上下文一猜就中，不构成检索练习
_EN_STOP = {
    "the", "and", "for", "with", "you", "this", "that", "from", "are", "was",
    "video", "bilibili", "bv", "up", "pc", "app", "ok", "vs", "etc", "www",
    "bug", "http", "https", "com", "true", "false", "null",
    # 挖出来也判不了对错：工具里到处是的词，答案没有区分度
    "usb", "star", "config", "github", "reference", "readme", "app", "pc",
    "log", "apply", "issue", "click", "setup", "download", "install", "run",
}
_CN_STOP = {
    "视频", "内容", "作者", "观众", "建议", "问题", "东西", "部分", "情况",
    "方式", "时候", "过程", "地方", "后面", "前面", "这里", "那里", "什么",
    "怎么", "为什么", "可以", "需要", "一个", "这个", "那个", "以及", "包括",
    # 抽出来也判不了对错：太泛，任何一条内容都能套
    "歌词", "结果", "方式", "情况",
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


_DOMAIN = re.compile(
    r"(?i)[a-z0-9][a-z0-9\-]*\.(com|cn|net|org|io|fun|dev|me|top|xyz|app|cc)(?![\w.])")

_URLISH = re.compile(
    r"(?i)(://|www\.|github\.com|pan\.[a-z0-9]+\.[a-z]+"
    r"|[a-z0-9\-]+\.(com|cn|net|org|io|fun|dev|me|app|cc|tv)\b"
    r"|/[a-z0-9_\-]{2,}/)")


def _leak_reason(term: str, prompt: str, title: str):
    """这道题是不是「不可判定」或「答案已经写在题干里」

    依据：
      · Matuschak《cloze deletion prompts seem to produce less understanding》指出
        cloze 的典型退化是「句子里非删除部分把答案说漏了」——
        那时练的是模式匹配，不是回忆。
      · 元分析里 fill-in-the-blank 只在【重复项目】上有收益（Hinze & Wiley 2011），
        所以每道题的答案必须是真需要想一下的，否则连这点收益都没有。

    四类一律不挖（换下一个候选，不是放弃这条要点）：
      1 域名 / URL —— 查得到的东西不该拿来考记忆
      2 标题里已有的词 —— 翻到这页就看见了
      3 答案的片段出现在题干里（"GPD Win Mini" 对 "（微mini）"）
      4 标签式题干（"软件名称与核心功能：____"）—— 等于让读者复述标签值
    """
    low = term.lower()
    # 答案是一句描述（"最还原、有剧情有崔佛"）而不是一个术语：
    # 这种「答案」没有唯一形态，读者无从自判对错
    if re.search(r"[，、；！？,;!?]", term):
        return "phrase"
    if _DOMAIN.search(term) or "/" in term or low.startswith("www"):
        return "domain"
    if title and low in title.lower():
        return "title"
    for tok in re.split(r"[\s./_\-+（）()]+", term):
        if len(tok) >= 3 and tok.lower() in prompt.lower():
            return "prompt"
    # 题干里带链接 / 仓库路径 → 答案是路径片段（"github.com/____/repo"），
    # 复述 URL 不是知识，跳过
    if _URLISH.search(prompt):
        return "url"
    i = prompt.find(MARK)
    if i >= 0:
        for j, ch in enumerate(prompt):
            if ch in "：:" and abs(j - i) <= 2:
                return "label"
        # 括号里挖空（"最大分段得分（____）"）：括号本身在提示「这里是个术语」，
        # 答案形状被说破，剩下只有瞎猜
        # ★ 必须判空："" in "（(" 恒为 True（空串是任何串的子串），
        #   不加 pre and 会把「题干以空位开头」的题全判成括号型 —— 实测这类
        #   占多数（要点常以术语开头），一次误杀就让零题条目从 46 涨到 67。
        pre = prompt[i - 1] if i > 0 else ""
        post = prompt[i + len(MARK)] if i + len(MARK) < len(prompt) else ""
        if pre and pre in "（(":
            return "bracket"
        if post and post in "）)":
            return "bracket"
    return None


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


# 一条要点最多出几题。为什么不是 1：
#   过滤掉「泄漏 / 标签式 / 域名」之后，三成条目掉到 ≤1 题，而
#   J Phys Ther Educ 2024（88 名 DPT 学生，160 道考题，混合效应模型）的实测是
#   「>1 道复习题时表现提升最明显」——1 题够不上显著收益的下限。
#   所以允许同一要点的第二个术语再出一题，代价是要检查两题互不泄露。
PER_POINT = 2


def make_questions(ctx: dict, provided: dict, limit: int = 4) -> list:
    """从要点造自测题：每条要点最多 PER_POINT 题，同一术语全篇只挖一次

    术语须在句里唯一出现 —— 出现两次时补全有多个位置，对错无法判定，
    题就不成题。一条要点若挑不出合格术语，那条就不出题（宁可少，不出废题）。

    分两池：
      clean  题干/标题里都不泄露答案的题
      soft   只因为「答案写在笔记标题里」被降级的题
    soft 只在 clean 凑不满 2 题时用来补剂量 —— 2 是文献里的有效性下限
    （J Phys Ther Educ 2024：>1 道复习题才显著提升），而标题泄露的题仍可答，
    只是送分。宁可送分也不要让整篇笔记没有复习层。

    同一条要点的两题还要互不泄露：先出的答案不能出现在后一题的题干里，
    否则两道题退化成一道。
    """
    blocks = {b["id"]: b for b in ctx.get("blocks") or []}
    topics = provided.get("topics") or []
    title = str((ctx.get("item") or {}).get("title") or "")
    pool = []
    for idx, kp in enumerate(provided.get("key_points") or []):
        text = _kp_text(kp)
        if len(text) < 12:
            continue
        got_terms = []
        for sc, term in _candidates(text, topics):
            if len(got_terms) >= PER_POINT:
                break
            if len(term) < 2 or text.count(term) != 1 or term in got_terms:
                continue
            prompt = _prompt(text, term)
            if not prompt or MARK not in prompt:
                continue
            reason = _leak_reason(term, prompt, title)
            if reason is not None and reason != "title":
                continue
            if any(t.lower() in prompt.lower() for t in got_terms):
                continue
            got_terms.append(term)
            pool.append((sc, idx, term, text, kp, prompt, reason))
    # 判别力强的先出题：分数降序，同分取靠前的要点
    pool.sort(key=lambda x: (-x[0], x[1]))
    clean = [p for p in pool if p[6] is None]
    soft = [p for p in pool if p[6] == "title"]

    used = set()
    out = []

    def _add(item):
        sc, _idx, term, text, kp, prompt, _reason = item
        if term in used or len(out) >= limit:
            return
        if any(q["term"].lower() in prompt.lower() for q in out):
            return
        used.add(term)
        loc = ""
        for cid in _kp_cites(kp):
            loc = _loc(blocks.get(cid))
            if loc:
                break
        out.append({"prompt": prompt, "term": term, "full": text, "loc": loc})

    for it in clean:
        _add(it)
    if len(out) < 2:
        for it in soft:
            _add(it)
            if len(out) >= 2:
                break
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
            # ★ 去掉所有换行与连续空白。
            #   实测（BV1BXZkBFEA8）：一条 quote 里带换行，`> - ` 的前缀只覆盖第一行，
            #   后面几行变成裸文本漂在 callout 外面 —— 在 Obsidian 里渲染成
            #   「折叠块 + 外面一段没人认领的文字」，看起来像数据坏了。
            import re as _re_q
            q = _re_q.sub(r"\s+", " ", q).strip()
            # ★ 过滤「同一小段重复刷屏」的文本。
            #   实测：弹幕块里「爆了」×86 字、「可爱」×88 字 ×4 条，全都进了锚点，
            #   零信息却占掉 callout 的四行。判据是「高频重复单元」：
            #   取前 8 个字，看它们在全文里重复出现的密度；密度过高就是刷屏。
            if len(q) >= 16 and q[:8] and q.count(q[:8]) >= 3:
                continue
            if len(set(q)) <= max(3, len(q) // 12):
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
