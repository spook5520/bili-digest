#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""agenda —— 用「我长期想回答的问题」筛新内容（输出决定输入）

问题从哪来
    库内一期批判「第二大脑」概念的视频（讲《Building a Second Brain》）的提炼
    说得最狠，大意是：只把「以后可能有用」的东西存下来、而没有对应的具体项目，
    那和留在原处没有区别；而对笔记工具的痴迷，往往是对创作困难的一种外在反应
    —— 工具简单，创作难。

    它给的解法是费曼的「12 个最爱问题」：脑中常备 12 个最想解决的问题，
    捕捉时拿它们对照。

    本项目此前缺的正是这一环：open_question 表存在、有入口，但只能由
    synth --questions 从【已有材料】里推出问题 —— 而那样问不出「我该抓什么」，
    因为它只看得见已经抓到的东西。所以补 kb question --add（人登记），
    再用本模块在抓取收尾时拿新内容对照。

判据
    零成本：jieba 分词后算关键词重叠，不调模型、不算向量。
    理由：这一步只用来【提示】，不是排序，误报的代价是用户扫一眼；
    而调一次 LLM 判断每条新内容要花真金白银。

    阈值 min_overlap=2：至少两个实词重合才算沾边。单个词重合太容易
    （「视频」「教程」这种），会把提示变成噪音。
