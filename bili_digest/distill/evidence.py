#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
evidence —— 多源证据收集（类型判定的依据）

为什么需要：只靠 tags 判断不可靠。实测三种情况：
  · tags 缺失（未抓取时，或平台本来不提供）
  · tags 是平台分类（单机游戏/我的世界），不反映内容性质
  · 混合内容（音乐教程既是 music 又是 knowledge）

弹幕与评论是**最接近观众真实反应**的信号，补上它们能显著提高判定质量：
  「求BGM」「什么歌」        → 音乐
  「学到了」「讲得好」「笔记」 → 教程
  「哈哈哈哈哈」「笑死」      → 娱乐
  「装好了」「好用」          → 工具

设计：证据收集与判定分开
  · 本模块只【收集】，不做判断（可单测、可替换数据源）
  · classify.py 消费本模块的输出做判定（词表在那儿）
"""

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


import json
import re
import sqlite3
import sys
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent

from bili_digest.schema.core_schema import sample_blocks  # noqa: E402

# 弹幕/评论里取样多少条（够判断即可，不必全量）
DANMAKU_SAMPLE = 300
COMMENT_SAMPLE = 60


def gather(con: sqlite3.Connection, uid: str) -> dict:
    """收集某条目的全部可用证据

    返回 dict，字段都可缺失 —— 消费方必须容忍缺字段（未抓取时大多为空）。
    """
    ev = {
        "uid": uid,
        "title": "", "tags": [], "desc": "",
        "duration": 0, "sub_chars": 0, "n_blocks": 0,
        "n_subtitle": 0, "n_seg": 0, "seg_chars": 0,
        "n_danmaku": 0, "n_comment": 0,
        "danmaku_chars": 0, "comment_chars": 0,
        "danmaku_text": "", "comment_text": "",
        "top_comment_likes": 0,
    }

    row = con.execute(
        "SELECT title, duration_sec, extras FROM item WHERE uid=?", (uid,)).fetchone()
    if row:
        ev["title"] = row["title"] or ""
        ev["duration"] = row["duration_sec"] or 0
        # ★ 走 item_extras 归一（2026-11-04）。
        #
        #   原来直接读 ex.get("desc") —— 而实测 item.extras 有【三代】键名：
        #     intro 1002 条（第2代）· desc 101 条（第3代）· description 0 条
        #   所以直接读 desc 对 1002 条（77%）取到空串，而这一行写的正是
        #   「证据段」的简介 —— 它空着，下游 skill 就分不清「没简介」和「没读到」。
        #
        #   归一后 1103 条有简介（1002 + 101）。同一个修法也该用在 extract.py:301。
        from bili_digest.schema.types import item_extras as _ie
        try:
            ex = _ie(row["extras"])
        except Exception:
            ex = {}
        ev["tags"] = ex.get("tags") or []
        ev["desc"] = ex.get("intro") or ""

    # 块计数（一次查完，避免多次往返）
    #
    # 字幕内容量必须同时统计 subtitle 与 subtitle_seg：
    #   seg_boundary 默认用「段落替代原始行」（drop_lines=True）——
    #   因为两者并存会让检索干扰翻倍（实测字面档 -7.2pt）。
    #   但那样一来，被替代的条目就没有 kind='subtitle' 块了；
    #   若只认 subtitle，会把「有 7 段完整字幕」的条目标成「无素材」。
    #   实测踩过：某个视频有 230 行字幕被切成 7 段，
    #   因只统计 subtitle 而判定「内容量不足，无可总结素材」。
    for r in con.execute(
            "SELECT kind, COUNT(*) n, COALESCE(SUM(LENGTH(text)),0) c "
            "FROM content_block WHERE item_uid=? GROUP BY kind", (uid,)):
        k, n, c = r["kind"], r["n"], r["c"]
        ev["n_blocks"] += n
        if k == "subtitle":
            ev["n_subtitle"] = n
            ev["sub_chars"] = c
        elif k == "subtitle_seg":
            ev["n_seg"] = n
            ev["seg_chars"] = c
            # 原始行被替代时，段落就是字幕内容的唯一载体
            if ev["n_subtitle"] == 0:
                ev["n_subtitle"] = n
                ev["sub_chars"] = c
            else:
                # 并存时取两者较大值（不是相加 —— 段落是行的合并，会重复计）
                ev["sub_chars"] = max(ev["sub_chars"], c)
        elif k == "danmaku":
            ev["n_danmaku"] = n
            ev["danmaku_chars"] = c
        elif k == "comment":
            ev["n_comment"] = n
            ev["comment_chars"] = c

    # 弹幕样本：均匀取样 —— 委托 core_schema.sample_blocks（机制的唯一实现）
    #
    # 为什么不再自己写：这里原来手写了「取模 + 不足时回退排序切片」，
    # 而 extract.select_evidence 另写一版「排序后切片」—— 同一机制两处实现，
    # 改一处就会漂移。现在两边都调 sample_blocks。
    # sample_blocks 的实现要点与实测数据见 core_schema 里的注释。
    if ev["n_danmaku"]:
        # ★ 带 offset_sec（2026-11-05）。
        #
        #   之前只给了 text，于是模型写出的「（弹幕 05:27）」是它自己编的 ——
        #   实测 BV1FoXmBNE2E：key_points 第一条标「（弹幕 05:27）」，
        #   而含那个内容的弹幕在 751.7s（12:31）。第二条标「（弹幕 05:48）」
        #   倒是对上了（348.8s），**而两条的外观完全一样** —— 编号、时间戳、括号都齐。
        #
        #   那不是税，也不是口径，是**伪造来源**：
        #   它会直接摧毁 kb expand 的追回路径 —— 照着 05:27 去找，找不到，
        #   然后你会以为是弹幕抓取漏了。
        #
        #   给了时间戳之后，模型不必猜；而就算它仍写错，那个错也有据可查。
        rows = sample_blocks(con, uid, "danmaku", DANMAKU_SAMPLE,
                             columns="text, offset_sec")
        ev["danmaku_text"] = " ".join(
            ("[%d:%02d] %s" % ((r["offset_sec"] or 0) // 60, (r["offset_sec"] or 0) % 60, r["text"] or ""))
            for r in rows)

    # 评论样本：高赞优先 —— 这是【不同的策略】（top-N 而非均匀取样），
    # 因为高赞评论更能代表共识。所以不走 sample_blocks。
    if ev["n_comment"]:
        rows = con.execute(
            "SELECT text, weight FROM content_block "
            "WHERE item_uid=? AND kind='comment' "
            "ORDER BY COALESCE(weight,0) DESC LIMIT ?",
            (uid, COMMENT_SAMPLE)).fetchall()
        ev["comment_text"] = " ".join((r["text"] or "") for r in rows)
        ev["top_comment_likes"] = int(rows[0]["weight"] or 0) if rows else 0

    return ev


def signal_hits(text: str, words: list) -> dict:
    """统计文本里每个信号词的出现次数（供 classify 判分）

    零引用（审计结论）：classify.classify() 内联了同样的循环
    （classify.py 第 309 行，for kind, words in SIGNALS.items()）。两处重复，
    但为消 10 行去改核心判分路径不划算；将来若要统一统计口径，从这里下手。

    返回 {词: 次数}，只含出现过的。
    """
    if not text:
        return {}
    out = {}
    for w in words:
        n = text.count(w)
        if n:
            out[w] = n
    return out


if __name__ == "__main__":
    import sqlite3 as _s
    from bili_digest.paths import DB
    con = _s.connect(str(DB))
    con.row_factory = _s.Row
    for bv in ("BVxxxxxxxxxx", "BVxxxxxxxxxx", "BVxxxxxxxxxx"):
        r = con.execute("SELECT uid FROM item WHERE item_id=?", (bv,)).fetchone()
        if not r:
            continue
        ev = gather(con, r["uid"])
        print(f"  {bv}  {ev['title'][:34]}")
        print(f"    tags={ev['tags']}")
        print(f"    字幕 {ev['n_subtitle']} 条/{ev['sub_chars']} 字 · "
              f"弹幕 {ev['n_danmaku']} · 评论 {ev['n_comment']} · "
              f"时长 {ev['duration']}s")
        print(f"    弹幕样本: {ev['danmaku_text'][:80]}")
        print(f"    评论样本: {ev['comment_text'][:80]}")
        print()
    con.close()
