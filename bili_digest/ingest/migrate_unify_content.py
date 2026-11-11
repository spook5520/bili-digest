#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
migrate_unify_content —— 统一「内容」概念

概念层的问题（见 docs-概念审计.md 问题 1）：
  同是「对内容的再加工」，产出物却落在三处，检索可见性各不相同：
    subtitle_seg（切分产物）  → content_block  → 可检索
    summary/insights（提炼）  → derived        → 不可检索
    annotation（人的批注）    → annotation 表  → 不可检索

降维后的做法：承认「加工产出物也是内容」，给 content_block 增加内容的
来源维度，而不是新建表或把派生物散在各处。

新增两列：
  origin    'captured'（抓来的） | 'derived'（产出的）
  producer  'bili_digest' | 'seg_boundary' | 'extract' | 'human'

导入范围（只导入「文本可检索」的派生物）

  ★ 清单必须覆盖 derived 表里【每一种】kind（2026-11-11 补全）。
    此前只列了一半，而后加的 seg_summary / growth / audience / material_state
    一个都没写 —— 于是「某个 kind 该不该导入」这个决定散在两处：
    这里是散文，代码里是字典，而代码不读散文，也没有机器对账。
    实测 9 种 kind 里，唯一既不在导入清单、也不在排除说明的是 material_state。

  两段分开写，因为它们是两个不同的集合（★ 2026-11-11 更正）：

    derived.kind → content_block.kind 的导入字典  IMPORT_DERIVED，6 个成员
    独立表 annotation 的导入                        它不在这张字典里

  derived 导入（6 种）：
  ✓ summary        条目摘要      检索价值最高
  ✓ key_points     知识要点
  ✓ insights       洞察（含证据时间戳）
  ✓ seg_summary    分段摘要      比整条 summary 更细，检索更准
  ✓ growth         素材增长说明  少（实测 1 条），但文本可检索
  ✓ audience       观众视角      提炼产物之一，也是「观众怎么看」的检索入口

  derived 排除（3 种）：
  ✗ topics         是标签不是正文；已用于 graph，导入反而污染检索
                   （此前把 topics 当检索入口试过，实测无收益）
  ✗ scores         纯数值，无文本可检索
  ✗ material_state 增量提炼的素材指纹（kind/字数/块数的快照），
                   是状态不是内容 —— 它存在的意义就是让下一轮
                   判断「素材变了没有」，导进检索毫无用处

  另有 annotation（人的批注）：独立表，不走 IMPORT_DERIVED，单独导入。

  ★ 上一版这段写成「排除 audience、导入 6 项含 annotation」，与代码相反：
    IMPORT_DERIVED 里 audience 在、annotation 本来就不该在（它不是 derived.kind）。
    而「6 对 6」的数字巧合会让任何数个数式的核对误判成一致 ——
    所以判据只能靠下面的 assert，不能靠数。

用法：
  python migrate_unify_content.py --check     迁移前检查（不改库）
  python migrate_unify_content.py --apply     执行迁移
