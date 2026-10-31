#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""agenda —— 用「我长期想回答的问题」筛新内容（输出决定输入）

问题从哪来
    库内《小心效率陷阱：为什么你不需要第二大脑或者个人知识库？》
    （bilibili:BV1p7E2zAE9m）的提炼说得最狠：

      「现在存储未来使用」只有在信息能对应到已定义的项目时才成立，
      否则【存进笔记和留在互联网上没区别】。

      对笔记软件的痴迷，本质是对创作困难的一种外在反应 —— 工具简单，创作难。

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
    STOP = {
        "问题", "回答", "答案", "视频", "教程", "内容", "方法", "介绍", "分享",
        "什么", "怎么", "如何", "可以", "需要", "一个", "这个", "那个", "自己",
        "我们", "他们", "大家", "东西", "情况", "时候", "地方", "部分", "方面",
        "使用", "进行", "通过", "以及", "而且", "但是", "因为", "所以", "如果",
    }
    generic = set(STOP)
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
    rows = con.execute(
        "SELECT i.uid, i.title, "
        "  (SELECT content FROM derived d WHERE d.item_uid=i.uid AND d.kind='summary') s "
        "FROM item i WHERE i.uid IN (%s)" % ph, item_uids).fetchall()
    for uid, title, summary in rows:
        toks = _content_tokens(title or "")
        toks |= _content_tokens(summary or "")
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


def main():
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
