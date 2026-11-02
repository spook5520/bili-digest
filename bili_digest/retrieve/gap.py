#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""缺口判定 —— 库里「缺的是哪一类东西」

为什么需要它（从库内到库外的桥）：

    有了 kb_discover 之后，能知道「B站上有什么、我库里没有」。
    但那只是把 B站搜索框搬进来 —— **它不知道用户缺的是哪一块**。

    真正的顺序应该是：
        用户问「安卓逆向 hook 怎么实现」
          ↓
        库里 3 期，都是讲环境 / 讲 Root，没有「怎么 hook」
          ↓
        这个缺口（「缺步骤类内容」）才是去 B站搜的理由
          ↓
        定向搜到那套 278 集的，告诉用户「你的库缺的是这个」

    现在做的是「先搜 B站再看有没有用」。这个模块把顺序反过来。

判据的来由（2026-11-02 实测四条查询）：

    查询                         intent  top10 块类型                           有步骤类的条目
    安卓逆向 hook 怎么实现        how     seg_summary2/subtitle_seg2/...          3
    RAG 增量更新怎么实现          how     summary2/key_points2/comment3/...       1
    Frida 是什么                  what    meta3/summary2/...                      1
    卡塔兰数                     other   subtitle_seg 10                         1

    **「有步骤类内容的条目数」是最锋利的一个数**：3 和 1 是质变，
    而不是「命中 8 条还是 10 条」那种量变。
    RAG 增量更新那条只有 1 个条目有步骤 —— 而那两条正是 16 块和 9 块的薄壳。
"""

from __future__ import annotations

# 步骤类：能回答「怎么做」
STEP_KINDS = ("subtitle_seg", "seg_summary")
# 元数据层：永远不含论证，不能算「有内容」
META_KINDS = ("meta",)
# 讨论层：别人提到过，不是「有人讲过」
CHAT_KINDS = ("comment", "danmaku", "audience", "annotation")

# 阈值。
#
# 「有步骤类内容的条目数 ≤ 1」= 缺步骤。依据：实测「够」的那条是 3 个条目，
# 「薄」的那条是 1 个 —— 只有 1 个条目时，「这件事怎么做的」只有一个说法，
# 没有交叉验证，也没有对照。
STEP_MIN_ITEMS = 2

# 「命中条目总块数」低于这个数 = 内容太薄。依据：RAG 增量更新那两条是 16 块 / 9 块，
# 而正常视频提炼后是 100~1000 块（Princeton 那门课 802 块）。
THIN_BLOCKS = 30

# 每个缺口该去 B站搜什么（查询词形态，不是具体账号）。
# 之所以给「形态」而不是固定串：缺的是「这一类」，不是「这一条」。
SUGGEST = {
    "缺步骤": "{topic} 教程 实战 完整",
    "缺内容": "{topic} 原理 讲解",
    "缺对照": "{topic} 对比 区别 选型",
    "太薄": "{topic} 系统 课程 全集",
}


def analyse(con, question: str, hits: list, intent: str,
            hc_no: bool = False, hc_why: str = "") -> dict:
    """判库里缺什么。返回 {gaps: [...], stats: {...}}

    hc_no / hc_why 由调用方从 coverage.has_content 传入 ——
    不在这里重算：覆盖率是 coverage.py 的单一真相源，重复实现会分叉。

    gaps 里每项：{type, why, suggest}
    """
    by_uid = {}
    for h in hits or []:
        u = h.get("item_uid")
        if u:
            by_uid.setdefault(u, []).append(h)

    step_uids = {u for u, hs in by_uid.items()
                 if any(h.get("kind") in STEP_KINDS for h in hs)}
    chat_only = [u for u, hs in by_uid.items()
                 if all(h.get("kind") in CHAT_KINDS + META_KINDS for h in hs)]

    # 每个命中条目的总块数（判断「薄不薄」）
    blocks_of = {}
    for u in by_uid:
        try:
            blocks_of[u] = con.execute(
                "SELECT COUNT(*) FROM content_block WHERE item_uid=?", (u,)).fetchone()[0]
        except Exception:
            blocks_of[u] = 0

    gaps = []

    if intent == "how" and len(step_uids) < STEP_MIN_ITEMS:
        gaps.append({
            "type": "缺步骤",
            "why": "问的是「怎么做」，但只有 %d 个条目有步骤类内容（少于 %d 个）"
                   % (len(step_uids), STEP_MIN_ITEMS),
            "suggest": SUGGEST["缺步骤"],
        })

    if chat_only and len(chat_only) == len(by_uid) and by_uid:
        gaps.append({
            "type": "缺内容",
            "why": "命中的 %d 个条目都只有评论/弹幕/标题，没有正文 —— 那是「别人提到过」，不是「有人讲过」"
                   % len(chat_only),
            "suggest": SUGGEST["缺内容"],
        })

    if intent == "which" and len(by_uid) <= 1:
        gaps.append({
            "type": "缺对照",
            "why": "问的是「哪个好 / 有什么区别」，但库里只命中 %d 个条目，没有可对照的两方"
                   % len(by_uid),
            "suggest": SUGGEST["缺对照"],
        })

    # ★ 一致性修正（2026-11-02 实测发现）：
    #   「Windows 精简版」has_content=**no** 但 gaps=**[]** —— 两个判据打架。
    #   原因：coverage 按「实义词命中率」判（1/2 不承载主题），
    #   而这里「缺内容」按「chat_only 条目占比」判（8/9，不到 100%）→ 不触发。
    #   调用方看到 has_content=no 却没有任何建议，比判错更糟。
    #   规则：coverage 说 no → 至少给「缺内容」。
    if hc_no and not gaps:
        gaps.append({
            "type": "缺内容",
            "why": "词面覆盖率判定不承载主题（%s），而命中的内容块也以评论/标题为主"
                   % (hc_why or "实义词命中不足"),
            "suggest": SUGGEST["缺内容"],
        })

    thin = [u for u, n in blocks_of.items() if n < THIN_BLOCKS]
    if thin and len(thin) == len(by_uid) and by_uid:
        gaps.append({
            "type": "太薄",
            "why": "命中的 %d 个条目块数都低于 %d（实测正常提炼后是 100~1000 块，薄的只有 9~16 块）"
                   % (len(thin), THIN_BLOCKS),
            "suggest": SUGGEST["太薄"],
        })

    return {
        "gaps": gaps,
        "stats": {
            "items": len(by_uid),
            "with_steps": len(step_uids),
            "chat_only": len(chat_only),
            "blocks": blocks_of,
        },
    }
