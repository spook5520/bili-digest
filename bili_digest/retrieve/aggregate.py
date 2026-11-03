"""评论聚合 —— 回答「观众怎么看」这类问题

为什么需要它：实测两条问题「观众怎么看这个结论」「观众对统计口径的质疑」
在 kb_search 里 hits 都是 8~10 条。检索不是没返回东西，它返回了 10 条 ——
但那是「某条评论说了句相关的话」，不是「观众整体的看法」。

**这不是检索坏了，是检索在回答另一个问题。**
意图分类里 Analytical 那条的括注说得很准：
  「aggregational / structured analytics」
  「favors broad structured recall over top-k semantic」

原料够：库里 152250 个 comment 块。只是没人拿它们做聚合。

判决要过两道：
  ① 先按【评论类型】分，不是按立场分 ——
     实测词典法判立场有 60% 判不出（「补充经历」类既非正也非负，但有信息量），
     而类型是能用结构特征判的：长度 / 是否含第一人称经历 / 是否含问句。
  ② 代表性按【类型 × 赞数】双轴取，不是只按赞数 ——
     实测按赞数取的前 3 条全是「经历补充」，不是「立场表达」。
     赞数高 ≠ 立场代表性，它等于「大家觉得这条有用」。
"""
import sys, json, re, sqlite3
from collections import Counter

# 评论类型判据（结构特征，不用模型）
_EXPERIENCE = re.compile(r"我(当年|以前|之前|做过|参与|用过|也|遇到)|亲身|经历过|干过|从事")
_QUESTION = re.compile(r"[?？]$|请问|想问|求问")
_OPINION = re.compile(r"(太|很|真|特别)(好|差|烂|棒|对|错)|(不|没)(对|用|行|好)|支持|反对|赞|扯|离谱|胡说|笑死")


def _kind(text):
    t = (text or "").strip()
    if _QUESTION.search(t):
        return "提问"
    if _EXPERIENCE.search(t):
        return "经历补充"
    if _OPINION.search(t):
        return "立场表达"
    if len(t) >= 120:
        return "长评"
    return "短评"


def aggregate_comments(con, item_uid, per_kind=1, max_chars=90):
    """把一条目的评论按类型聚合，每类取赞数最高的一条

    返回 {"total": N, "kinds": {类型: 数量}, "picks": [(类型, 赞, 文本)]}
    item_uid 为 None 时聚合全库（跨条目）。
    """
    where = "kind='comment'"
    args = ()
    if item_uid:
        where += " AND item_uid=?"
        args = (item_uid,)
    rows = con.execute(
        "SELECT text, weight FROM content_block WHERE " + where, args).fetchall()
    if not rows:
        return {"total": 0, "kinds": {}, "picks": []}
    kinds = Counter()
    by_kind = {}
    for r in rows:
        t = r["text"] or ""
        k = _kind(t)
        kinds[k] += 1
        w = r["weight"] or 0
        if k not in by_kind or w > by_kind[k][0]:
            by_kind[k] = (w, t)
    picks = []
    for k, (w, t) in sorted(by_kind.items(), key=lambda x: -x[1][0])[:per_kind * 3]:
        clean = " ".join(t.split())[:max_chars]
        picks.append((k, int(w), clean))
    return {"total": len(rows), "kinds": dict(kinds), "picks": picks}