"""

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


import hashlib
import json
import sqlite3
import sys
import time
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent
from bili_digest.schema.core_schema import block_hash, connect, now_sec  # noqa: E402
from bili_digest.paths import DB  # noqa: E402

# 现有 kind → (origin, producer)
BACKFILL = {
    "danmaku": ("captured", "bili_digest"),
    "subtitle": ("captured", "bili_digest"),
    "comment": ("captured", "bili_digest"),
    "meta": ("captured", "bili_digest"),
    "subtitle_seg": ("derived", "seg_boundary"),
}

# derived.kind → content_block.kind（导入的派生物）
# ★ 排除集显式写出来，并用下面的 assert 与导入集核对（2026-11-11）。
#
#   为什么需要这个常量：在这之前，「某个 derived.kind 该不该导入」这个判断
#   只存在于两处文字里 —— 本文件的 docstring 散文，和 IMPORT_DERIVED 字典本身。
#   代码不读散文，也没有任何机器对账。结果这一份 docstring 先后漂了两次：
#     ① 停在旧状态（缺 seg_summary / growth / audience / material_state）
#     ② 上一版写成「排除 audience」，而字典里 audience 一直在
#   第二次甚至看着一致 —— docstring 数出 6 项、字典也是 6 个成员，
#   但成员完全不同（docstring 把独立表 annotation 算进 derived.kind）。
#
#   判据必须可执行，不能靠数。
EXCLUDE_DERIVED = {
    "topics": "是标签不是正文；已用于 graph，导入反而污染检索",
    "scores": "纯数值，无文本可检索",
    "material_state": "增量提炼的素材指纹（kind/字数/块数快照），是状态不是内容",
}


def classify_kinds(kinds, imp=None, exc=None) -> dict:
    """把 kind 集合分成 both / unmapped / ghost 三档 —— 划分判据的【唯一实现】。

    ★ 为什么抽成纯函数（2026-11-11）：
      在这之前，同一段集合运算写了两遍 —— assert_kind_partition（写入路径，
      抛异常）和 check_kind_partition（健康检查，返回 dict）各一份。
      两条路径的结论靠人工对齐，下一改就会漂：上一版就是一边 ghost 抛、
      一边 ghost 只告警。

      抽出来之后，「同一个决定」只剩一份实现，两边只是对同一结果的
      两种呈现（抛 / 返回）。交叉验证不再需要 —— 因为没有第二份可对。

    参数 imp/exc 可注入，是为了让测试能在不碰真实库、不改全局常量的
    前提下验各档 —— 否则「同一输入喂两处」这件事只能靠外部搭台子。
    """
    imp = set(IMPORT_DERIVED if imp is None else imp)
    exc = set(EXCLUDE_DERIVED if exc is None else exc)
    kinds = set(kinds)
    both = sorted(imp & exc)
    unmapped = sorted(kinds - imp - exc)
    ghost = sorted((imp | exc) - kinds)
    # ghost 不算失败：部分提炼的库上，清单里必然有几个 kind 这批没跑到。
    # both / unmapped 是硬错误：任何库上都不该出现。
    return {"both": both, "unmapped": unmapped, "ghost": ghost,
            "ok": not (both or unmapped)}


def assert_kind_partition(kinds, imp=None, exc=None) -> None:
    """每个 derived.kind 必须在导入/排除中【恰好出现一次】。

    kinds 传实际出现过的 kind 集合（从库里读，或从测试的固定清单）。
    抛 AssertionError 而不是 warning —— 这类漂移一旦放过，检索行为会
    在无人察觉的情况下改变，而报告里看不出任何异常。

    判据来自 classify_kinds（唯一实现）；这里只负责把它变成异常。
    """
    r = classify_kinds(kinds, imp, exc)
    if r["both"]:
        raise AssertionError(
            "这些 kind 同时出现在导入和排除里：%s" % "、".join(r["both"]))
    if r["unmapped"]:
        raise AssertionError(
            "这些 kind 既没导入也没排除（新加的 kind 必须二选一）：%s"
            % "、".join(r["unmapped"]))
    # ★ ghost 不抛（2026-11-11）。理由与 check_kind_partition 一致：
    #   库里 growth 只有 1 条、seg_summary 只有 8 条 —— 任何「只跑了部分提炼」
    #   的库上，清单里都有几个 kind 这批数据还没跑到。那不是漂移，是还没跑到。
    #
    #   上一版这里是硬抛，于是 sync_derived 在部分提炼的库上每次都失败；
    #   而同一提交里 check_kind_partition 已经把 ghost 降成告警 ——
    #   两条路径对同一个状态给出了相反判据，正是这几轮一直在治的形状。
    #   现在两边一致：both / unmapped 抛，ghost 不抛。


IMPORT_DERIVED = {
    "summary": "summary",
    "key_points": "key_points",
    "insights": "insights",
    # growth（增量提炼的 diff）必须在这里 —— 否则它就是「产出了但检索不到」
    # 的静默降级：extract_incremental 写进 derived 表，但 sync_derived 不认它，
    # 于是「视频有热度后多了哪些观点」这件事在检索面上完全不可见。
    # 实测：跑通增量提炼后查 content_block，只有 summary/key_points/insights，
    # 没有 growth。（这条链路此前没跑过，所以缺口一直没暴露。）
    # seg_summary（段级导航摘要）—— 试点阶段加入。
    # 依据：Visual Agentic Memory (2605.16481) 的「时间通路 = 事件摘要」
    # 与 JAM (2609.34385) 的「完整原始历史 + 紧凑导航摘要」两篇独立指向同一缺口：
    # 只有原始观测那一层不足以做长时轴检索，需要一个段级的导航层。
    "seg_summary": "seg_summary",
    "growth": "growth",
    # audience（观众视角）同理 —— 它是提炼产物之一、也是「观众怎么看」的检索入口。
    # topics 刻意不加：它是主题词（短、偏元数据），索引进内容块只会变噪声
    # （此前把 topics 当检索入口试过，实测无收益）。
    "audience": "audience",
}


def _hash(kind: str, text: str) -> str:
    """内容块指纹 —— 委托给 core_schema.block_hash（全项目唯一实现）

    原实现是 md5(f"{kind}||{text}")，与 add_block 的公式不同，
    导致同一文本经不同路径写入 hash 不同、唯一索引 idx_cb_hash 拦不住重复。
    """
    return block_hash(kind, text)


def _render(value) -> str:
    """把 derived 的 JSON 值渲染成可读文本"""
    from bili_digest.distill import extract as _ex  # cites 的兼容读取走它（见下方 cite_ids 调用）
    if value is None:
        return ""
    try:
        v = json.loads(value)
    except (ValueError, TypeError):
        return str(value)
    if isinstance(v, str):
        return v
    # growth 形态：{"new_points": [...], "new_audience": [...],
    #              "new_insights": [...], "revisions": [...], "growth_note": "..."}
    #
    # 必须专门渲染，否则会落到最后的 json.dumps —— 那样虽然也能索引，
    # 但内容块里是一坨 JSON 字面量，向量与 FTS 拿到的都是噪声
    # （键名、括号、引号都会被当成词）。
    # 而且这个形态的语义是「相对首次提炼的增量」，渲染时要带上这层含义，
    # 否则检索到它的人不知道「这些观点是后来才有的」。
    # seg_summary 形态：{"segments": ["1|说明", "2|说明", ...]}
    #
    # 渲染成「第N段：说明」而不是 JSON 字面量 —— 理由与 growth 一样：
    # 直接 dumps 会让键名、括号、引号进向量与 FTS，全是噪声。
    # 而分段编号要保留（它是时间顺序的锚），否则检索到的摘要不知道
    # 对应视频里哪一段 —— 而「定位到哪一段」正是这个层存在的目的。
    if isinstance(v, dict) and "segments" in v:
        parts = []
        for ln in (v.get("segments") or []):
            ln = str(ln).strip()
            if not ln:
                continue
            if "|" in ln:
                idx, desc = ln.split("|", 1)
                parts.append(f"第{idx.strip()}段：{desc.strip()}")
            else:
                parts.append(ln)
        return "  ".join(parts)
    if isinstance(v, dict) and ("new_points" in v or "growth_note" in v
                                or "new_insights" in v):
        parts = []
        note = (v.get("growth_note") or "").strip()
        if note:
            parts.append(f"（增量更新）{note}")
        elif any(v.get(k) for k in ("new_points", "new_insights", "new_audience")):
            parts.append("（增量更新）该条目的素材后来增长了，以下是新增内容")
        for key, label in (("new_insights", "新增结论"),
                           ("new_points", "新增要点"),
                           ("new_audience", "新增观众关注"),
                           ("revisions", "对既有结论的修正")):
            for x in (v.get(key) or []):
                if isinstance(x, dict):
                    body = x.get("claim") or x.get("text") or ""
                    # 走 cite_ids 而不是自己拼：cites 可能是
                    #   [82907, 82908]                        （旧）
                    #   [{"id": 82907, "quote": "原文片段"}, …] （新，带引文）
                    # 用 map(str, …) 会把新格式的整个 dict 打成字符串渲染进内容块。
                    # （改格式时只收口了 obsidian_out，漏了这里 —— 同型分叉又一次。）
                    cites = _ex.cite_ids(x.get("block_ids") or x.get("cites"))
                    if body and cites:
                        parts.append(f"[{label}] {body}（证据 {', '.join(map(str, cites))}）")
                    elif body:
                        parts.append(f"[{label}] {body}")
                    else:
                        parts.append(f"[{label}] {json.dumps(x, ensure_ascii=False)}")
                else:
                    parts.append(f"[{label}] {x}")
        return "\n".join(p for p in parts if p)
    if isinstance(v, list):
        parts = []
        for x in v:
            if isinstance(x, dict):
                # insights 形态：{claim, cites:[...]}
                # key_points 形态：{point, cites:[...]}
                claim = x.get("claim") or x.get("point") or x.get("text") or ""
                # 同上：cites 可能是 [{id, quote}]，不能直接 map(str, …)
                cites = _ex.cite_ids(x.get("cites"))
                if claim and cites:
                    parts.append(f"{claim}（证据 {', '.join(map(str, cites))}）")
                elif claim:
                    parts.append(claim)
                else:
                    parts.append(json.dumps(x, ensure_ascii=False))
            else:
                parts.append(str(x))
        return "\n".join(p for p in parts if p)
    return json.dumps(v, ensure_ascii=False)


def check(verbose: bool = True) -> dict:
    con = connect(DB)
    con.row_factory = sqlite3.Row
    cols = [r[1] for r in con.execute("PRAGMA table_info(content_block)")]
    has_cols = "origin" in cols and "producer" in cols

    out = {"has_columns": has_cols, "existing": {}, "to_import": {}}
    for r in con.execute("SELECT kind, COUNT(*) n FROM content_block "
                         "GROUP BY kind ORDER BY -n"):
        out["existing"][r["kind"]] = r["n"]

    # 待导入（排除已导入过的 —— 按 hash 幂等）
    for dk, ck in IMPORT_DERIVED.items():
        n = 0
        for r in con.execute("SELECT content FROM derived WHERE kind=?", (dk,)):
            t = _render(r["content"]).strip()
            if not t:
                continue
            h = _hash(ck, t)
            dup = con.execute(
                "SELECT 1 FROM content_block cb WHERE cb.kind=? AND cb.hash=?",
                (ck, h)).fetchone()
            if not dup:
                n += 1
        out["to_import"][f"derived.{dk}→{ck}"] = n

    ann = con.execute("SELECT COUNT(*) FROM annotation").fetchone()[0]
    already = 0
    for r in con.execute("SELECT item_uid, text FROM annotation"):
        t = (r["text"] or "").strip()
        if not t:
            continue
        h = _hash("annotation", t)
        if con.execute("SELECT 1 FROM content_block cb WHERE cb.kind=? AND cb.hash=?",
                       ("annotation", h)).fetchone():
            already += 1
    out["to_import"]["annotation→annotation"] = ann - already
    out["annotation_total"] = ann

    if verbose:
        print(f"  content_block 是否已有 origin/producer 列: "
              f"{'✓' if has_cols else '✗ 需添加'}")
        print(f"\n  现有内容块:")
        for k, n in out["existing"].items():
            print(f"    {k:<16} {n:>6}")
        print(f"\n  待纳入检索的派生物:")
        for k, n in out["to_import"].items():
            print(f"    {k:<28} {n:>5}")
        tot = sum(out["to_import"].values())
        print(f"    {'合计':<28} {tot:>5}")
    con.close()
    return out


def ensure_origin_cols(con) -> list:
    """确保 content_block 有 origin/producer 列（SQLite 的 ADD COLUMN 是 O(1)）"""
    cols = [r[1] for r in con.execute("PRAGMA table_info(content_block)")]
    added = []
    if "origin" not in cols:
        con.execute("ALTER TABLE content_block ADD COLUMN origin TEXT")
        added.append("origin")
    if "producer" not in cols:
        con.execute("ALTER TABLE content_block ADD COLUMN producer TEXT")
        added.append("producer")
    return added


def sync_derived(con, uid: str = None, verbose: bool = False) -> dict:
    """把 derived / annotation 渲染进 content_block —— **幂等**，提炼后应即时调用

    为什么必须有这个函数（而不是只靠 apply 跑一次）：
      提炼结果要写两条路 ——
        derived         原始记录（JSON，供 kb_item 展示结构化的要点/洞察）
        content_block   可检索的内容块（纳入向量与 FTS 索引）
      只写前者的话，这条提炼结果检索不到 —— 是静默降级。
      此前这件事只存在于 apply()（一次性迁移脚本）里，没有接进提炼流程，
      实测导致后来提炼的 4 条（用户手动给 BV 号跑的）全是
      「derived 有全套、content_block 里一块都没有」。

    uid 给定时只处理该条目（提炼后即时同步）；None 处理全部（补历史）。
    返回 {"summary": n, "key_points": n, ..., "annotation": n}
    """
    ensure_origin_cols(con)

    # ★ 写入前先对账 kind 划分（2026-11-11）。
    #
    #   健康检查是【事后】发现，这里才是【当场拦住】的位置 ——
    #   而这两个函数此前都只是定义，全库 0 调用点（项目已经踩过两次：
    #   core_schema.ensure 那次，以及 check_kind_partition 上一版）。
    #
    #   both / unmapped 会改变「哪一类提炼结果能进检索」，
    #   那正是最该在写入那一刻就炸的地方 —— 而不是等下次健康检查。
    #   ghost 不抛（部分提炼的库上必然有清单里没跑到的 kind）。
    try:
        _kinds = {r[0] for r in con.execute("SELECT DISTINCT kind FROM derived")}
    except sqlite3.OperationalError as _e:
        # ★ 只吞「表不存在」（2026-11-11）。
        #   OperationalError 不止覆盖表缺失 —— database is locked /
        #   disk I/O error / no such column / readonly database 都抛它。
        #   上一版一律吞掉 → 那些错误也被当成「旧库」跳过对账继续写入，
        #   而健康检查对同样的异常返回 ok=False + exit 1 ——
        #   两条路径对「读库失败算不算通过」又给出相反答案。
        if "no such table" in str(_e).lower():
            _kinds = None      # 旧库 / 初次建表，derived 表还没有
        else:
            raise              # 其它读库错误必须冒出去
    if _kinds is not None:
        # ★ 只吞「表不存在」这一种（2026-11-11）。
        #   上一版是 except Exception: pass —— 那会连 assert_kind_partition
        #   内部的 NameError / TypeError 一起吞掉，写入照常进行，
        #   而错误永远不可见。分不清「对账跑不起来」和「对账里出了 bug」，
        #   就等于没有对账。
        assert_kind_partition(_kinds)

    ts = now_sec()
    out = {}

    where = " WHERE item_uid=?" if uid else ""
    for dk, ck in IMPORT_DERIVED.items():
        n = 0
        for r in con.execute(
                f"SELECT item_uid, content, created_at FROM derived "
                f"WHERE kind=?{where.replace(' WHERE', ' AND') if where else ''}",
                ((dk, uid) if uid else (dk,))):
            t = _render(r["content"]).strip()
            if not t:
                continue
            h = _hash(ck, t)

            # ★ 先清掉该条目该 kind 的【旧提炼块】，再写当前的。
            #
            # 为什么必须删（实测踩到）：原实现只做「同 hash 不重复插入」，
            # 不同内容就新增 —— 于是同一个条目重新提炼一次，新旧两版都留下。
            # 实测 content_block 里有 30 组重复（每组 2 个，ts 一旧一新、字数不同），
            # 而 derived 侧只有一条（UNIQUE(item_uid,kind) 保证覆盖式）。
            #
            # 后果正是 Re3 (ACL 2026) 说的「过期文档干扰」：
            # 检索走的是 content_block，所以会把【旧版本的结论】也召回出来。
            # 我此前以为「覆盖式更新避免了这个问题」—— 那只对 derived 层成立。
            #
            # 判据：derived 是提炼产物的【单一真源】（一 kind 一条），
            # content_block 是它的【派生视图】—— 派生视图必须跟随真源，
            # 而不是自己累积历史。
            #
            # 注意只对提炼产物这么做：annotation 是【追加】语义（人的批注只会变多），
            # 所以下面的 annotation 分支不删。
            # ★ 先判「内容是否真的变了」—— 没变就整个跳过。
            #
            # 这一步是「幂等」的真实含义。原实现无条件「删旧块 → 插新块」：
            # 内容一字未变时也会重建，而重建意味着
            #   ① 块 id 变了（旧 id 删、新 id 插）
            #   ② 索引镜像被删（vec_state / block_fts）
            #   ③ 于是每次调用都留下「块在索引不在」的缺口，
            #      并且 usearch 里累积一批指向已删块的孤儿
            # 实测：反复调 sync 让 FTS/向量缺口反复出现（我修了三次），
            # 而 usearch 累积到 66409 条（当时库只有 60281 条）——
            # 那 6128 个孤儿里很大一部分就是这里的旧 id。
            #
            # 判据用 hash（内容指纹），不用「有没有块」——
            # 有块但内容变了（重新提炼）才该重建。
            existing = con.execute(
                "SELECT id, hash FROM content_block WHERE item_uid=? AND kind=?",
                (r["item_uid"], ck)).fetchall()
            if any(e["hash"] == h for e in existing):
                # 内容未变 → 什么都不动（块、FTS、向量都保持现状）
                n += 1
                continue

            old_ids = [e["id"] for e in existing]
            for bid in old_ids:
                con.execute("DELETE FROM content_block WHERE id=?", (bid,))
                # 索引镜像要同步，否则留下孤儿向量（此前专门写 GC 清过一次）
                try:
                    con.execute("DELETE FROM vec_state WHERE block_id=?", (bid,))
                except sqlite3.OperationalError:
                    pass
                try:
                    con.execute("DELETE FROM block_fts WHERE rowid=?", (bid,))
                except sqlite3.OperationalError:
                    pass

            cur = con.execute(
                "INSERT INTO content_block(item_uid,kind,offset_sec,seq,text,"
                "author,weight,extras,hash,created_at,origin,producer) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (r["item_uid"], ck, None, None, t, None, None, None,
                 h, r["created_at"] or ts, "derived", "extract"))
            n += 1
            # ★ 插入即建 FTS 索引 —— 本函数反复产生缺口的原因，必须在这里堵。
            #
            # 缺口怎么来的：上面删旧块时连带删了 vec_state 与 block_fts，
            # 而插入新块【只写 content_block】—— 于是每次调用都会留下
            # 「块在、索引不在」的状态。而本函数是【幂等、可反复调用】的
            # （提炼后调、step_index 时也调），所以缺口反复出现：
            # 实测我修了三次「427 个派生物块缺索引」（summary/key_points/
            # insights/audience/growth 合计），每次靠事后重建补上。
            # 「靠调用方随后索引」这个约定已经被证明记不住。
            #
            # 分工：FTS 在这里立即建（逐块、毫秒级、幂等）；
            # 向量【不在这里建】—— 编码一条要几十毫秒，本函数可能一次处理
            # 几百个块，放这里会把提炼流程拖住。向量由 index_item / step_index
            # 的批量路径补，那两处都有单一入口。
            # 代价：此后会短暂存在「FTS 有、向量缺」的窗口 ——
            # 但它是【可被检测】的（check_index 会报「库里有多少块没进向量」），
            # 而不像原来那样沉默。
            try:
                from bili_digest.schema.core_schema import index_block as _ib
                _ib(con, cur.lastrowid, t, r["item_uid"], ck)
            except Exception:
                pass

    # 人的批注（也是内容，也该能检索到）
    n_ann = 0
    sql = "SELECT item_uid, text, created_at FROM annotation"
    args = ()
    if uid:
        sql += " WHERE item_uid=?"
        args = (uid,)
    for r in con.execute(sql, args):
        t = (r["text"] or "").strip()
        if not t:
            continue
        h = _hash("annotation", t)
        if con.execute("SELECT 1 FROM content_block WHERE kind=? AND hash=?",
                       ("annotation", h)).fetchone():
            continue
        con.execute(
            "INSERT INTO content_block(item_uid,kind,offset_sec,seq,text,"
            "author,weight,extras,hash,created_at,origin,producer) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (r["item_uid"], "annotation", None, None, t, None, None, None,
             h, r["created_at"] or ts, "derived", "human"))
        n_ann += 1
    if n_ann:
        out["annotation"] = n_ann
    con.commit()
    if verbose:
        print(f"    派生物入检索: {out or '无新增'}")
    return out


def apply(verbose: bool = True) -> dict:
    con = connect(DB)
    con.row_factory = sqlite3.Row
    con.execute("BEGIN")

    # ① 加列（SQLite 的 ADD COLUMN 是 O(1) 元数据操作）
    cols = [r[1] for r in con.execute("PRAGMA table_info(content_block)")]
    added = []
    if "origin" not in cols:
        con.execute("ALTER TABLE content_block ADD COLUMN origin TEXT")
        added.append("origin")
    if "producer" not in cols:
        con.execute("ALTER TABLE content_block ADD COLUMN producer TEXT")
        added.append("producer")

    # ② 回填现有块
    filled = 0
    for kind, (origin, producer) in BACKFILL.items():
        cur = con.execute(
            "UPDATE content_block SET origin=?, producer=? "
            "WHERE kind=? AND (origin IS NULL OR producer IS NULL)",
            (origin, producer, kind))
        filled += cur.rowcount
    # 未列在 BACKFILL 里的 kind（防御：未来新增的 kind）
    cur = con.execute("UPDATE content_block SET origin='captured', "
                      "producer='unknown' WHERE origin IS NULL")
    filled += cur.rowcount

    # ③ 导入派生物
    ts = now_sec()
    imported = {}
    for dk, ck in IMPORT_DERIVED.items():
        n = 0
        for r in con.execute(
                "SELECT item_uid, content, created_at FROM derived WHERE kind=?",
                (dk,)):
            t = _render(r["content"]).strip()
            if not t:
                continue
            h = _hash(ck, t)
            if con.execute(
                    "SELECT 1 FROM content_block WHERE kind=? AND hash=?",
                    (ck, h)).fetchone():
                continue
            con.execute(
                "INSERT INTO content_block(item_uid,kind,offset_sec,seq,text,"
                "author,weight,extras,hash,created_at,origin,producer) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (r["item_uid"], ck, None, None, t, None, None, None,
                 h, r["created_at"] or ts, "derived", "extract"))
            n += 1
        imported[f"derived.{dk}"] = n

    # ④ 导入人的批注
    n_ann = 0
    for r in con.execute("SELECT item_uid, text, created_at FROM annotation"):
        t = (r["text"] or "").strip()
        if not t:
            continue
        h = _hash("annotation", t)
        if con.execute("SELECT 1 FROM content_block WHERE kind=? AND hash=?",
                       ("annotation", h)).fetchone():
            continue
        con.execute(
            "INSERT INTO content_block(item_uid,kind,offset_sec,seq,text,"
            "author,weight,extras,hash,created_at,origin,producer) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (r["item_uid"], "annotation", None, None, t, None, None, None,
             h, r["created_at"] or ts, "derived", "human"))
        n_ann += 1
    imported["annotation"] = n_ann

    # ⑤ 索引（给新列建索引，按 origin 过滤时用得到）
    con.execute("CREATE INDEX IF NOT EXISTS idx_cb_origin "
                "ON content_block(origin, kind)")
    con.commit()

    total = con.execute("SELECT COUNT(*) FROM content_block").fetchone()[0]
    by_origin = {r[0]: r[1] for r in con.execute(
        "SELECT COALESCE(origin,'?'), COUNT(*) FROM content_block GROUP BY origin")}
    con.close()

    r = {"added_columns": added, "backfilled": filled,
         "imported": imported, "total_blocks": total,
         "by_origin": by_origin}
    if verbose:
        print(f"  新增列: {added or '（已存在）'}")
        print(f"  回填现有块: {filled} 条")
        print(f"  导入派生物:")
        for k, v in imported.items():
            print(f"    {k:<22} {v:>5}")
        print(f"\n  内容块总数: {total}")
        print(f"  按来源分布: {by_origin}")
        print(f"\n  [!] 索引已失效 —— 必须重建：python build_kb_index.py")
    return r


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="统一内容概念：把派生物纳入内容块")
    ap.add_argument("--check", action="store_true", help="只检查（不改库）")
    ap.add_argument("--apply", action="store_true", help="执行迁移")
    a = ap.parse_args()

    if a.apply:
        t0 = time.time()
        apply()
        print(f"  耗时 {time.time()-t0:.1f}s")
    else:
        check()


if __name__ == "__main__":
    main()