"""

import sys

from bili_digest import paths
from bili_digest.paths import DB


# 泛词表（与 match_content / suggest_from_log 共用一套，避免两处漂移）
_STOP = {
    "问题", "回答", "答案", "视频", "教程", "内容", "方法", "介绍", "分享",
    "什么", "怎么", "如何", "可以", "需要", "一个", "这个", "那个", "自己",
    "我们", "他们", "大家", "东西", "情况", "时候", "地方", "部分", "方面",
    "使用", "进行", "通过", "以及", "而且", "但是", "因为", "所以", "如果",
    "检索", "搜索", "查询",
}


def _tokens(text: str) -> set:
    try:
        from bili_digest.schema.core_schema import has_jieba, _tokenizer
        if has_jieba():
            ws = _tokenizer().lcut(text or "")
        else:
            ws = list(text or "")
    except Exception:
        ws = list(text or "")
    # 只留长度 >= 2 的实词，滤掉标点与单字
    return {w for w in ws if len(w) >= 2 and w.strip()}


def open_questions(con) -> list:
    try:
        return list(con.execute(
            "SELECT id, question FROM open_question WHERE status='open' ORDER BY id"))
    except Exception:
        return []


def match_content(con, item_uids: list, min_overlap: int = 2) -> list:
    """新条目与开放问题的匹配

    返回 [{qid, question, item_uid, title, overlap: [命中词...]}]
    """
    qs = open_questions(con)
    if not qs or not item_uids:
        return []
    qtok = [(r[0], r[1], _tokens(r[1])) for r in qs]   # 问题侧先不动，下面用 _content_tokens 交集

    # ★ 泛词必须滤掉，否则「问题」「回答」「视频」这类词会让任何两条内容都「相关」。
    #   第一次实测就翻车：问题「怎么把 B站收藏变成能回答问题的语料」匹配到了
    #   《【MC】快捷交换模组》，命中词是「回答、问题」—— 两个泛词凑够了
    #   min_overlap=2。修法：用 keyword 表的 df（文档频率）当区分度门槛，
    #   df > 200 的词视为泛词。这与 query_terms 用 IDF 净化查询是同一个思路。
    # 两层过滤，缺一不可：
    #   ① keyword 表里 df > 100 的（"回答" df=133 就属于这层）
    #   ② 显式停用词 —— 因为超高频词（df > max_df_ratio 阈值的那 8 个）根本
    #     不在 keyword 表里，"问题""视频"这类词查不到 df，只能靠词表兜住。
    #   实测：只做 ① 时「回答」仍能凑够 min_overlap=2（另一词是「问题」），
    #   于是问题「怎么把 B站收藏变成能回答问题的语料」匹配到了《MC 快捷交换模组》。
    generic = set(_STOP)
    try:
        generic |= {r[0] for r in con.execute(
            "SELECT term FROM keyword WHERE df > 100")}
    except Exception:
        pass

    def _content_tokens(text: str) -> set:
        return {w for w in _tokens(text) if w not in generic}

    out = []
    ph = ",".join("?" * len(item_uids))
    # item 表没有 desc 列 —— 简介在 extras 这个 JSON 字段里，且不是所有条目都有。
    # 只用 title + summary 当匹配面：两者都有（summary 覆盖 655/1271），
    # 而 extras 要解 JSON、格式随平台变，不值得为一点召回引入这层脆弱性。
    # ★ 正文也要参与匹配（2026-11-01 修）。
    #
    # 原实现只看 title + summary，实测因此断掉两条链路：
    #   ① ASR 转写出来的条目：转写块里有「Frida / hook / onCreate」，
    #      但标题只是《某节课》，summary 是基于「无字幕素材」的旧摘要 →
    #      与问题池一个字都对不上，命中 0 条。
    #   ② 任何「有内容但没提炼」的条目：正文不参与，只有标题能命中。
    # 受控实验（内存库）：同样一条 subtitle_seg 含 Frida/hook，命中从 0 变 1。
    #
    # 成本控制：只对【没有 summary】或【有 ASR 块】的条目去读正文 ——
    # 有提炼的普通条目 summary 已经是内容浓缩，读正文是重复劳动。
    # 每条取前 300 字/段，够覆盖「开场抛出问题」的位置。
    rows = con.execute(
        "SELECT i.uid, i.title, "
        "  (SELECT content FROM derived d WHERE d.item_uid=i.uid AND d.kind='summary') s, "
        "  CASE WHEN (SELECT content FROM derived d WHERE d.item_uid=i.uid "
        "             AND d.kind='summary') IS NULL "
        "         OR EXISTS (SELECT 1 FROM content_block a WHERE a.item_uid=i.uid "
        "             AND a.kind='subtitle_seg' "
        "             AND json_extract(COALESCE(a.extras,'{}'),'$.producer')='asr') "
        "       THEN (SELECT group_concat(substr(b.text,1,300),' ') "
        "               FROM content_block b WHERE b.item_uid=i.uid "
        "               AND b.kind='subtitle_seg') "
        "  END seg "
        "FROM item i WHERE i.uid IN (%s)" % ph, item_uids).fetchall()
    for uid, title, summary, seg in rows:
        toks = _content_tokens(title or "")
        toks |= _content_tokens(summary or "")
        if seg:                       # 只在上面 CASE 判定需要时才有值
            toks |= _content_tokens(seg)
        if not toks:
            continue
        for qid, q, qs_tok in qtok:
            # 问题侧也过同一张泛词表 —— 否则「怎么把…问题」里的「问题」会一直
            # 贡献一个假命中
            hit = (_content_tokens(q) if qs_tok else set()) & toks
            if len(hit) >= min_overlap:
                out.append({"qid": qid, "question": q, "item_uid": uid,
                            "title": title or "", "overlap": sorted(hit)[:6]})
    out.sort(key=lambda x: -len(x["overlap"]))
    return out


def render(matches: list, limit: int = 5) -> list:
    if not matches:
        return []
    L = ["", "  ── 与你登记的问题相关（%d 条）──" % len(matches)]
    seen = set()
    for m in matches:
        if m["qid"] in seen:
            continue
        seen.add(m["qid"])
        L.append("    #%d %s" % (m["qid"], m["question"][:52]))
        same = [x for x in matches if x["qid"] == m["qid"]][:3]
        for x in same:
            L.append("       · 《%s》  命中：%s"
                     % (x["title"][:36], "、".join(x["overlap"][:4])))
        if len(seen) >= limit:
            break
    return L




def _content_tokens(con, text: str) -> set:
    """去掉泛词后的实词集合（与 match_content 同一套门槛）"""
    generic = set(_STOP)
    try:
        generic |= {r[0] for r in con.execute(
            "SELECT term FROM keyword WHERE df > 100")}
    except Exception:
        pass
    return {w for w in _tokens(text) if w not in generic}


def suggest_from_log(con, min_times: int = 3, limit: int = 10) -> list:
    """从查询日志里找「反复问的问题」—— 用户的真实兴趣在这里，不在问题池里

    为什么需要：query_log 记了 140 次查询、40 个不同问题，重复最多的是
    「安卓逆向 hook」35 次、「Frida」14 次、「Frida hook 怎么用」13 次 ——
    用户的真实关注点清清楚楚写在日志里。但问题池里只有 2 条（都是我手工登记的），
    系统从没从使用记录里学过任何东西。

    **这是「输出决定输入」缺的那一环**：问题不该只靠人想，也不该只靠 LLM 从
    已有材料里推（那样问不出「我该抓什么」）—— 还有第三个来源：**人反复在问什么**。

    判据 min_times=3：问一次可能是偶然（比如我测试时连敲的「检索」18 次），
    问三次以上才说明是持续关注。
    """
    # ★ 按归一化键分组（2026-11-25）。原来 GROUP BY question 是精确匹配，
    #   同一件事的几种写法各占一行：实测 frida hook(23) 与 Frida hook(16)
    #   分列两行，合计 39 次的同一件事看起来像两件。
    #   只归一化大小写与空白，不做词集包含合并 —— 后者会把「Frida」吞进
    #   「Frida hook 怎么用」，而这两者可能真是不同的追问。
    _KEY = "LOWER(TRIM(REPLACE(REPLACE(question, '　', ' '), '  ', ' ')))"
    # ★ 排除 agent 与 probe（2026-11-28）。此前这条 SQL 完全不看 actor，
    #   于是「我自己反复查的词」和「人反复问的词」被累加成同一个数：
    #   实测 安卓逆向 hook 35 次里 22 次是 agent、逆向 11 次里 9 次、Frida 24 次里 9 次。
    #   discover 把「Frida hook(42次)」报成用户需求，其中 22 次是系统自己的回声。
    #
    #   保留 unknown：那一列 2026-11-05 才开始写，之前 156 条无法区分执
    #   行者（见 obs.log_query 的说明）。丢掉它们的代价比留着大 —— 那可能是
    #   人在 CLI 里敲的。
    #
    #   为什么不是提高 min_times：agent 每次检索都用同一个词，22 次远超任何阈值。
    # ★ 排序改成「天数优先，次数次之」（2026-11-28）。
    #
    #   原来只按 COUNT(*) 排，把「一次连续查询」排成了「持续关注」：
    #     强化学习  16 次，全在 11-25 04:19–04:45 的 26 分钟内
    #     Frida hook 32 次，散在 42 天的 7 个不同日期里
    #   按次数排，26 分钟内的重试压过 42 天的持续关注。次数衡量的是强度，
    #   天数才衡量「这件事还在不在」。Dots 说的 continue making progress
    #   toward goals，前提是目标跨时间存在 —— 一次会话里的 16 次说明的
    #   恰恰相反：那次没找到，人在反复试。
    #
    #   HAVING 仍按次数（min_times），因为单日高强度也可能真是一次强需求，
    #   只是它不该排在跨月关注前面。
    #
    #   去掉原来的 try/except 静默：schema 对不上是缺陷，不该表现成
    #   「没有反复出现的问题」。ts 与 actor 都是 query_log 建表就有的列。
    rows = con.execute(
        "SELECT MIN(question) AS q, COUNT(*) c, "
        "COUNT(DISTINCT date(ts, 'unixepoch', 'localtime')) d FROM query_log "
        "WHERE question IS NOT NULL AND LENGTH(TRIM(question)) >= 2 "
        "AND (actor IS NULL OR actor NOT IN ('agent', 'probe')) "
        "GROUP BY " + _KEY + " HAVING c >= ? ORDER BY d DESC, c DESC LIMIT ?",
        (min_times, limit)).fetchall()
    existing = set()
    try:
        existing = {r[0] for r in con.execute(
            "SELECT question FROM open_question")}
    except Exception:
        pass

    # 只滤掉【纯停用词】的查询，不套 match_content 的泛词门槛（2026-11-25 修）。
    #
    #   原来这里调 _content_tokens()，而它的判据是「不在 _STOP 且 df <= 100」——
    #   那是为「判断两条内容是否相关」设计的：df 高的词让任何两条都相关，必须滤掉。
    #   但用来判「这句话有没有信息量」就过头了：
    #     安卓逆向 hook  ->  (空)    被滤掉
    #   而它是 query_log 里问得最多的一条（35 次）。「安卓」「逆向」「hook」单独看
    #   都是高频词，可组合起来正是这个人最真实的关注点 —— 滤掉它等于把这个函数
    #   存在的理由滤掉了。
    #
    #   现在只挡 _STOP（「的」「怎么」「什么」这类）。像「检索」这种测试噪音会
    #   露出来（18 次），但那是人可以一眼看穿的，比机器猜「哪个是噪音」可靠。
    out = []
    for q, c, d in rows:
        if not {w for w in _tokens(q) if w not in set(_STOP)}:
            continue
        out.append({"q": q, "n": c, "d": d, "in_pool": q in existing})
    return out


def render_suggest(items: list) -> list:
    if not items:
        return ["  没有反复出现的问题（阈值 3 次）"]
    L = ["", "  ── 你反复在问的（来自 query_log）─────────", ""]
    for x in items:
        mark = "（已在问题池）" if x["in_pool"] else ""
        d = x.get("d", 1)
        # 天数在前：「跨 7 天问了 32 次」和「一天内问了 32 次」不是同一件事
        L.append("  %2d 次 / %2d 天  %s%s" % (x["n"], d, x["q"][:50], mark))
    L.append("")
    L.append("  把这些登记成长期问题，抓取就会按它们排优先级：")
    L.append("    kb question --add \"…\"")
    return L

def main() -> int:
    import argparse
    import sqlite3
    paths.enable_utf8_stdout()
    ap = argparse.ArgumentParser(description="新内容 × 长期问题")
    ap.add_argument("--uids", nargs="*", help="条目 uid；不给则扫最近 50 条")
    a = ap.parse_args()
    con = sqlite3.connect(str(DB))
    con.row_factory = sqlite3.Row
    uids = a.uids or [r[0] for r in con.execute(
        "SELECT uid FROM item ORDER BY saved_at DESC LIMIT 50")]
    m = match_content(con, uids)
    for ln in render(m):
        print(ln)
    if not m:
        print("  （没有与问题池相关的新内容；先 kb question --add 登记几个长期问题）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
