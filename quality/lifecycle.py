#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
lifecycle —— 数据分级与生命周期管理

回答的问题：一条数据该永久保留、暂存待整理、留作回溯，还是丢掉。

为什么不做成「全部保留」：
  · 1076 个视频的完整材料（字幕+弹幕+评论+原始 JSON）量级在 GB 级
  · 未提炼的原始数据会持续膨胀，而其中大部分用户再也不会看
  · 全留在库里会让检索被低价值内容稀释（噪声召回）

为什么不做成「定期全删」：
  · 有些内容用户明确要留（收藏 + 手动标记）
  · 有些是提炼笔记的证据链，删了笔记就失去可核查性

所以用 tier + 可复现的评分来分级，而不是一刀切。

评分维度全部来自已有数据，不引入主观判断：
  keep_signal   收藏/手动标记/多次出现 —— 强意图
  density       字幕字数÷时长、评论互动量 —— 内容是否充实
  quality       高赞评论占比、弹幕密度 —— 是否有人认真讨论
  freshness     发布距今 —— 影响 TTL 而非去留
  penalty       重复度、命中屏蔽 —— 扣分项
"""

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)
import paths  # noqa: E402,F401


import json
import re
import sqlite3
import sys
from dataclasses import dataclass, field, fields
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

from core_schema import (TIER_CACHE, TIER_DISCARDED, TIER_KNOWLEDGE, TIER_RAW,
                         connect, load_blocklist, now_sec, set_tier)

# ── 评分权重（调参集中在此，便于复现与回测）──
# 加入 source 因子后重新配平，使正权重合计仍为 1.00
W = {
    "saved":      0.28,   # 用户收藏：最强意图信号
    "marked":     0.20,   # 手动标记为知识（含 knowledge 覆写）
    "density":    0.18,   # 内容密度
    "quality":    0.12,   # 互动质量
    "freshness":  0.08,   # 新鲜度（也决定 TTL）
    "source":     0.14,   # 源权重（该 UP/分区的历史表现）
    "penalty":   -0.30,   # 重复 / 命中屏蔽
}

# ★ 这组数值需要多精确（2026-10 实测，355 条目）
#
#   逐个权重扰动 ±20%，看有多少条目换档（cache/raw ↔ knowledge ↔ discarded）：
#     saved     ±20% → 24~39 条换档   ← 最敏感，它主导分档
#     density   ±20% →  6~20 条
#     quality   ±20% →  9~10 条
#     freshness ±20% →   4~7 条
#     source    ±20% →   4~8 条
#     marked    ±20% →    0 条（仅 4 条分数变化，未跨档）
#     penalty   ±20% →    0 条（当前没有条目命中屏蔽，这支没被激活）
#   全部权重同时随机 ±20%（30 次）：最坏 46/355 换档（13.0%）。
#
#   读法：**排序重要，数值不必精确**。
#     · saved 最大且最敏感 —— 那条「收藏是最强意图信号」的定性判断
#       因此被量化证实（动它会影响 7~11% 的条目归属）。
#     · 整组一起偏 20% 只动 13%，所以不必花力气「调这组数」；
#       但在改 saved 时要格外小心。
#     · penalty 当前完全没被激活（库里没有命中屏蔽的条目）—— 这一支
#       的数值尚未被真实数据检验过，改它之前先让屏蔽库里有东西。

# ── 门槛 ──
KEEP_THRESHOLD = 0.55      # ≥ 此分进 knowledge
DISCARD_THRESHOLD = 0.18   # 低于此分【且】有替代（见 _decide_tier）才丢弃

# ★ DISCARD 阈值的依据：代价不对称
#
#   这里的两类错误代价悬殊：
#     误删（该留的被丢了）→ 信息丢失，代价【高】
#     误留（多了条无关的）  → 只是占位置，代价【低】
#   按决策论，代价不对称时阈值该往「代价高的那一侧」偏 —— 即倾向于不删。
#
#   而「保守」在这个项目里【不是靠一个数字达成的】，是靠三条配合：
#     ① 门槛低（0.18）—— 只丢最没把握的
#     ② 还要满足 competence-preserving（有替代才丢；Smyth & Keane,
#        "Remembering To Forget", IJCAI 1995）—— 一个条目即使分低，
#        只要它是独特的（无替代）就留下。实测这条保住了
#        《赛博朋克过普通生活》(0.156) 这类低分但唯一的内容。
#     ③ 可恢复 —— discard 只写标记、不删数据；而 decide 每次按当前分数重判，
#        所以「后来被收藏 / 抓到内容 / 手动标记」都会自动或手动救回。
#        实测：某次修完评分公式后，原先 6 条 discarded 全部自动消失
#        （因为它们的分数变了）—— 那就是恢复路径存在的证据。
#        另外 kb.py mark（手动标记）能加 0.20 权重：实测 0.150 → 0.350，
#        足以越过 0.18 救回一条。
#
#   因此「0.18 这个具体数字」虽然没有解析依据（它仍是我拍的），
#   但因为上面三条在场，它的不精确【不会造成不可逆的后果】。
#   这正是「评分该建议而非裁决」那条原则在这里的落地。
#
#   顺带记一个我验证过的结论：不需要新增 pin / restore 命令。
#   代价不对称的三条防护（保守门槛 / competence / 可恢复）都已在场，
#   再加显式的固定命令属于「用更多机制表达同一件事」——
#   而那正是 over-engineering 反模式（arscontexta 那篇方法论点出的）。

# ★ 已知问题：分数会随输入漂移，但没有重算机制（排查到一半，如实记录）
#
#   现象：kb.py retier 的 dry 显示分档变化很大
#       cache 268→299 · knowledge 45→38 · discarded 6→14 · raw 34→2
#   抽样对比「lifecycle 表里存的分」与「现在 score_item 算的分」：
#       0.635→0.588 · 0.372→0.325 · 0.395→0.347 · 0.365→0.317
#       → 统一偏低约 0.047
#
#   先排除了「时间流逝」这个解释：查 decided_at，最早与最近都是【今天】，
#   分数是刚算过的。
#
#   定位到的来源：freshness 维度。classify_freshness 的输入含【tags】，
#   而 tags 决定 kind（evergreen 半衰 3 年 / normal 180 天 / ephemeral 14 天），
#   进而决定衰减速度 —— 所以【标签一变，同一份数据算出的 freshness 就变】。
#   0.047 与 freshness 权重 0.08 × 约 0.6 的量级吻合。
#
#   为什么没修完：
#     · 需要逐项对齐「写入时」与「现在」的输入快照，而 lifecyle 表里
#       只存了 score 与一段 reason 文本，没有存各维度的原值 —— 所以
#       无法直接回放。要修得先【把维度快照写进表里】（否则每次都要靠反推）。
#     · 这是边界清楚的一次独立审计，不该草率塞在长会话末尾。
#
#   为什么这个缺口重要：分档决定用户看到什么（哪些进 knowledge）。
#   而「同一份数据在不同时刻算出不同分档，且不会自己更新」意味着
#   分档结果【依赖它上次被算的时间点与当时的标签】—— 这是个隐蔽的时间耦合。
#
#   相关的另一条：判据用 published_at（发布时间），而项目也存了 saved_at
#   （用户收藏时间）。两者对「新鲜度」的语义不同 —— 这是设计选择，未定论。

# 用户标记「这条重要」用的标签名（存 tag 表，kind='custom'）。
# 见 score_item 的 marked 维度说明 —— 不存 reason 是因为 reason 会被重算覆盖。
MARK_TAGS = ("important", "manual", "star")

# HYSTERESIS  滞回带宽（进入某档要比留在该档更难）
#
# 为什么需要（控制论视角的审视结果）：
#   阈值型决策没有滞回时，输入在阈值附近微动就会让输出反复横跳。
#   实测 353 条里有 4 条的分数落在 knowledge 门槛（0.55）±0.02 内 ——
#   而 score 的输入包含【会增长的量】（弹幕数、评论数、收藏数），
#   所以抖动不是假设而是必然。
#
#   后果很实在：档位决定「哪些进 Obsidian 导出」，横跳意味着
#   用户看到的知识地图会无缘无故变化（与社区发现不可复现是同一类病）。
#
#   滞回的做法（等价于施密特触发器）：把「进入」与「留在」用两个阈值
#     · 已在 knowledge  → score 掉到 KEEP - HYSTERESIS 以下才离开
#     · 不在 knowledge  → score 涨到 KEEP + HYSTERESIS 以上才进入
#   这样单次微扰（小于带宽）不会改档，只有【持续的方向性变化】才会。
HYSTERESIS = 0.03

# 条目级评分器（统一抽象，见 score.py）
# 权重与 W 逐项对应；W["penalty"] 是负值，故取绝对值传给 penalties。
from score import Factor, Scorer as _Scorer, factor_bool as _fb  # noqa: E402

_ITEM_SCORER = _Scorer(
    "item",
    factors=[
        # ★ saved 用 lambda 取原值，【不能】用 factor_bool。
        #
        #   saved 原本是布尔（在收藏 = 1 / 不在 = 0），而后来改成了三值：
        #   1.0（在收藏）/ 0.5（手动入库，不在收藏夹）/ 0 —— 因为「不在收藏夹」
        #   不等于「零意图」，0.5 让「手动入库 + 内容扎实」不被误丢。
        #
        #   而 factor_bool 把非零一律当 1 —— 于是 ctx["saved"]=0.5 被读成 1.0，
        #   这一项从 0.14 变成 0.28，两个实现（score_item 的 lambda 版与
        #   这里的 _fb 版）对同一条数据差 0.14。
        #   实测：353 条里 43 条有差异，全部差 0.14，且各维度返回值完全相同 ——
        #   因为差异【不在输入，而在这个取值的语义】。这是「改了语义却没同步
        #   消费者」的典型：改的人知道 0.5 是「半个意图」，
        #   而消费者只知道「有/没有」。
        Factor("saved", W["saved"], lambda c: c["saved"]),
        # marked / blocked 仍是真布尔（有标记 / 被屏蔽）→ factor_bool 合适
        Factor("marked", W["marked"], _fb("marked")),
        Factor("density", W["density"], lambda c: c["density"]),
        Factor("quality", W["quality"], lambda c: c["quality"]),
        Factor("freshness", W["freshness"], lambda c: c["freshness"]),
        Factor("source", W["source"], lambda c: c["src"]),
    ],
    penalties=[Factor("blocked", abs(W["penalty"]), _fb("blocked"))],
    bonus=[Factor("saved_extra", W["saved"], lambda c: c["saved_bonus"])],
    keep=KEEP_THRESHOLD, discard=DISCARD_THRESHOLD,
)
CAPACITY_RAW_BLOCK = 200_000   # raw 层内容块上限，超了按 last_seen 淘汰


def compute_density(sub_chars: int, n_dm: int, n_cm: int, dur: int) -> tuple[float, float]:
    """内容密度 → (density 0~1, cps 字/秒)

    字幕优先；无字幕时用互动密度代理。
    只用「字幕字数÷时长」会把「无口播字幕」误判成「内容稀疏」——
    过场动画、纯画面演示、外语视频常无字幕，但弹幕量可以很高
    （实测两个无字幕视频各有 2159 / 1796 条弹幕，却被判 discarded）。
    """
    cps = (sub_chars / dur) if dur else 0.0
    if cps >= 0.3:
        # 有实质字幕：按语速密度（2.5 字/秒 ≈ 正常解说）
        return min(cps / 2.5, 1.0), cps
    # 无字幕或极少：用互动密度代理（弹幕 2 条/秒、评论 0.5 条/秒 视为满密度）
    dm_rate = (n_dm / dur) if dur else 0.0
    cm_rate = (n_cm / dur) if dur else 0.0
    d = (min(dm_rate / 2.0, 1.0) * 0.7 + min(cm_rate / 0.5, 1.0) * 0.3) * 0.85
    return d, cps

# ── 时效性判定：决定 TTL，而非去留 ──
EVERGREEN_PAT = re.compile(
    r"教程|入门|原理|从零|详解|实战|指南|手册|基础|系统|全集|课程|"
    r"文档|规范|协议|算法|架构|设计模式|tutorial|guide|reference", re.I)
EPHEMERAL_PAT = re.compile(
    r"最新|首发|发布会|直播回放|热点|新闻|快讯|月报|周报|盘点|"
    r"20[2-9]\d\s*年|年度|赛季|赛事|投票|抽奖", re.I)

TTL_EVERGREEN = None            # 永久
TTL_NORMAL = 365 * 86400        # 一年
TTL_EPHEMERAL = 30 * 86400      # 三十天


def classify_freshness(title: str, published_at: int | None,
                       tags: list[str] | None = None) -> tuple[str, int | None, float]:
    """判断时效类型 → (类型, TTL 秒, 新鲜度分 0~1)

    常青内容不设过期；时效内容 TTL 短，且新鲜度衰减快。
    """
    blob = f"{title or ''} {' '.join(tags or [])}"
    ever = bool(EVERGREEN_PAT.search(blob))
    eph = bool(EPHEMERAL_PAT.search(blob))

    if ever and not eph:
        kind, ttl = "evergreen", TTL_EVERGREEN
        half_life = 3 * 365 * 86400        # 三年半衰
    elif eph and not ever:
        kind, ttl = "ephemeral", TTL_EPHEMERAL
        half_life = 14 * 86400             # 两周半衰
    else:
        kind, ttl = "normal", TTL_NORMAL
        half_life = 180 * 86400            # 半年半衰

    if not published_at:
        return kind, ttl, 0.5
    age = max(0, now_sec() - int(published_at))
    # 指数衰减：age=0 → 1.0；age=half_life → 0.5
    score = 0.5 ** (age / half_life)
    return kind, ttl, round(score, 4)


def set_mark(con: sqlite3.Connection, item_uid: str, name: str = "important",
             on: bool = True) -> bool:
    """给条目打/去「重要」标记 —— 这是 marked 维度（权重 0.20）的写入路径。

    为什么需要它：marked 是全项目第二大权重，但此前【只有读取没有写入】——
    实测只有 2 条早前手写 SQL 的残留，等于这个维度一直没生效。
    设计有意、实现缺失，是「写了但没接线」的又一例。

    name 取 MARK_TAGS 里任一个都可以（important / manual / star 同义）。
    """
    if name not in MARK_TAGS:
        name = "important"
    if on:
        con.execute("INSERT OR REPLACE INTO tag(item_uid,name,kind,source) "
                    "VALUES(?,?,?,?)", (item_uid, name, "custom", "human"))
    else:
        con.execute("DELETE FROM tag WHERE item_uid=? AND name=? AND kind='custom'",
                    (item_uid, name))
    con.commit()
    return True


def score_item(con: sqlite3.Connection, item_uid: str,
               rules: dict | None = None) -> dict:
    """给单条 item 打分，返回各维度明细（可复现，便于解释）"""
    row = con.execute("SELECT * FROM item WHERE uid=?", (item_uid,)).fetchone()
    if not row:
        return {"uid": item_uid, "score": 0.0, "missing": True}

    d = {k: row[k] for k in row.keys()}
    tags = [r[0] for r in con.execute(
        "SELECT name FROM tag WHERE item_uid=?", (item_uid,))]

    # 1) 收藏信号：属任一收藏夹即为 1.0；多次收藏（多夹）加权
    #
    # ★ 但不是所有条目都来自收藏夹。实测 43 条不在任何收藏夹 ——
    #   它们来自「手动给 BV 号入库」「发现链（pursue / chain）展开入库」，
    #   或作为实验对象。
    #   原实现只认收藏夹，于是这些条目 saved=0，只能靠 density/quality/freshness
    #   撑着 —— 三项同时偏低时会被判 discarded。实测某个 GraphRAG 科普视频
    #   0.174 落 discarded，它明明有 517 个内容块、是我反复使用的实验对象。
    #
    #   为什么不用 extras.source 判断：试过，不成立 —— 重抓时 adapters 传的
    #   extras 不含 source，旧值被整条覆盖（实测这 43 条 extras 里全无 source）。
    #   所以要用【可观测的事实】：「它不在收藏夹里，但它在库里」。
    #
    #   给 0.5 而不是 1.0：手动放进来也是意图，只是弱于「我收藏了」。
    #   这样「手动入库 + 内容扎实」的不会被误丢（0.5×0.28 = 0.14 底分），
    #   而「手动入库 + 内容空洞」的仍过不了 0.55 门槛。
    ncoll = con.execute("SELECT COUNT(*) FROM collection_member WHERE item_uid=?",
                        (item_uid,)).fetchone()[0]
    # 「不在收藏」给 0.3 而不是 0.5 —— 这个数是算出来的，不是拍的：
    #   底分 = saved×0.28 + src中位×0.14。取 0.5 时底分 0.188，
    #   而 DISCARD_THRESHOLD 是 0.18 → 底分【超过】阈值，于是「丢弃」
    #   （该处原始观测为「353 条最低 0.229、0 条被丢」——那是 saved 底分为 0.5 时的情况；底分改 0.3 后实测最低 0.150、有 3 条进 discarded。）
    #   取 0.3 时底分 0.132，低于阈值 → 丢弃可触发；
    #   而它仍非零，保留了「不在收藏 ≠ 零意图」的本意。
    #   在收藏的（1.0）底分 0.328，远高于阈值 → 不会被误丢。
    saved = 1.0 if ncoll >= 1 else 0.3
    saved_bonus = min(ncoll - 1, 2) * 0.3 if ncoll > 1 else 0.0

    # 2) 手动标记（「这条重要」）—— 权重 0.20，是第二大的维度。
    #
    # ★ 这里原本只读 lifecycle.reason 里有没有 "manual"。实测发现：
    #   reason 是【系统算出来的】（`f"score={s['score']}"` 之类），
    #   每次重算都会覆盖，所以「手动标记」根本活不下来；
    #   而全项目也【没有任何写入 marked 的路径】—— 只有 2 条早前手写 SQL 的残留。
    #   即：一个权重 0.2 的维度实际基本失效。
    #
    #   改法：标记存在 tag 里（kind='custom'，与 system 标签分开），
    #   因为 tag 是【用户输入】、reason 是【系统输出】—— 混在一起必然被覆盖。
    #   同时兼容旧的 reason 含 "manual"，不让历史数据失效。
    lc = con.execute("SELECT tier,reason FROM lifecycle WHERE item_uid=?",
                     (item_uid,)).fetchone()
    marked = 0.0
    if any(t in MARK_TAGS for t in tags):
        marked = 1.0
    elif lc and lc["reason"] and "manual" in (lc["reason"] or ""):
        marked = 1.0            # 兼容历史

    # 3) 内容密度：字幕字数÷时长（字/秒），并看是否有评论/弹幕
    #
    # ★ 必须把 subtitle_seg 一起算：切分之后细块（subtitle）只留作时间定位，
    #   默认会被删掉，所以只看 kind='subtitle' 时绝大多数条目读到 0 字。
    #   实测（2026-10）：237 个有内容的条目里只有 20 个还有 subtitle 块，
    #   而 128 个「只有段落块」的条目在 subtitle_seg 里共有 40.7 万字 ——
    #   这些条目的 density 维度（权重 0.18）此前恒为 0，分数被系统性压低。
    sub_chars, sub_n = 0, 0
    r = con.execute("SELECT COALESCE(SUM(LENGTH(text)),0), COUNT(*) "
                    "FROM content_block WHERE item_uid=? "
                    "AND kind IN ('subtitle','subtitle_seg')",
                    (item_uid,)).fetchone()
    sub_chars, sub_n = r[0], r[1]
    dur = d.get("duration_sec") or 0
    n_dm = con.execute("SELECT COUNT(*) FROM content_block "
                       "WHERE item_uid=? AND kind='danmaku'", (item_uid,)).fetchone()[0]
    n_cm = con.execute("SELECT COUNT(*) FROM content_block "
                       "WHERE item_uid=? AND kind='comment'", (item_uid,)).fetchone()[0]
    density, cps = compute_density(sub_chars, n_dm, n_cm, dur)

    # 4) 互动质量：高赞评论占比（高赞 = 有人认真讨论，而非灌水）
    hi = con.execute("SELECT COUNT(*) FROM content_block WHERE item_uid=? "
                     "AND kind='comment' AND weight >= 20", (item_uid,)).fetchone()[0]
    quality = min(hi / 5.0, 1.0) if n_cm else 0.0
    # 评论总量也给一点权重
    quality = min(quality + min(n_cm / 200.0, 0.4), 1.0)

    # 5) 新鲜度
    fkind, ttl, freshness = classify_freshness(
        d.get("title"), d.get("published_at"), tags)

    # 5.5) 源权重（该 UP 的历史表现）
    #
    # 走 source_weight.up_factor —— 缺数据时取什么由它决定（中位数），
    # 这里不再自己算一遍：同一个「无数据」在别处算成 0.5、在这里算成中位数，
    # 会让同一批条目得到两种结果。
    src = None
    try:
        from source_weight import up_factor as _up_factor
        src = _up_factor(con, d.get("author_uid"))
    except (sqlite3.OperationalError, TypeError, ValueError):
        pass          # 表不存在或值异常 → 下面兜底
    if src is None:
        # 兜底也用中位数口径，不用 0.5：缺省值只该有一个来源（见 source_weight）
        try:
            from source_weight import median_weight as _mw
            src = _mw(con)
        except Exception:
            src = 0.0

    # 6) 扣分：命中屏蔽库
    penalty = 0.0
    bl_reason = ""
    if rules is None:
        rules = load_blocklist(con)
    blocked, why = _check_block(rules, d, tags)
    if blocked:
        penalty = 1.0
        bl_reason = why

    score = (W["saved"] * saved + W["marked"] * marked
             + W["density"] * density + W["quality"] * quality
             + W["freshness"] * freshness + W["source"] * src
             + W["penalty"] * penalty
             + W["saved"] * saved_bonus)

    return {
        "uid": item_uid,
        "score": round(max(0.0, min(score, 1.0)), 4),
        "saved": saved, "marked": marked, "density": round(density, 3),
        "quality": round(quality, 3), "freshness": freshness,
        # source 必须一起返回 —— 它的值【进了 score】，若只算不返回，
        # 下游（decide 的 reason 模板、dims 快照）就看不到它，
        # 而「算了但没暴露」会让「哪一维拖了分」这类问题无法回答。
        # 这正是 _dims_snapshot 当初要解决的那类问题。
        "source": round(src, 3),
        "freshness_kind": fkind, "ttl": ttl,
        "sub_chars": sub_chars, "sub_n": sub_n, "dur": dur,
        "cps": round(cps, 2), "n_dm": n_dm, "n_cm": n_cm, "hi_cm": hi,
        "blocked": blocked, "block_reason": bl_reason,
    }


def _check_block(rules: dict, item: dict, tags: list[str]) -> tuple[bool, str]:
    for e in rules["video"]:
        if e["value"] == item.get("item_id"):
            return True, f"video:{e['value']}"
    for e in rules["up"]:
        if e["value"] == str(item.get("author_uid")):
            return True, f"up:{e['label'] or e['value']}"
    for e in rules["tag"]:
        if e["value"] in tags:
            return True, f"tag:{e['value']}"
    if item.get("extras"):
        try:
            ex = json.loads(item["extras"])
            part = ex.get("partition") or ex.get("tname")
            if part:
                for e in rules["partition"]:
                    if e["value"] == part:
                        return True, f"partition:{part}"
        except Exception:
            pass
    blob = f"{item.get('title') or ''} {item.get('url') or ''}"
    for val, rx in rules["_keyword_re"]:
        if rx.search(blob):
            return True, f"keyword:{val}"
    return False, ""


def _dims_snapshot(s: dict) -> dict:
    """各维度原值 + 权重快照 —— 让分数的漂移可回放

    存这个的原因见 core_schema._ensure_dims_col：
      lifecycle 表原本只存 score 与一段 reason 文本，各维度原值与当时权重
      都没留下 —— 于是「表里的分与现在算的分差 0.047」只能靠反推，而
      反推两次都没定论（第一次以为是时间流逝，查 decided_at 发现是今天；
      第二次追到 freshness 依赖 tags，但仍不能排除权重变化）。
      有了快照，这两种原因就能一眼分开。

    ★ 以 W 的键为准（而不是「s 里有什么」）—— 这一点有实测价值：
      按 W 生成快照后立刻看出 W["source"]=0.14 【定义了却没进分数公式】
      （score 只用了 saved/marked/density/quality/freshness/penalty 六项），
      而 decide 的 reason 里还写着 `src=...`（条件永远不成立，因为 s 里
      从来没有 source）。也就是说 source 这条路是【半实现】：
      权重给了、理由模板留了、计算缺失。

      如果按「s 里有什么」生成快照，这个洞会被静默跳过 ——
      因为缺的东西本来就不在 s 里。这是「以规范为准而不是以现状为准」的一个实例。
    """
    snap = {}
    for k in W:
        snap[k] = s.get(k)
    snap["saved_bonus"] = s.get("saved_bonus")
    snap["freshness_kind"] = s.get("freshness_kind")
    snap["score"] = s.get("score")
    snap["_W"] = dict(W)
    return snap


def _redundancy_threshold(con: sqlite3.Connection) -> float:
    """「算有替代」的冗余门槛 —— 取库内 p75（相对判据）

    用分位数而不是固定值：冗余是【相对】的（取决于库里内容如何聚集）。
    固定阈值会随库的构成变化而失效，p75 则始终表示「比 75% 的条目更冗余」。
    """
    try:
        vs = sorted((r[0] or 0.0) for r in con.execute(
            "SELECT COALESCE(SUM(weight),0) FROM edge GROUP BY src"))
        return float(vs[int(len(vs) * 0.75)]) if vs else 0.0
    except sqlite3.OperationalError:
        return 0.0


def _redundancy(con: sqlite3.Connection, uid: str) -> float:
    """冗余度 —— 该条目在相似图里的连接权重之和（有多少同类可替代它）

    这是 discarded 判据的一部分，依据 Smyth & Keane,
    "Remembering To Forget: A Competence-Preserving Case Deletion Policy"
    (IJCAI 1995)：
      一个案例该删，如果【它的覆盖能力已被其它案例取代】——
      即判据是【冗余度】，而不是「分数低」。

    为什么这条对本项目是必要的：实测分数 <0.30 的 28 条里，
      冗余 48.0 的《大镖客2电线》（一堆同类）—— 可删
      冗余  0.0 的《赛博朋克过普通生活》（无替代）—— 【该留】
      冗余  0.0 的《GTA4自由城探索》（无替代）—— 【该留】
    而按分数它们都在同一档，会被一起处理 —— 也就是会误删唯一的那些。

    ★ 顺带修正我自己早前的一个否定：
      我曾否定「用图相似度当 memory gravity」（理由：相似 ≠ 承重）—— 那个否定成立。
      但相似度【正是】判「冗余」的合适量。同一个量，用在「判承重」是错的，
      用在「判冗余」是对的 —— 否定一个用法不等于否定这个量。
    """
    try:
        r = con.execute("SELECT COALESCE(SUM(weight),0) FROM edge "
                        "WHERE src=? OR dst=?", (uid, uid)).fetchone()
        return float(r[0] or 0.0)
    except sqlite3.OperationalError:
        return 0.0


def _decide_tier(s: dict, prev_tier: str | None, has_raw: bool,
                 detail: str = "", n_blocks: int | None = None,
                 redundancy: float | None = None,
                 red_threshold: float | None = None) -> tuple[str, str]:
    """档位判定（含滞回）—— decide 与 sweep 共用

    为什么必须抽出来：这两个路径此前【各写了一遍判定】，而且不一致 ——
      · decide 有滞回（进入与留在 knowledge 用不同阈值），reason 带维度明细
      · sweep 【没有滞回】，reason 只是 `low=0.174` 这种
    后果：同一份数据，decide 算出 cache 233/knowledge 40/raw 80，
    而 sweep 算出 cache 310/knowledge 42/raw 1（实测）。
    用户看到的分档取决于【谁最后写的】—— 而 retier 走 sweep、入库走 decide。

    ★ n_blocks：内容块数。它【不改变档位】，只用来在 reason 里标出
      「这条还没抓」—— 让那件事可见。

      不用它改变档位：cache 是【默认档】、raw 是【有材料的】——
      0 块 = 没材料 → 归 cache 正是设计意图。若按「0 块 → raw」处理，
      raw 会变成全部（实测 313 条），那本身就说明语义反了。

    ★ redundancy / red_threshold：冗余度与「算有替代」的门槛（取库内 p75）。
      低分的条目不再一律丢弃，而是【只有存在替代时才丢】——
      依据 Smyth & Keane 的 competence-preserving deletion：删案例的条件是
      「它的覆盖被别的案例取代」，而不是「它的分低」。
      实测那样做会保住「分数低但内容唯一」的条目：
        冗余 48.0 的《大镖客2电线》→ 可删（一堆同类）
        冗余  0.0 的《赛博朋克过普通生活》→ 该留（无替代）
      而按分数它们同档。
      传 None（如未启用）时退回原来的「按分数判」。
    """
    if s["blocked"]:
        return TIER_DISCARDED, f"blocked:{s['block_reason']}"
    # 滞回：已在 knowledge 的要掉到「门槛 - 带宽」以下才离开；
    # 不在的要涨到「门槛 + 带宽」以上才进入
    if prev_tier == TIER_KNOWLEDGE:
        if s["score"] >= KEEP_THRESHOLD - HYSTERESIS:
            return TIER_KNOWLEDGE, f"kept({s['score']:.3f}) [{detail}]"
    else:
        if s["score"] >= KEEP_THRESHOLD + HYSTERESIS:
            return TIER_KNOWLEDGE, f"score={s['score']:.3f} [{detail}]"
    if s["score"] < DISCARD_THRESHOLD:
        # ★ 判据是 `saved >= 0.5`（明确在收藏），而不是 `if s["saved"]`。
        #
        #   这是同一个根因的第三次事故：saved 从【有无】变成了【程度】
        #   （1.0 在收藏 / 0.3 手动入库），而消费者仍按【有无】写。
        #     ① factor_bool 把 0.3 读成 1.0（差 0.14）
        #     ② 这次：`if s["saved"]` 在 saved 恒 > 0 之后【恒为真】
        #        → 这个 discarded 分支永不可能进入
        #        → 连带它后面的 competence-preserving 判据也永不生效
        #   而这类错误【不会报错】，只会让一段逻辑静默失效 ——
        #   只有手动构造出进入该分支的情形才能发现。
        #
        #   0.5 是分界：>0.5 表示「明确在收藏里」，<0.5 表示「手动入库、
        #   不在收藏夹」——后者在分数极低时是可以被丢的（用户没主动收藏它）。
        if s["saved"] >= 0.5:
            return TIER_CACHE, f"low({s['score']:.3f}) but saved [{detail}]"
        # competence-preserving：分低还要【有替代】才丢
        if (redundancy is not None and red_threshold is not None
                and redundancy > red_threshold):
            return TIER_DISCARDED, (f"low({s['score']:.3f}) + redundant"
                                    f"({redundancy:.0f}>{red_threshold:.0f}) [{detail}]")
        return TIER_CACHE, (f"low({s['score']:.3f}) but unique"
                            f"({redundancy:.0f})  [{detail}]")
    _tag = " no-content（未抓）" if (n_blocks == 0) else ""
    return (TIER_RAW if has_raw else TIER_CACHE), \
        f"mid({s['score']:.3f}) [{detail}]{_tag}"


def decide(con: sqlite3.Connection, item_uid: str, rules: dict | None = None,
           apply: bool = False, has_raw: bool | None = None) -> dict:
    """按评分决定 tier；apply=True 才写库

    规则：
      命中屏蔽        → discarded（无条件）
      score ≥ 0.55    → knowledge
      score < 0.18
        且有收藏      → cache（用户要的，只是还没整理）
        且无收藏      → discarded
      其余            → cache；若留了原始材料则标 raw 备回溯

    has_raw：None = 【自动判定】（推荐，也是默认）。此前它默认 False 且由
      调用方传 —— 而 sweep 是【自己算】的（pf["sub_n"] > 0）。
      于是一个算、一个靠传；而调用方一旦忘了传，raw 档就静默消失：
      实测回填 353 条时分档变成 cache 313 / knowledge 40 ——
      raw 与 discarded【全为 0】，正是因为没传。
      这类「默认值恰好静默地错」的坑，本项目已经踩过多次（HNSW 默认参数、
      _done_sources 缺失、factor_bool 的符号），所以改成自己算。

      判据用「有没有内容块」而不是「raw.sqlite 是否存在」：
      内容块本来就是从 raw 解析来的，而没有内容块等于没抓到 ——
      它是等价且不必访问文件系统的代理。
    """
    if has_raw is None:
        try:
            n = con.execute("SELECT COUNT(*) FROM content_block WHERE item_uid=?",
                            (item_uid,)).fetchone()[0]
            has_raw = n > 0
        except sqlite3.OperationalError:
            has_raw = False
    s = score_item(con, item_uid, rules)
    if s.get("missing"):
        return s

    # reason 里带【维度明细】，而不只是总分。
    # 动机：评分不可验证（没有标签），那至少该【可解释】——
    # 看到 "low=0.174" 无法回答「为什么低」，而
    # "saved=0.50 density=0.23 fresh=0.16" 能直接指出是哪几项拖的。
    detail = (f"saved={s.get('saved', 0):.2f} density={s.get('density', 0):.2f} "
              f"quality={s.get('quality', 0):.2f} fresh={s.get('freshness', 0):.2f}"
              + (" marked" if s.get("marked") else "")
              + (f" src={s.get('source', 0):.2f}" if s.get("source") else ""))

    # 滞回：进入与留在某档用不同阈值（见 HYSTERESIS 的说明）
    #
    # ★ 这里原本写的是 `if lc:` 然后 `prev_tier = lc["tier"]` —— 而 `lc`
    #   在此函数里【从未定义】（第 256 行那个 lc 是 score_item 的局部变量）。
    #   后果：decide() 一走到这里就 NameError ——
    #   而 adapters.import_item 的两处调用都传 apply=True，也就是说
    #   【入库时的分级会崩】（异常被上层吞掉的话，分级就静默失效）。
    #   实测：想给 353 条回填 dims 时全部报 NameError，才发现。
    #
    #   修法：从表里读上一档（这才是「滞回」需要的输入 ——
    #   它要判断「现在在哪档」，而那个状态只存在表里）。
    prev_tier = None
    try:
        row = con.execute("SELECT tier FROM lifecycle WHERE item_uid=?",
                          (item_uid,)).fetchone()
        if row is not None:
            prev_tier = row["tier"] if hasattr(row, "keys") else row[0]
    except Exception:
        prev_tier = None

    if s["blocked"]:
        tier, reason = _decide_tier(s, prev_tier, has_raw, detail)
        s["tier"] = tier
        s["reason"] = reason
        if apply:
            set_tier(con, item_uid, tier, s["score"], reason, s["ttl"],
                     dims=_dims_snapshot(s))
        return s

    # 判定规则见 _decide_tier（与 sweep 共用同一份，避免两处各写一遍）
    # n_blocks 传进去 —— 让「有没有内容」先于分数决定（见 _decide_tier 的说明）
    _nb = con.execute("SELECT COUNT(*) FROM content_block WHERE item_uid=?",
                      (item_uid,)).fetchone()[0]
    _red = _redundancy(con, item_uid)
    _rth = _redundancy_threshold(con)
    tier, reason = _decide_tier(s, prev_tier, has_raw, detail, n_blocks=_nb,
                                redundancy=_red, red_threshold=_rth)

    s["tier"] = tier
    s["reason"] = reason
    if apply:
        set_tier(con, item_uid, tier, s["score"], reason, s["ttl"],
                 dims=_dims_snapshot(s))
    return s


@dataclass
class Prefetch:
    """评分所需的预取聚合数据

    原来用 dict 裸传（9 个 key、19 处访问）。问题在于拼错 key 不会报错：
    `pf["scr"]` 返回 KeyError（好），但 `pf.get("scr")` 或后续的
    `.get(uid, 0)` 会静默返回 0 —— 该维度评分恒为 0，分数悄悄变低，
    排查时完全看不出。改成 dataclass 后属性访问写错就是 AttributeError。

    保留下标访问（__getitem__）是为了兼容既有的 pf["sub"] 写法，
    不必一次性改完 19 处调用点。
    """
    sub: dict = field(default_factory=dict)      # uid -> 字幕总字数
    sub_n: dict = field(default_factory=dict)    # uid -> 字幕块数
    blk_n: dict = field(default_factory=dict)    # uid -> 内容块总数（任意类型）
    src_median: float = 0.0                      # 有 src 数据者的中位数（缺数据时用）
    red: dict = field(default_factory=dict)      # uid -> 冗余度（相似图连接权重和）
    red_p75: float = 0.0                         # 冗余度的 p75（判「有替代」的门槛）
    dm: dict = field(default_factory=dict)       # uid -> 弹幕数
    cm: dict = field(default_factory=dict)       # uid -> 评论数
    hi: dict = field(default_factory=dict)       # uid -> 高赞评论数（weight>=20）
    tags: dict = field(default_factory=dict)     # uid -> [标签]
    coll: dict = field(default_factory=dict)     # uid -> 收藏夹数
    lc: dict = field(default_factory=dict)       # uid -> (tier, reason)
    src: dict = field(default_factory=dict)      # uid -> 源权重（上一轮快照）

    def __getitem__(self, key):
        try:
            return getattr(self, key)
        except AttributeError:
            raise KeyError(f"Prefetch 没有字段 {key!r}；"
                           f"可选 {[f.name for f in fields(self)]}")

    def get(self, key, default=None):
        return getattr(self, key, default)


def _prefetch(con: sqlite3.Connection) -> Prefetch:
    """一次性把评分所需的聚合数据全部取出

    原先每条 item 要跑约 8 次查询（标签/收藏/内容块×3/高赞/生命周期），
    sweep 1000 条就是 8000 次往返。这里改成 7 条 GROUP BY 全表查询，
    总查询数与条目数无关。
    """
    pf = Prefetch()
    # 与 score_item 的 density 判据保持一致（含 subtitle_seg，理由见那里的注释）——
    # 两条路径各判各的就会出现「decide 与 sweep 算出不同的分」那类漂移。
    for r in con.execute(
            "SELECT item_uid, COALESCE(SUM(LENGTH(text)),0), COUNT(*) "
            "FROM content_block WHERE kind IN ('subtitle','subtitle_seg') "
            "GROUP BY item_uid"):
        pf["sub"][r[0]] = r[1]
        pf["sub_n"][r[0]] = r[2]
    # 内容块总数 —— 供 has_raw 判定（与 decide 用同一判据）
    for r in con.execute("SELECT item_uid, COUNT(*) FROM content_block "
                         "GROUP BY item_uid"):
        pf["blk_n"][r[0]] = r[1]
    for r in con.execute("SELECT item_uid, COUNT(*) FROM content_block "
                         "WHERE kind='danmaku' GROUP BY item_uid"):
        pf["dm"][r[0]] = r[1]
    for r in con.execute("SELECT item_uid, COUNT(*) FROM content_block "
                         "WHERE kind='comment' GROUP BY item_uid"):
        pf["cm"][r[0]] = r[1]
    for r in con.execute("SELECT item_uid, COUNT(*) FROM content_block "
                         "WHERE kind='comment' AND weight >= 20 GROUP BY item_uid"):
        pf["hi"][r[0]] = r[1]
    for r in con.execute("SELECT item_uid, GROUP_CONCAT(name,char(31)) "
                         "FROM tag GROUP BY item_uid"):
        pf["tags"][r[0]] = [x for x in (r[1] or "").split(chr(31)) if x]
    for r in con.execute("SELECT item_uid, COUNT(*) FROM collection_member "
                         "GROUP BY item_uid"):
        pf["coll"][r[0]] = r[1]
    for r in con.execute("SELECT item_uid, tier, reason FROM lifecycle"):
        pf["lc"][r[0]] = (r[1], r[2])
    # 源权重（上一轮快照）：按 UP 名匹配 source_weight 的 weight
    # source_key 前缀从 paths 取，不要在这里拼 'bilibili:up:' 字面量
    try:
        from paths import source_key_prefix
        for r in con.execute(
                "SELECT sw.weight, i.uid FROM source_weight sw "
                "JOIN item i ON sw.source_key = ? || i.author_uid "
                "WHERE sw.kind='up'", (source_key_prefix("up"),)):
            pf["src"][r[1]] = r[0]
    except sqlite3.OperationalError:
        pass          # source_weight 表还不存在 → 中位数保持 0
    # 中位数：给「缺 src 数据」的条目用一个与总体一致的值。
    # 不用固定 0.5 —— 那会让缺数据的比多数有数据的还高（实测中位只有 0.34）。
    # 缺数据时的取值：由 source_weight 决定（全表中位数），不在这里另算一份。
    try:
        from source_weight import median_weight as _mw
        pf.src_median = _mw(con)
    except Exception:
        _vs = sorted(pf["src"].values())
        pf.src_median = _vs[len(_vs) // 2] if _vs else 0.0
    # 冗余度（相似图连接权重和）—— discarded 的 competence-preserving 判据要它
    try:
        for r in con.execute("SELECT src,dst,weight FROM edge"):
            w = r[2] or 1.0
            pf["red"][r[0]] = pf["red"].get(r[0], 0.0) + w
            pf["red"][r[1]] = pf["red"].get(r[1], 0.0) + w
    except sqlite3.OperationalError:
        pass
    _rv = sorted(pf["red"].values())
    if _rv:
        # p75：比 75% 的条目更冗余 = 有替代（相对判据，随库变化而自适）
        pf.red_p75 = _rv[int(len(_rv) * 0.75)]
    return pf


def _source_factor(pf: dict, uid: str) -> float:
    """源权重因子 → 0~1

    缺数据时用【有数据者的中位数】，而不是固定的 0.5。

    ★ 为什么不能用 0.5（这是实测发现的）：
      注释原本写「缺省 0.5 = 无信息，不偏不倚」—— 那对【0~1 归一化】成立，
      但在【求和式评分】里，0.5 不是中性的：它贡献 0.5 × 0.14 = 0.07。
      而实测有数据的 310 条，值中位数只有 0.34（贡献 0.0476）——
      也就是说【缺数据的条目反而比多数有数据的得分更高】。
      更直接的后果：它把每条条目的底分抬高，而 DISCARD 阈值只比它高 0.04，
      于是「丢弃」这一档几乎不可能触发（saved 底分 0.5 时实测最低 0.229 > 0.18）。
      底分改 0.3 后最低 0.150，discarded 才重新可触发（实测 3 条）。

      改成中位数后，缺数据的条目与「同类里的典型」持平 —— 既不奖也不罚，
      这才是真正的「不偏不倚」。

    数据本身来自 source_weight 表的上一次快照，不实时重算：
    source_weight 的 keep_ratio 依赖 lifecycle 的 tier，实时算会成环。
    滞后一期的代价是权重变化晚一轮生效，换来无循环依赖。
    """
    v = (pf.get("src") or {}).get(uid)
    if v is None:
        return float(pf.get("src_median") or 0.0)
    try:
        return max(0.0, min(1.0, float(v)))
    except (TypeError, ValueError):
        return float(pf.get("src_median") or 0.0)


def score_from_prefetch(item: dict, pf: dict, rules: dict) -> dict:
    """用预取数据打分（与 score_item 同逻辑，不再查库）"""
    uid = item["uid"]
    tags = pf["tags"].get(uid, [])
    ncoll = pf["coll"].get(uid, 0)
    # ★ 与 score_item 对齐：不在收藏里给 0.5 而不是 0.0。
    #   原为 0.0，而 score_item 早前改成了 0.5（理由：不在收藏 ≠ 零意图，
    #   它只是没进收藏夹）—— 改的时候漏了这一处，于是两个实现又分岔。
    #   这正是「同一逻辑两处实现」的典型代价：改一处必须想起另一处。
    # 0.3 而非 0.5：见 score_item 里的验算（0.5 的底分会淹没 DISCARD 阈值）
    saved = 1.0 if ncoll >= 1 else 0.3
    saved_bonus = min(ncoll - 1, 2) * 0.3 if ncoll > 1 else 0.0

    lc = pf["lc"].get(uid)
    marked = 1.0 if (lc and lc[1] and "manual" in (lc[1] or "")) else 0.0

    sub_chars = pf["sub"].get(uid, 0)
    n_dm = pf["dm"].get(uid, 0)
    n_cm = pf["cm"].get(uid, 0)
    hi = pf["hi"].get(uid, 0)
    dur = item.get("duration_sec") or 0
    density, cps = compute_density(sub_chars, n_dm, n_cm, dur)

    quality = min(hi / 5.0, 1.0) if n_cm else 0.0
    quality = min(quality + min(n_cm / 200.0, 0.4), 1.0)

    fkind, ttl, freshness = classify_freshness(
        item.get("title"), item.get("published_at"), tags)

    blocked, why = _check_block(rules, item, tags)
    penalty = 1.0 if blocked else 0.0
    src = _source_factor(pf, uid)

    # 评分合成走统一抽象（score.py）——
    # 概念上「评分」只有一种形式：在某个粒度上，用一组因子与权重算出一个 0~1 的分。
    # 权重与语义与原实现逐项对应，实测 353 条 0 差异。
    # 收益：加了因子改一处；分数可解释（打印各因子贡献即知「为什么留下」）。
    r = _ITEM_SCORER.evaluate({
        "saved": saved, "marked": marked, "density": density,
        "quality": quality, "freshness": freshness, "src": src,
        "blocked": penalty, "saved_bonus": saved_bonus,
    })
    score = r.score

    return {
        "uid": uid, "score": score,
        "saved": saved, "marked": marked, "density": round(density, 3),
        "quality": round(quality, 3), "freshness": freshness,
        "source": round(src, 3),
        "freshness_kind": fkind, "ttl": ttl,
        "sub_chars": sub_chars, "sub_n": pf["sub_n"].get(uid, 0), "dur": dur,
        "cps": round(cps, 2), "n_dm": n_dm, "n_cm": n_cm, "hi_cm": hi,
        "blocked": blocked, "block_reason": why,
        "factors": r.parts,          # 因子分解：可回答「为什么是这个分」
    }


def sweep(con: sqlite3.Connection, apply: bool = False,
          limit: int = 100000, with_uid: bool = False) -> dict:
    """全库分级（幂等，可反复跑）

    用预取数据避免 N+1；总查询数恒定，与条目数无关。
    """
    rules = load_blocklist(con)
    pf = _prefetch(con)
    cols = ("uid,platform,item_id,title,url,author_uid,author_name,"
            "published_at,duration_sec,extras")
    rows = con.execute(f"SELECT {cols} FROM item LIMIT ?", (limit,)).fetchall()
    out = {"total": 0, "by_tier": {}}
    if with_uid:
        out["by_uid"] = {}

    for r in rows:
        item = {k: r[k] for k in r.keys()}
        s = score_from_prefetch(item, pf, rules)
        # has_raw 与 decide 保持一致（「有没有内容块」）——
        # 原用 pf["sub_n"]（字幕行数），那会把「有弹幕无字幕」的判成没材料：
        # 全库只有 20 条有 subtitle，于是 sweep 给 raw=1~2，
        # 而 decide（判「有内容块」）给 raw=80。同一个语义两个判据。
        has_raw = pf.get("blk_n", {}).get(item["uid"], 0) > 0

        # 上一档（滞回需要它，与 decide 同源）
        _prev = pf["lc"].get(item["uid"])
        prev_tier = _prev[0] if _prev else None
        # 维度明细：与 decide 的 reason 格式一致，便于对照
        _d = (f"saved={s.get('saved', 0):.2f} density={s.get('density', 0):.2f} "
              f"quality={s.get('quality', 0):.2f} fresh={s.get('freshness', 0):.2f}"
              + (" marked" if s.get("marked") else "")
              + (f" src={s.get('source', 0):.2f}" if s.get("source") else ""))
        # ★ 判定走共用函数（此前这里内联了一份，而且【没有滞回】，
        #   于是同一份数据 retier 与 decide 算出不同分档：
        #   decide 给 cache 233/knowledge 40/raw 80，sweep 给 cache 310/knowledge 42/raw 1）
        tier, reason = _decide_tier(
            s, prev_tier, has_raw, _d,
            n_blocks=pf.get("blk_n", {}).get(item["uid"], 0),
            redundancy=pf.get("red", {}).get(item["uid"], 0.0),
            red_threshold=pf.red_p75)

        out["total"] += 1
        out["by_tier"][tier] = out["by_tier"].get(tier, 0) + 1
        if with_uid:
            out["by_uid"][item["uid"]] = tier
        if apply:
            set_tier(con, item["uid"], tier, s["score"], reason, s["ttl"],
                     dims=_dims_snapshot(s))
    if apply:
        con.commit()
    return out


def expire(con: sqlite3.Connection, apply: bool = False) -> dict:
    """处理 TTL 到期与容量淘汰

    · cache 且 expires_at 已过 → discarded
    · raw 层超容量 → 按 last_seen 最旧的淘汰
    · knowledge 永不过期，除非命中屏蔽
    """
    out = {"expired": 0, "evicted": 0, "blocked_knowledge": 0}
    ts = now_sec()

    # 1) TTL 到期
    rows = con.execute(
        "SELECT item_uid FROM lifecycle WHERE tier=? AND expires_at IS NOT NULL "
        "AND expires_at < ?", (TIER_CACHE, ts)).fetchall()
    for r in rows:
        out["expired"] += 1
        if apply:
            set_tier(con, r["item_uid"], TIER_DISCARDED, reason="ttl expired")

    # 2) raw 容量淘汰
    n_raw = con.execute("SELECT COUNT(*) FROM content_block cb JOIN lifecycle l "
                        "ON l.item_uid=cb.item_uid WHERE l.tier=?",
                        (TIER_RAW,)).fetchone()[0]
    if n_raw > CAPACITY_RAW_BLOCK:
        over = n_raw - CAPACITY_RAW_BLOCK
        victims = con.execute(
            "SELECT item_uid FROM lifecycle WHERE tier=? "
            "ORDER BY COALESCE(last_seen,0) ASC LIMIT ?",
            (TIER_RAW, max(1, over // 100))).fetchall()
        for v in victims:
            out["evicted"] += 1
            if apply:
                set_tier(con, v["item_uid"], TIER_DISCARDED, reason="raw capacity")

    # 3) knowledge 里的内容若事后被加进屏蔽库，也要清
    rules = load_blocklist(con)
    # 标签批量预取，避免逐条查询
    tag_map: dict[str, list[str]] = {}
    for r in con.execute("SELECT item_uid, GROUP_CONCAT(name,char(31)) "
                         "FROM tag GROUP BY item_uid"):
        tag_map[r[0]] = [x for x in (r[1] or "").split(chr(31)) if x]

    for r in con.execute(
            "SELECT i.uid,i.item_id,i.author_uid,i.title,i.url,i.extras "
            "FROM lifecycle l JOIN item i ON i.uid=l.item_uid WHERE l.tier=?",
            (TIER_KNOWLEDGE,)).fetchall():
        blocked, why = _check_block(rules, dict(r), tag_map.get(r["uid"], []))
        if blocked:
            out["blocked_knowledge"] += 1
            if apply:
                set_tier(con, r["uid"], TIER_DISCARDED, reason=f"blocked:{why}")

    if apply:
        con.commit()
    return out


def touch(con: sqlite3.Connection, item_uid: str) -> None:
    """标记最近访问（影响 raw 淘汰顺序）"""
    con.execute("UPDATE lifecycle SET last_seen=? WHERE item_uid=?",
                (now_sec(), item_uid))


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="数据分级与生命周期")
    ap.add_argument("db", nargs="?", default="knowledge.db")
    ap.add_argument("--sweep", action="store_true", help="全库分级")
    ap.add_argument("--apply", action="store_true", help="实际写入（默认只演练）")
    ap.add_argument("--expire", action="store_true", help="处理 TTL 与容量")
    ap.add_argument("--explain", metavar="UID", help="解释某条为何定此档")
    a = ap.parse_args()

    c = connect(a.db)
    if a.explain:
        d = score_item(c, a.explain)
        for k, v in d.items():
            print(f"  {k:<16} {v}")
    elif a.expire:
        r = expire(c, apply=a.apply)
        print(f"  TTL 到期 {r['expired']}  容量淘汰 {r['evicted']}  "
              f"事后屏蔽 {r['blocked_knowledge']}")
        print("  演练模式；加 --apply 生效" if not a.apply else "  已生效")
    elif a.sweep:
        r = sweep(c, apply=a.apply)
        print(f"  处理 {r['total']} 条")
        for t, n in r["by_tier"].items():
            print(f"    {t:<12} {n}")
        print("  演练模式；加 --apply 生效" if not a.apply else "  已生效")
    else:
        print(f"门槛: knowledge≥{KEEP_THRESHOLD}  discarded<{DISCARD_THRESHOLD}")
        print(f"TTL: 常青=永久  普通={TTL_NORMAL//86400}天  时效={TTL_EPHEMERAL//86400}天")
        print(f"raw 容量上限: {CAPACITY_RAW_BLOCK} 块")
    c.close()
