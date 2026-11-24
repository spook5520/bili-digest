#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
obsidian_out —— 把知识库条目输出为 Obsidian Markdown 笔记

吸收并改造自 Rimagination/bili-note 的两个机制：

1. note_budget（按预算写）
   bili-note 的做法：按时长/字幕字数/证据块/评论量/互动质量算推荐字数区间，
   写前定标、写后验收，避免「长课和短视频写差不多字数」。
   这里沿用同样的思路，但预算从知识库现有数据算出，不需要额外的 LLM 调用。

2. visual_dependency（覆盖度声明）
   bili-note 的洞察：字幕字数偏少不等于内容少，可能核心信息在画面
   （PPT/板书/代码演示/无解说片段）。
   这里把它简化成可计算的密度指标，在笔记顶部声明覆盖范围，
   避免把稀疏字幕写成完整解析。

输出约定（Obsidian 侧）：
  · frontmatter 用 YAML，键名固定，便于 Dataview 查询
  · 正文引用用 [n] 编号，编号表放在文末，不把内部 ID 堆到正文
  · 双链用于关联同 UP / 同标签 / 同主题的已有笔记
  · 原文归档与笔记分离，笔记里只留链接
"""

import os as _os
import re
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
    try:
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

from bili_digest.schema.core_schema import (KIND_COMMENT, KIND_DANMAKU, KIND_SUBTITLE,
                         KIND_SUBTITLE_SEG, connect)

# ── 预算表：按时长分档给出笔记字数区间 ──
# (时长上限秒, 笔记字数下限, 上限, 压缩比目标)
BUDGET_TIERS = [
    (300,     200,   500, 12),      # <5min   短内容，写要点即可
    (900,     400,   900, 15),      # 5-15min
    (1800,    700,  1500, 18),      # 15-30min
    (3600,   1200,  2500, 22),      # 30-60min
    (10**9,  1800,  4000, 28),      # >60min  长课，需要完整知识结构
]

# 覆盖度判定：字幕密度（字/秒）
DENSITY_COMPLETE = 2.0   # ≥ 正常语速解说
DENSITY_PARTIAL = 1.0    # 偏稀疏，可能有画面承载信息
# < DENSITY_PARTIAL 视为稀疏

CALLOUT_SPARSE = (
    "> [!warning] 覆盖度声明\n"
    "> 本视频字幕密度偏低（{cps:.2f} 字/秒，正常解说约 2.5），"
    "核心信息可能位于画面、PPT、板书或代码演示中。\n"
    "> 本笔记仅覆盖字幕与互动内容，未包含视觉信息，"
    "如需完整理解请参照原视频。\n"
)


# ── 共享只读向量索引 ──
#
# 为什么需要（2026-11-04）：suggest_related 里原本每篇都新建一次
# VectorIndex(str(VEC), readonly=True) —— 而它的 __init__ 会 mmap 那个
# 587 MB 的文件。1,295 篇 = mmap 1,295 次，实测 3.7 秒/篇。
#
# 而 readonly=True 的实例是可复用的（只读、不写、不改状态）。
# 共享之后同一批计算从 80 分钟降到个位数分钟。
_SHARED_VI = {}


def shared_vi():
    """进程内共享的只读向量索引；索引不可用时返回 None"""
    if "vi" not in _SHARED_VI:
        try:
            from bili_digest.retrieve import rag_core as _rc
            from bili_digest.paths import VEC as _VEC
            _SHARED_VI["vi"] = _rc.VectorIndex(str(_VEC), readonly=True)
        except Exception:
            _SHARED_VI["vi"] = None
    return _SHARED_VI["vi"]


def yaml_escape(v) -> str:
    """YAML 值转义：需要时加引号"""
    s = str(v)
    if not s:
        return '""'
    if re.search(r"[:#\[\]{}&*!|>'\"%@`]|^\s|\s$", s):
        return '"' + s.replace('\\', '\\\\').replace('"', '\\"') + '"'
    return s


def note_filename(item: dict) -> str:
    """笔记文件名：标题优先，清理 Obsidian 非法字符

    Obsidian 文件名禁用 \\ / : * ? " < > |，
    且过长会被系统截断，所以限制到 80 字符并保留 bvid 后缀以防重名。

    **方括号也要清理** —— 这是踩过的坑：
      B站标题常有「[中配]」「【熟肉】」这类前缀，文件名带 [ ] 时，
      Obsidian 的 [[双链]] 会与它冲突，渲染成 [[[中配]xxx]]] 这种三层括号，
      链接直接失效。所以 [ ] 统一换成全角（保留可读性）。
      pid 后缀也从 [pid] 改成 (pid) —— 圆括号不与双链语法冲突。
    """
    title = (item.get("title") or "未命名").strip()
    # ★ / 回退成 _（2026-11-09）。当天曾改成全角 ／ 想让「CI/CD」可读，
    #   但那条改动引入了更贵的代价：
    #
    #     write_note 有一条「磁盘上已有同 uid 的旧文件就沿用旧名」的规则
    #     （本文件 1247 行），因为改名会让所有 [[双链]] 静默失效。
    #     于是 / -> ／ 之后，磁盘上留着旧名「…GNU_Linux…」，而 write_moc
    #     现算新名「…GNU／Linux…」—— 两处口径分叉，_主题 目录里立刻
    #     冒出 122 个悬空链接（涉及 48 个目标）。
    #
    #   收益是 2 篇文件名好看一点，代价是 122 个断链 —— 不成比例。
    #   可读性另有出路：[[文件名|显示别名]]，只改显示不动锚点。需要时再加。
    title = re.sub(r'[\\/:*?"<>|]', "_", title)
    title = title.replace("[", "【").replace("]", "】")
    # ★ # 也必须清理，而且比方括号更隐蔽：
    #   Obsidian 的 [[笔记#小节]] 语法里 # 是「跳到某小节」的分隔符，
    #   而 B站标题大量带 #话题#（实测 53/6240 个双链因此断掉）：
    #     [[某标题…挑战一下这个~#打印机#联想M1024…(BVxxxxxxxxxx)]]
    #   Obsidian 读成「笔记『在某鱼看到…』的『打印机#联想…』小节」，
    #   而磁盘上没有那个文件 —— 链接直接失效，且不报错。
    title = title.replace("#", "＃")
    # 控制字符必须清掉：NUL 会让 write_text 抛 ValueError: embedded null
    # character。实测 1271 条里 1 条的 B站标题含 \x00（"…看\x00\x00简介"）。
    title = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", title)
    title = re.sub(r"\s+", " ", title).strip()
    if len(title) > 80:
        title = title[:80].rstrip()
    pid = item.get("item_id") or ""
    return f"{title} ({pid}).md" if pid else f"{title}.md"


def compute_budget(item: dict, blocks: list[dict]) -> dict:
    """算本条笔记的写作预算

    输出与 bili-note 的 note_budget.json 对齐的字段，
    但全部由本地数据推导，无额外模型调用。
    """
    dur = max(item.get("duration_sec") or 0, 1)
    # ★ 字幕量按【段落块】subtitle_seg 算 —— 项目的切分策略是「段落块参与检索，
    #   细块只留作时间定位」，所以新条目往往只有 subtitle_seg 没有 subtitle。
    #   实测：148 个有字幕的条目里 128 个【没有 subtitle 块】，此前只查
    #   KIND_SUBTITLE 导致这 128 条（其中 127 条已有提炼）字数算成 0
    #   → 覆盖度误判 sparse → 导出的笔记只有一条覆盖度警告、没有内容。
    #   这里【不能相加】：subtitle_seg 是从 subtitle 切出来的，两者都有时相加
    #   会重复计数。口径与 extract.py:177「优先用分段，没有才用原始行」一致。
    sub = [b for b in blocks if b["kind"] == "subtitle_seg"]
    if not sub:
        sub = [b for b in blocks if b["kind"] == KIND_SUBTITLE]
    dms = [b for b in blocks if b["kind"] == KIND_DANMAKU]
    cms = [b for b in blocks if b["kind"] == KIND_COMMENT]

    sub_chars = sum(len(b["text"]) for b in sub)
    cm_chars = sum(len(b["text"]) for b in cms)
    dm_chars = sum(len(b["text"]) for b in dms)
    total_chars = sub_chars + cm_chars + dm_chars

    lo, hi, ratio = BUDGET_TIERS[-1][1:]
    for limit, l, h, r in BUDGET_TIERS:
        if dur <= limit:
            lo, hi, ratio = l, h, r
            break

    # 证据不足时下调预算（没材料写不出长笔记，硬写就是注水）
    if total_chars < 500:
        lo, hi = int(lo * 0.4), int(hi * 0.5)
    elif total_chars < 2000:
        lo, hi = int(lo * 0.7), int(hi * 0.8)

    # 互动质量倍率：高赞评论多说明值得展开讨论
    hi_cm = len([b for b in cms if (b.get("weight") or 0) >= 20])
    quality_mult = min(1.0 + hi_cm / 20.0, 1.5)
    hi = int(hi * quality_mult)

    cps = sub_chars / dur
    if cps >= DENSITY_COMPLETE:
        coverage = "complete"
    elif cps >= DENSITY_PARTIAL:
        coverage = "partial"
    else:
        coverage = "sparse"

    return {
        "duration_sec": dur,
        "subtitle_chars": sub_chars,
        "subtitle_count": len(sub),
        "danmaku_count": len(dms),
        "comment_count": len(cms),
        "high_like_comments": hi_cm,
        "total_chars": total_chars,
        "word_budget": [lo, hi],
        "compression_target": ratio,
        "actual_compression": round(total_chars / max(hi, 1), 1),
        "visual_dependency": {
            "chars_per_sec": round(cps, 2),
            "coverage": coverage,
            "needs_visual_review": coverage == "sparse",
            "warnings": (
                ["字幕密度低，核心信息可能在画面"]
                if coverage == "sparse" else
                (["字幕密度偏低，建议核对画面"] if coverage == "partial" else [])
            ),
        },
    }


# 采集/处理过程留下的标记，不是内容标签。放进 frontmatter 的 tags 会污染
# Dataview 查询（实测 any_austin 35 次、字幕串轨已清理 9 次，都是批次或处理标记）。
_TECH_TAG = re.compile(r"^(any_|kb_)|已清理|已修复|串轨|重建")


def build_frontmatter(item: dict, budget: dict, tags: list[str],
                      collections: list[str], topics: list = None,
                      prov: dict = None) -> str:
    """生成 YAML frontmatter（键名固定，便于 Dataview 查询）"""
    # ★ 从 14 字段裁到 7（2026-11-04）。判据不是「字节占比」，是【它服务哪一期】：
    #
    #   筛选期（决定读不读这一篇）—— 保留：
    #     uid（程序主键，回跳库）· title（BLUF 需要的上下文）· duration（判值不值得看）
    #     author / published / saved（Dataview 按人/时间筛）· topics · collections
    #
    #   删掉的 7 个，各有具体理由：
    #     platform   与 uid 的 "bilibili:" 前缀完全重复
    #     item_id    是 uid 的后半段，同一事实写两遍
    #     source     可由 item_id 拼出，且正文元信息行已有 [原视频](url) 链接
    #     author_uid 极少数场景才按 UP 的 uid 筛（按名字筛更常用）
    #     coverage / content_chars / word_budget  都是系统内部状态，不参与筛选
    #       —— 另一路审计的原话：frontmatter 是「预计算的低熵表示」，
    #          它的价值在【把搜索空间缩小】，内部状态不缩小任何空间。
    #
    #   为什么不能删光：BLUF（结论先行）成立的前提是读者知道「这期大概讲什么」，
    #   而 title + topics 恰好提供那个上下文。没上下文，结论先行「只是个穿了西装的标语」。
    lines = ["---"]
    lines.append(f"uid: {yaml_escape(item['uid'])}")
    lines.append(f"title: {yaml_escape(item.get('title') or '')}")
    if item.get("author_name"):
        lines.append(f"author: {yaml_escape(item['author_name'])}")
    if item.get("published_at"):
        lines.append(f"published: {_iso(item['published_at'])}")
    if item.get("saved_at"):
        lines.append(f"saved: {_iso(item['saved_at'])}")
    if item.get("duration_sec"):
        lines.append(f"duration: {item['duration_sec']}")
    # ★ 播放量（2026-11-04）。以前没写，所以 .base 里做不出「按播放量排序」的视图
    #   （实测 0/1271 篇 frontmatter 有 play 字段）。数据一直在库里：
    #   item.extras 的 `view` 键（B站 API 的字段名就是 view，不是 play），1187/1290 条有。
    try:
        _ex = item.get("extras")
        _d = json.loads(_ex) if isinstance(_ex, str) else (_ex or {})
        # view 和 play 是同一个概念（播放量）的两个键名 ——
        # 实测：旧抓取路径写 play（1187 条），新路径写 view（107 条），
        # 没有一条同时有两个。而这里只读 view，所以那 1187 条的 views 字段一直是空的。
        # 这是「写了但没接到出口」的第 N 次：数据在库里，前端只认一个键名。
        _v = _d.get("view") if _d.get("view") is not None else _d.get("play")
        if _v is not None:
            lines.append(f"views: {int(_v)}")
    except Exception:
        pass
    if collections:
        lines.append("collections:")
        for c in collections:
            lines.append(f"  - {yaml_escape(c)}")
    # 主题单列一个字段：正文里的 #标签 虽然 Obsidian 认，但不进 properties，
    # Dataview 查 tags 时看不到它。要能按主题查询，必须写进 frontmatter。
    # ★ tags 压成一行（2026-11-04）。实测：1282 篇里 frontmatter 中位 20 行、最大 33，
    #   而 topics（5 项）+ tags（10 项）两个数组就占 15 行 —— 摘要被推到第 25~40 行。
    #
    #   而 tags 是【UP 在平台上打的】，平台做过收敛（去重 974 个），
    #   它的用途是「这条视频在 B站属于什么分类」，不需要人一条条看。
    #   topics 才是导航入口（MOC 的依据）。
    #   → tags 降级成一行字符串，省 10 行；topics 保持数组（它要能被 Dataview 查）。
    if tags:
        lines.append("tags: " + yaml_escape(" ".join(tags)))
    if topics:
        lines.append("topics:" + "".join(
            "\n  - " + yaml_escape(t) for t in topics))
    # ★ 谱系标记（PROV 五问）。以前这些只在「处理记录」callout 里，机器读不到，
    #   于是「这条笔记是哪一版生成的」一直不可判 —— 不敢重导也不敢不重导。
    #   现在搬进 frontmatter，可机读、可筛选、可据此决定「同谱系保留 / 跨谱系丢弃」。
    if prov:
        if prov.get("who"):
            lines.append(f"gen_model: {yaml_escape(prov['who'])}")
        # ★ 不写生成时间（2026-11-04）。这一条是被实测否掉的：
        #   protoc 的头部注释有「生成器身份 / 使用禁令 / source / 生成器版本」四项，
        #   **唯独没有生成时间**；Vector DaVinci 把「不写时间戳」做成默认值，理由是
        #   「Timestamps are no longer written… by default. This prevents unnecessary
        #    rebuilds in build systems that track file modification times, such as Bazel」。
        #   goenums 的 issue 标题直接叫「Timestamp in generated code makes useless git diff」。
        #
        #   对本项目：1271 篇会反复重导，写 gen_at 会让每次重导 1271 个文件全变 ——
        #   而实际内容可能只变了几篇。那是纯粹的 diff 噪音。
        #
        #   改成写【源的状态】：内容没变 → 哈希不变 → 文件不变 → 没有 diff。
        if prov.get("hash"):
            lines.append(f"gen_src_hash: {yaml_escape(prov['hash'])}")
        if prov.get("what"):
            lines.append(f"gen_transcript: {yaml_escape(prov['what'])}")
        if prov.get("outcome") != "":
            lines.append(f"gen_tx_ratio: {prov['outcome']}")
        if prov.get("where"):
            lines.append(f"gen_refs: {yaml_escape(prov['where'])}")
        if prov.get("evidence_basis"):
            lines.append(f"evidence_basis: {yaml_escape(prov['evidence_basis'])}")
        if prov.get("status"):
            lines.append(f"status: {prov['status']}")
        # 图谱着色用：社区簇 id 与人可读的代表词（见 _provenance 里的说明）
        if prov.get("community") is not None:
            lines.append(f"community: {prov['community']}")
        if prov.get("comm_label"):
            lines.append(f"comm_label: {yaml_escape(prov['comm_label'])}")
    lines.append("---")
    return "\n".join(lines)


def _iso(ts) -> str:
    import datetime
    try:
        return datetime.datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d")
    except Exception:
        return ""


def fmt_loc(block: dict) -> str:
    """证据定位串

    ★ subtitle_seg 必须算进来。段落块是切分后的主力块（drop_lines 之后原始
      字幕行会被删），而一段引用绝大多数落在它上面 —— 只认 subtitle 的话，
      修好引用之后证据段会大面积没有时间戳，等于「可回查」只回查了半截。
      段落块的 offset_sec 是段首，精度到段（常 30~120 秒），所以标签用「段落」。
    """
    kind = block["kind"]
    if kind in (KIND_SUBTITLE, KIND_SUBTITLE_SEG, KIND_DANMAKU) \
            and block.get("offset_sec") is not None:
        m, s = divmod(int(block["offset_sec"]), 60)
        tag = {KIND_SUBTITLE: "字幕", KIND_SUBTITLE_SEG: "段落",
               KIND_DANMAKU: "弹幕"}.get(kind, "段落")
        return f"[{tag} {m:02d}:{s:02d}]"
    if kind == KIND_COMMENT:
        w = int(block.get("weight") or 0)
        who = block.get("author") or "匿名"
        return f"[评论 👍{w} {who}]"
    return ""


def _proc_record(con, item_uid: str, blocks: list) -> list:
    """处理记录（折叠 callout）：这条笔记是怎么来的、有哪些没解决

    对着同类的模板（Worker / 模型 / 工具 / 关键帧依据 / 未解决问题）填能填的那几项。
    **没写「工具」与「关键帧」** —— 我们不抽帧，写上去就是编。

    为什么必须折叠（[!note]-）：每篇多 10 行会把正文挤下去，
    而它 99% 的时间是没人看的 —— 只在「这条为什么没有引用」时才被点开。
    """
    L = ["> [!note]- 处理记录（点开看：这条是怎么来的）"]
    try:
        rows = con.execute(
            "SELECT kind, model, created_at FROM derived WHERE item_uid=? "
            "ORDER BY created_at DESC", (item_uid,)).fetchall()
    except Exception:
        rows = []
    models = sorted({r[1] for r in rows if r[1]})
    last = max([r[2] or 0 for r in rows], default=0)
    L.append("> 模型：%s" % ("、".join(models) if models else "无（该条没有 LLM 提炼记录）"))
    if last:
        L.append("> 提炼于：%s" % _iso(last))

    n_by = {}
    for b in blocks:
        n_by[b["kind"]] = n_by.get(b["kind"], 0) + 1
    name = {"subtitle_seg": "段落", "comment": "评论", "danmaku": "弹幕",
            "summary": "摘要", "meta": "元信息", "annotation": "批注"}
    parts = ["%s %d" % (name.get(k, k), v) for k, v in
             sorted(n_by.items(), key=lambda x: -x[1])[:6]]
    L.append("> 规模：%s" % (" · ".join(parts) if parts else "无内容块"))

    by_id = {b["id"]: b for b in blocks}
    # 走 extract.get_derived 而不是自己解 content 列 —— 项目里「同一逻辑两处实现」
    # 已经坑过一次（其中一处落后）。这里第一版自己解 content，结果拿到 0 条引用，
    # 而该条目实际有 4 条洞察各带 cites。
    cites = []
    try:
        from bili_digest.distill import extract as _ex
        for ins in (_ex.get_derived(con, item_uid).get("insights") or []):
            if isinstance(ins, dict):
                cites += ins.get("cites") or []
    except Exception:
        pass
    if cites:
        st = _cite_state(cites, by_id, con=con, item_uid=item_uid)
        L.append("> 引用：%d 条 · 可回查 %d · 重新对齐 %d · 仅编号 %d · 失效 %d · 错位 %d"
                 % (st["total"], len(st["ok"]), len(st["real"]), len(st["unk"]),
                    st["missing"], st["mismatch"]))
    else:
        L.append("> 引用：0 条（该条提炼没有给引用）")

    todo = []
    if cites and (st["missing"] or st["mismatch"]):
        if st["missing"]:
            todo.append("%d 条引用在原库中已找不到（块被重建过，引用未同步）" % st["missing"])
        if st["mismatch"]:
            todo.append("%d 条引用的引文与当前块对不上（可能指错了地方）" % st["mismatch"])
    if not models:
        todo.append("没有 LLM 提炼 —— 笔记只有原文与预算声明")
    L.append("> 未解决：%s" % ("；".join(todo) if todo else "无"))
    return L


def _provenance(con: sqlite3.Connection, item_uid: str) -> dict:
    """谱系标记：what / when / where / who / outcome

    全部从库里现算，不新采集 —— 这一组信息以前只存在于「处理记录」那段人读的
    callout 里，机器解析不到，所以「这条笔记是哪一版生成的」一直是不可判的。
    而不可判的代价是：不敢重导（怕冲掉旧数据），也不敢不重导（旧 bug 一直在）。

    where 这一格（源块 id）是唯一真正缺的 —— 现在用「笔记里引用的证据 id 是否还有效」
    来间接表达。它不完美（答不了「当时抄自哪个块」），但比空着强。
    """
    out = {"who": "", "when": "", "what": "", "outcome": "", "where": ""}
    try:
        r = con.execute(
            "SELECT model, MAX(created_at) ts FROM derived WHERE item_uid=? "
            "AND model IS NOT NULL AND model != ''", (item_uid,)).fetchone()
        if r:
            out["who"] = (r[0] or "").strip()
            out["when"] = int(r[1] or 0)
        kinds = {}
        for k, n in con.execute(
                "SELECT kind, COUNT(*) FROM content_block WHERE item_uid=? GROUP BY kind",
                (item_uid,)):
            kinds[k] = n
        # what：有没有正文（这是「源还完好吗」的唯一判据）
        _tx = kinds.get("subtitle", 0) + kinds.get("subtitle_seg", 0)
        _cm = kinds.get("comment", 0) + kinds.get("danmaku", 0)
        out["what"] = "has-transcript" if _tx else "no-transcript"
        # ★ evidence_basis：这条笔记的「依据」建立在什么之上（2026-11-04）
        #
        #   为什么加这个字段：实测 868 条 summary 里 807 条（93%）是从评论推的，
        #   而这件事【从摘要本身看不出来】—— 它读起来和从正文提炼的一模一样。
        #
        #   更麻烦的是它是一条推断链而不只是一层转述（Shumailov et al., Nature 2024
        #   讲的是「越训越差」，我们这是「越传越偏」）：
        #     视频原话 -> 观众用 AI 总结了一版（152250 条评论里有 15 条这种）
        #     -> 我们的模型读评论提炼 -> 用户读到「这视频讲了 X」
        #   每一层都「忠实地转述了它读到的东西」，所以没有任何一层会报错。
        #
        #   而标注比评测便宜：实体覆盖率要 <1ms/条、SummaC 要 50~200ms/条、
        #   QAFactEval 要 ¥0.008/条 —— 而这个标签零成本，且用户一看就懂。
        if _tx and _cm:
            out["evidence_basis"] = "mixed"
        elif _tx:
            out["evidence_basis"] = "transcript"
        elif _cm:
            out["evidence_basis"] = "comment-only"
        else:
            out["evidence_basis"] = "none"
        out["n_tx"] = _tx
        out["n_cm"] = _cm

        # ★ status：这条笔记处在生命周期哪一步（2026-11-04 加）
        #
        #   为什么要单独一个字段而不是用 lifecycle.tier：
        #   实测那两者【几乎正交】——
        #     tier=raw 483 条里 436 条有 summary（而「raw」本该是「没提炼」）
        #     tier=cache 376 条里 343 条没 summary
        #   **tier 表达的是「存储策略」（哪些值得花空间），不是「提炼状态」。**
        #
        #   而按 faceted classification（Ranganathan 1933 的 PMEST）：
        #   「no single axis captures what a document IS」——
        #   一个字段只能表达一个 facet，硬塞会让另一个维度的信息丢失。
        #
        #   四档（单值 + 闭合枚举，所以该是 frontmatter 而不是 tag）：
        #     raw       抓到了，还没提炼
        #     derived   提炼过（有 summary）
        #     reviewed  人看过并确认（现在 0 篇，字段先留着）
        #     archived  决定不再维护（版本过时 / 内容失效）
        #
        #   ★ archived 接的是 supersede.py 已有的能力：它检测「有更新版本」，
        #     但那结果此前没进任何字段 —— 于是「这条过时了」只存在于脚本输出里。
        # 有任意提炼产物就算 derived —— 不能只看 kind='summary'
        #
        # 实测踩到：405 篇 status=raw 里，304 篇（75%）其实有 topics 但没 summary，
        # 而它们的 lifecycle.tier 是 knowledge 182 / raw 116 —— 连分级都过了。
        # 只看 summary 会让「提炼了但 summary 失败」的条目永远停在 raw。
        try:
            _has_sum = con.execute(
                "SELECT 1 FROM derived WHERE item_uid=? AND kind IN ('summary','topics') LIMIT 1",
                (item_uid,)).fetchone() is not None
        except Exception:
            _has_sum = False
        _sup = ""
        try:
            _r2 = con.execute(
                "SELECT 1 FROM supersede WHERE item_uid=? LIMIT 1",
                (item_uid,)).fetchone()
            if _r2:
                _sup = "archived"
        except Exception:
            pass
        if _sup:
            out["status"] = _sup
        elif _has_sum:
            out["status"] = "derived"
        elif _tx or _cm:
            out["status"] = "raw"
        else:
            out["status"] = "raw"

        # ★ community / comm_label：知识图谱的簇（2026-11-04 加）
        #
        #   为什么加：graph.json 的 colorGroups 此前按 evidence_basis 分色，
        #   而那表达的是「证据类型」不是「知识结构」—— evidence_basis 只有 4 个值，
        #   其中 comment-only(540) + none(313) = 67% 是灰和红，
        #   于是图谱看上去就是「一片灰 + 几块红」的双色。
        #
        #   而 community 表有 104 个簇（前 8 个覆盖 41% 的条目），
        #   rep_terms 还是人可读的（「科普」「效率工具」「安卓逆向」）——
        #   那才是图谱该用的颜色维度。
        try:
            _cr = con.execute(
                "SELECT comm_id, size, rep_terms FROM community WHERE item_uid=?",
                (item_uid,)).fetchone()
            if _cr:
                out["community"] = _cr[0]
                out["comm_size"] = _cr[1]
                try:
                    _terms = json.loads(_cr[2] or "[]")
                except Exception:
                    _terms = []
                out["comm_label"] = (_terms[0] if _terms else "")
        except Exception:
            pass
        # outcome：正文块占全部块的比例（粗粒度，但可判「这份笔记覆盖了多少原话」）
        tot = sum(kinds.values()) or 1
        out["outcome"] = round(100.0 * (kinds.get("subtitle_seg", 0)
                                        + kinds.get("subtitle", 0)) / tot, 1)
        # where：笔记里引用的块 id 有多少还在（0 表示全断，-1 表示没有引用）
        n_ref = con.execute(
            "SELECT COUNT(*) FROM derived WHERE item_uid=? AND kind='insights'",
            (item_uid,)).fetchone()[0]
        out["where"] = ("refs:%d" % n_ref) if n_ref else "no-refs"
    except Exception:
        pass
    return out


def _collect_note_context(con: sqlite3.Connection, item_uid: str) -> dict:
    """收集笔记所需的全部数据（纯读取，无判断）"""
    row = con.execute("SELECT * FROM item WHERE uid=?", (item_uid,)).fetchone()
    if not row:
        raise SystemExit(f"知识库中没有 {item_uid}")
    ctx = {"item": {k: row[k] for k in row.keys()}}

    # ★ 谱系标记（2026-11-04）。判据不是「记几个字段」，是 NIST AU-3 那条：
    #   「给定这份记录，能不能回答 what / when / where / who / outcome 五问」。
    #   缺任何一个，记录就只是「无法可靠重建的碎片」。
    #
    #   而这五项本项目的现状是：
    #     who / when   原来只在「处理记录」callout 里（人读的文本，机器解析不到）
    #     what         原来只能从「规模：」那行读
    #     outcome      原来只能从「引用：N 条…」那行读
    #     where        ★ 从来没有（源块 id 列表）
    #   也就是说：不是缺数据，是把已有的数据留在了人读的地方。
    #
    #   另一个佐证：这些困境的技术根源是【粒度太粗，所以只能全有或全无】——
    #   没有 where 就答不了「这 3 条引用当时抄自哪个块」，于是只能整篇保留或整篇重导。
    ctx["prov"] = _provenance(con, item_uid)
    ctx["blocks"] = [{k: r[k] for k in r.keys()} for r in con.execute(
        "SELECT id,kind,offset_sec,seq,text,author,weight FROM content_block "
        "WHERE item_uid=?", (item_uid,))]
    # 处理记录（折叠 callout）：与 supersede_lines 同一做法 —— 在这里预算成
    # ready-to-render 的行，因为 _plan_sections 是纯逻辑、没有 con。
    try:
        ctx["proc_lines"] = _proc_record(con, item_uid, ctx["blocks"])
    except Exception:
        ctx["proc_lines"] = []
    ctx["tags"] = [r[0] for r in con.execute(
        "SELECT name FROM tag WHERE item_uid=?", (item_uid,))
        if not _TECH_TAG.search(r[0])]
    ctx["colls"] = [r[0] for r in con.execute(
        "SELECT c.name FROM collection c JOIN collection_member m "
        "ON m.collection_id=c.id WHERE m.item_uid=?", (item_uid,))]
    # 有 MOC 的主题（成员 >= 3，与 write_moc 的口径一致）。
    # 主题段要据此决定用双链还是 hashtag：链到不存在的笔记会得到悬空链接，
    # 在 Graph View 里表现为一个孤立的小点，比不链更差。
    try:
        ctx["moc_topics"] = {r[0] for r in con.execute(
            "SELECT topic FROM topic_member GROUP BY topic HAVING COUNT(*) >= 3")}
    except sqlite3.OperationalError:
        ctx["moc_topics"] = set()
    # 同项目的新版：旧的那篇要在顶部标出来（见 output/supersede.py）
    #
    # ★ 在这里预算成 ready-to-render 的行，而不是在 _plan_sections 里现算 ——
    #   那个函数没有 con（它是纯逻辑、可单测的），现算会 NameError，
    #   而外面一层 except 会把它吞掉，表现为「功能静默不生效」。
    try:
        from bili_digest.output import supersede as _sp
        _hit = _sp.find(con, item_uid)
        ctx["supersede_lines"] = _sp.render_lines(con, _hit) if _hit else []
    except Exception:
        ctx["supersede_lines"] = []
    return ctx


def _cite_state(cites, by_id, con=None, item_uid=None) -> dict:
    """核验引用 → 五态计数（不再是四态：bad 拆成「失效」与「错位」）

    为什么要拆：这两件事的可信度完全不同 ——
      missing   id 在库里查不到 —— 引用【丢了】，原文还在别处，能重提炼
      mismatch  id 在但引文不是该块的子串 —— 引用可能【指错了地方】，
                读者照着核对会发现原文对不上，这比丢失更糟（丢失至少看得出来）
    此前两者都记进 bad、渲染只说「失效」，等于把「指错了」藏进「找不到」。

    con/item_uid 可选：给了就能按 cite_hash 自愈 —— 块被重建后 id 变了，
    但内容哈希没变，于是能找回同一个块（同文本 ⇒ 同哈希 ⇒ 同块）。
    不给就退化成旧行为（只报缺失），所以旧调用点不传也不会坏。
    """
    from bili_digest.quality import fix_cites as _fc
    from bili_digest.distill import extract as _ex
    out = {"ok": [], "real": [], "unk": [], "healed": [],
           "missing": 0, "mismatch": 0, "total": 0}
    for c in (cites if isinstance(cites, list) else []):
        out["total"] += 1
        cid, q = _fc._id_of(c), _fc._quote_of(c)
        b = by_id.get(cid)
        healed = False
        if b is None and con is not None:
            try:
                row = con.execute("SELECT hash FROM cite_hash WHERE block_id=?",
                                  (cid,)).fetchone()
                if row and row[0]:
                    nid = con.execute(
                        "SELECT id FROM content_block WHERE item_uid=? AND hash=? LIMIT 1",
                        (item_uid, row[0])).fetchone()
                    if nid and nid[0] in by_id:
                        b, healed = by_id[nid[0]], True
            except Exception:
                pass
        if b is None:
            out["missing"] += 1
            continue
        # ★ offset_sec 为 None 时【不显示 00:00】—— 那是「没有时间戳」被静默兜成了 0。
        #   实测（2026-11-03）：全库 524 个时间戳里 259 个（49%）是 00:00，
        #   而它们绝大多数来自 derived 块的引用核对记账（那些块本来就没有时间轴）。
        #   显示成 00:00 会让人以为「这句话在第 0 秒」，是假定位。
        _off = b.get("offset_sec")
        ts = ("%02d:%02d" % divmod(int(_off), 60)) if _off is not None else ""
        # 自愈要独立记账：它与「引文对不对得上」是两件事 ——
        # 按哈希找回的块如果没有引文（旧格式），仍应计入自愈。
        if healed:
            out["healed"].append(ts)
        if not q:
            out["unk"].append(ts)
        elif q in (b["text"] or ""):
            if isinstance(c, dict) and c.get("realign"):
                out["real"].append(ts)
            else:
                out["ok"].append(ts)
        else:
            out["mismatch"] += 1
    return out


def _cite_note(st: dict) -> str:
    """段首的一行核验说明 —— 只在有异常时出现"""
    if not (st["real"] or st["unk"] or st["missing"] or st["mismatch"]):
        return ""
    bits = []
    if st["mismatch"]:
        bits.append("%d 条错位（id 在、但引文不是该块的原文）" % st["mismatch"])
    if st["missing"]:
        bits.append("%d 条失效（该 id 在库里已无对应块）" % st["missing"])
    if st["real"]:
        bits.append("%d 条由系统重新对齐（标 ↻，引文取自该块原文，但不是当初写的那句）"
                     % len(st["real"]))
    if st["unk"]:
        bits.append("%d 条只有 id 没有引文，无法自证（标 ?）" % len(st["unk"]))
    if st["healed"]:
        bits.append("%d 条按内容哈希找回（块被重建、id 变了）" % len(st["healed"]))
    return ("*引用核对：共 %d 条，%d 条原始可回查；%s。*"
            % (st["total"], len(st["ok"]), "；".join(bits)))


def _plan_sections(ctx: dict, provided: dict, con=None) -> list[tuple]:
    """决定「有哪些段、每段放什么」—— 纯逻辑，可单测

    返回 [(标题, 行列表, 级别), ...]；级别 'h2' / 'raw'（不做标题包装）
    这里不碰 Markdown 格式，只决定「要不要这段」
    """
    from bili_digest.distill import extract as _ex  # cites 的兼容读取走它（cites 可能是 [{id, quote}]）
    item, blocks = ctx["item"], ctx["blocks"]
    plan = []

    # 元信息行（人类可读；frontmatter 已有结构化版本）
    bits = []
    if item.get("author_name"):
        bits.append(f"UP：{item['author_name']}")
    if item.get("duration_sec"):
        m, s = divmod(item["duration_sec"], 60)
        bits.append(f"时长：{m}:{s:02d}")
    if item.get("published_at"):
        bits.append(f"发布：{_iso(item['published_at'])}")
    if item.get("saved_at"):
        bits.append(f"收藏：{_iso(item['saved_at'])}")
    if item.get("url"):
        bits.append(f"[原视频]({item['url']})")
    if bits:
        plan.append((None, [" · ".join(bits)], "raw"))

    # 复习段放在摘要之前：复习的第一步是「先别看下面」，所以它必须在所有
    # 给答案的段落之上。挪到文末就等于让人先把答案读完再自测 —— 那是无效复习。
    # 旧版提示：放在元信息之后、复习之前 —— 读者一打开就知道自己看的是旧做法
    if ctx.get("supersede_lines"):
        plan.append((None, ctx["supersede_lines"], "raw"))

    # ★ 摘要排在【复习】之前。
    #   实测（1271 篇体积分布）：摘要只占 4.7%，而复习占 17.7% ——
    #   复习段是 callout 折叠块，展开前就有 20+ 行，把摘要在阅读顺序里挤到第 40 行之后。
    #   一个想快速知道「这视频讲什么」的人，要在手机上划两屏才看到摘要。
    #   改顺序零成本：内容一字不改，只把结论挪到练习之前。
    if provided.get("summary"):
        plan.append(("摘要", [provided["summary"]], "h2"))

    # 画面描述：放在摘要之后、证据之前 —— 它和摘要都是「内容本身」，
    # 而它的粒度比摘要细（kb visual 从视频帧读出来的界面文字与操作步骤）。
    # 必须在 _append_top_comments 之前调用，否则「只有画面描述」的条目
    # 会先被判定成「没有证据 → 退回高赞评论」，而它连评论都没有。
    _append_visual_desc(plan, blocks)

    # ★ 复习段移到【文末】（2026-11-04）。
    #
    #   原设计是「先别看答案」，所以放在所有给答案的段落之前。
    #   但实测：quiz_card 0 行 / quiz_log 0 行 —— 自测题生成过 1271 次，答过 0 次。
    #   而它占的 28~39 行在阅读顺序的第 2 位，把真正的内容挤到了第 65 行之后。
    #
    #   更要紧的是逻辑：「复习」按字面意思发生在【读过之后】。
    #   放在摘要之前，等于让第一次打开的人先被考 —— 而这时他还不知道这视频讲什么，
    #   无从答起，只能跳过。**跳过一次之后就不会再回来**，这正是 0 次作答的成因。
    #
    #   留在文末的好处：读过内容的人，如果还想测自己，往下划就能看到；
    #   不想测的人（绝大多数）不会被它挡住。这是个【零成本改顺序】，内容一字不改。

    if provided.get("topics"):
        # 有 MOC 的主题写成双链 [[主题]]，没有的保持 hashtag。
        # 这一条是 Graph View 出现「视频 → 主题 → 另一个视频」这种形状的关键：
        # 双链才是边，hashtag 不是。实测 42 个主题有 MOC（成员 >= 3），
        # 它们覆盖了前 18 个高频主题，其余 696 个只有 1~2 个成员，不建 MOC。
        _moc = ctx.get("moc_topics") or set()
        parts = [(f"[[{t}]]" if t in _moc else f"#{t}") for t in provided["topics"]]
        plan.append(("主题", [" · ".join(parts)], "h2"))

    if provided.get("key_points"):
        # 兼容两种形态：字符串数组（旧）与 {point, cites} 数组（新）
        lines = []
        for p in provided["key_points"]:
            if isinstance(p, dict):
                txt = p.get("point") or ""
                # ★ 从「显示 id」改成「显示 quote」（2026-11-04）。
                #
                #   依据：我们的引用失效不是 link rot（外部资源腐烂），是 id rot
                #   （内部编号漂移）—— 一次 seg_boundary 重建让 6463 条引用同时失效。
                #   学术界的年化率模型在这里用不上（他们 70%/10 年，我们 81%/3 天）。
                #
                #   而五种修法里唯一「永不失效」的是「只存引文不存 id」：
                #   `cites = [{id: 318874, quote: "原文那句话"}]` —— quote 已经在库里，
                #   只是此前被当备用（失效时才拿来回查）。现在把它提到主位。
                #
                #   ReadTheDocs 链接最佳实践的原话：「链接文本要能独立成立，
                #   不依赖链接本身可用」—— id 死了，读者仍能从文本知道它指向什么。
                #
                #   显示第一个 quote 的前 26 字：再多要点就变长了，而这里的作用是
                #   「让读者知道这条判断有出处」，不是「把出处全文抄一遍」。
                _qs = [str(c.get("quote") or "").strip() for c in (p.get("cites") or [])
                       if isinstance(c, dict) and c.get("quote")]
                _q0 = next((q for q in _qs if q), "")
                if _q0:
                    _q0 = " ".join(_q0.split())[:26]
                    lines.append(f"- {txt}　<small>〔{_q0}…〕</small>")
                else:
                    # 〔推〕= 模型推断。有 cites 就是「有出处」，没有就是〔推〕。
                    #
                    # ★ 数字更新（2026-11-09）。原文写「现有 886 条 key_points
                    #   全部没有 cites」，而实测早已不是：
                    #     key_points  6374 条带 quote / 1864 条不带
                    #     insights    2047 条带 / 1416 条不带
                    #   886 那个数是更早一版库的规模，后来提炼补了 cites，
                    #   注释没跟着改 —— 而它看上去像实测，最容易误导下一个人。
                    #   判断逻辑本身没变：有 cites 标出处，没有标〔推〕。
                    lines.append(f"- 〔推〕{txt}")
            else:
                # 纯字符串要点（实测 523 条是这种，没有 cites）——
                # 无法判断来源，所以行级标〔推〕。这比段首声明更实用：
                # 标记跟着内容走，复制走仍在，扫读每行都有，对 AI 也在同一行。
                lines.append(f"- 〔推〕{p}")
        # ★ 标注来源未区分（2026-11-04）。
        #
        #   实测：`key_points` 是纯字符串列表（8/8 都是 str），`derived.evidence` 是空的 ——
        #   也就是说【提炼时就没记来源块】，无法追溯每条要点出自哪一块。
        #
        #   而库里块构成是 comment 73% · danmaku 24% · subtitle_seg 0.37% ——
        #   在这种比例下，「要点混入观众观点」不是风险，是概率上的高发。
        #   读者与 AI 看到的 8 条 bullet，没有任何信息能判断哪条是视频原话。
        #
        #   学术传统里这个问题的解法不是加前缀，是【物理分开容器】：
        #   Zettelkasten 把「文献笔记（含摘录与出处）」和「永久笔记（自己重述）」分两个盒子放，
        #   Cornell 分三栏。理由：「重述才是认知产物，摘录与重述是两种东西」。
        #   前缀只在行首有效 —— 扫读时第一个被跳过，对 AI 更无效（与正文同层级）。
        #
        #   但现在做不了物理隔离：要点根本没有来源字段。所以先【诚实标注」，
        #   而不是假装它们都有出处。重跑 868 条补 cites 约 ¥7.2 且结果会变，
        #   留到下一次批量提炼时一起做。
        # ★ 段首声明改行级标记（2026-11-04）。段首声明的问题是：",
        #   ① 在段首，读者要记住它再读下面 N 条；② 复制一条出去，声明不跟着走。",
        #   而行级标记〔推〕跟着内容走 —— 复制走仍在、扫读每行都有、对 AI 也在同一行。",
        #   （另一路的判断：段首声明最可能变成「第 14 段噪音」——本项目里",
        #    "复习段存在 1271 次、答过 0 次" 就是「多一段没人读」的现行证据。）
        plan.append(("知识要点", lines, "h2"))

    # ★ 章节（2026-11-04）—— 「这 45 分钟里每一段在讲什么」
    #
    #   为什么需要：摘要回答「整体讲了什么」（60~200 字），知识要点回答「几个论断」，
    #   但【没有一段回答「45 分钟里每一段在讲什么」】。想跳到某段只能去 B站开进度条。
    #
    #   做法：按 5 分钟窗口切，每组取【最长的 seg】当代表句。
    #   实测（另一路）：66 分钟的《计算机网络》切成 13 段，顺序与一门课几乎一致
    #   （07:39 分层 / 19:56 滑动窗口 / 23:03 CSMA/CD / 30:32 IP 首部 / 35:10 CIDR）。
    #   而「取最长 seg」优于「组内第一段」（那是上一组的尾巴）和「实词最密」（讲细节的句子）。
    #
    #   成本：纯计算，零 LLM、零网络。**这是「按需」的一部分 —— 写哪篇算哪篇。**
    #
    #   限制：切出来是「代表句」不是「标题」。「每一层只负责一部分功能…」是一句讲述，
    #   不是「3.1 分层模型」。要真标题得再过一次 LLM（约 ¥0.02/视频），先不做。
    if con is not None and blocks:
        try:
            # 用语义边界版（chapters_semantic），不是 5 分钟硬切版。
            # 实测：5 分钟硬切切出的是「时间片」不是「章节」——
            # 一节 40 分钟的课，真正章节可能是 8 个（5 分钟）也可能 3 个（13 分钟）。
            # 语义版切计算机网络得 8 章、间隔 9 分钟，几乎就是一节课的大纲。
            from bili_digest.output.chapter import chapters_semantic as _ch
            _ch_list = _ch(con, item.get("uid") or "")
            if _ch_list:
                lines = []
                for c in _ch_list:
                    _m, _s = divmod(c["t"], 60)
                    lines.append("- `%02d:%02d` %s" % (_m, _s, c["text"]))
                plan.append(("章节", lines, "h2"))
        except Exception:
            pass

    # 洞察：每条附证据时间戳（可追溯到字幕块）
    if provided.get("insights"):
        by_id = {b["id"]: b for b in blocks}
        lines = []
        n_bad = n_all = n_ok = n_unk = n_real = 0
        agg = {"total": 0, "ok": [], "real": [], "unk": [], "healed": [],
               "missing": 0, "mismatch": 0}
        for it in provided["insights"]:
            claim = it.get("claim") if isinstance(it, dict) else str(it)
            if not claim:
                continue
            # 引用要核验：能回查到原文才给时间戳。
            # 此前是无条件取 cite 指向的块 —— 块 id 会被复用（docs-cites修复.md），
            # 于是一半的洞察会显示【错误的时间戳】，读者照着去核对会发现原文对不上。
            _cs = (it.get("cites") or []) if isinstance(it, dict) else []
            _q = chr(96)
            st = _cite_state(_cs, by_id, con=con, item_uid=ctx["item"].get("uid"))
            agg["total"] += st["total"]
            agg["ok"] += st["ok"]
            agg["real"] += st["real"]
            agg["unk"] += st["unk"]
            agg["healed"] += st["healed"]
            agg["missing"] += st["missing"]
            agg["mismatch"] += st["mismatch"]
            tags = list(st["ok"]) + ["↻" + t for t in st["real"]] + [t + "?" for t in st["unk"]]
            line = "- " + claim
            # ★ 洞察段的时间戳：只留能查到块的那些（2026-11-04 修正）。
            #
            #   原先我把它整个关掉了，理由是「洞察段 76% 是 00:00 假定位」。
            #   那个判断只对了一半 —— 关掉之后连【能查到的】也不写了，等于把真值一起扔了。
            #
            #   实测数据（另一路查的）：derived.insights 是 [{"claim":..., "cites":[块id]}],
            #   时间戳从 cites 的 offset_sec 算出来，源数据还在：
            #     可解析 3611 条 -> 能查到块 2139 条（59.2%），查不到 1472 条（40.8%）
            #   -> 恢复渲染：约 1074 个能重建，约 740 个永久丢失（块 id 已失效）
            #   -> 不恢复：1814 个全部丢失，连那 1074 个能救的也不写
            #
            #   所以正确的做法是【分档】而不是【全关】：
            #     st["ok"]    引用与块都对得上  -> 直接写时间戳
            #     st["real"]  自愈过的（↻）     -> 写，但标 ↻
            #     st["unk"]   查不到块的        -> 【不写】—— 那是 00:00 的来源
            _ts_keep = list(st.get("ok") or []) + ["↻" + t for t in (st.get("real") or [])]
            if _ts_keep:
                line += "  " + _q + " ".join(_ts_keep) + _q
            if st["mismatch"]:
                line += "  " + _q + "⚠ %d 条错位" % st["mismatch"] + _q
            if st["missing"]:
                line += "  " + _q + "✗ %d 条失效" % st["missing"] + _q
            lines.append(line)
        if lines:
            note = _cite_note(agg)
            if note:
                lines = [note, ""] + lines
            plan.append(("洞察", lines, "h2"))

    # 证据：只列被引用的
    ev_ids = provided.get("evidence_ids") or []
    if ev_ids:
        by_id = {b["id"]: b for b in blocks}
        lines = []
        missing = 0
        for i, bid in enumerate(ev_ids, 1):
            b = by_id.get(bid)
            if b:
                lines.append(f"[{i}] {fmt_loc(b)} {_clip(b['text'])}{_anchor(b['id'])}")
            else:
                # 引用的块在库里已找不到 —— 此前是静默跳过，于是笔记看起来
                # 「证据完整」而实际少了几条。成因见 seg_boundary：它重建段落块
                # 时 DELETE + 重插，块 ID 全变，而 derived.cites 仍指向旧 ID。
                # 实测：238 条有引用的条目里 49% 至少有一条失效。
                missing += 1
        alive = len(lines)
        if missing:
            lines.append(f"*（另有 {missing} 条引用在原库中已找不到 —— "
                         f"块被重建过，引用未同步）*")
        if alive:
            _q = chr(96)
            lines = ["*行尾的 %s^b<id>%s 是块锚点：%s[[本笔记#^b<id>]]%s 与检索返回的 block 是同一个地址，可从笔记跳回被命中的那一段。*" % (_q, _q, _q, _q), ""] + lines
            plan.append(("证据", lines, "h2"))
        else:
            # ★ 全部引用都失效时不硬撑「证据」段。
            #   实测一条 7 条引用全丢的条目，导出的笔记里「证据」只有一句
            #   免责声明 —— 读者看到的是「有段落但没内容」，比没有这段更差。
            #   derived.cites 的旧格式（1348 条）只存 block_id、没有 quote，
            #   块重建后无法重映射，所以只能退回到现有素材。
            #
            # ★ 但「静默不显示」也是一种静默失效（2026-11-01 审计）：
            #   实测 28 篇笔记属于这一类（insights 有 cites、指向的块全被重建删除），
            #   读者只会看到「没有证据段」，不知道是「本来没有」还是「引用坏了」。
            #   fix_cites.repair 实测对这批是 unrecoverable（quote 在新块里也回查不到），
            #   所以修不了 —— 但可以说清楚。这里加一行说明，**不新建证据段**
            #   （新建只有一句免责声明的段落，比没有这段更差，见上面的判断）。
            if ev_ids:
                plan.append((None, ["*本条的 %d 条引用指向的块已被重建删除，无法回查 —— "
                                    "重新提炼可恢复，否则忽略本行。*" % missing], "raw"))
            _append_top_comments(plan, blocks)
    else:
        _append_top_comments(plan, blocks)

    if provided.get("related"):
        lines = []
        for group, names in provided["related"].items():
            if names:
                # 限 5 个：同标签只是最弱的一种关联，8 个里大半是「都打了同一个
                # 宽泛标签」的笔记，链接多了反而稀释「相关」的含义。
                # names[:2] -> names[:8]（2026-11-05）
                #
                # 用户要「每个都要互相关联」。而这里每组硬编码只渲染 2 条 ——
                # 前面三道闸（语义检索 3 条 / top_k 8 / _picked2 2）全放宽之后，
                # 平均仍卡在 2.55，就是因为【渲染层才是最后一道闸】。
                #
                # 依据（SIGIR 2015, Kelly & Azzopardi）：
                #   「显示 3 条的人会翻更多页，但总量约等于 10 条」-> 人需要约 10 条的量
                #   而「显示 10 条的人报告最难找到、工作量最大」（不显著，只当方向）
                # -> 取 8 条：在人需要的量级内，又不逼到 10 的上限。
                lines.append(f"**{group}**：" + " ".join(f"[[{n}]]" for n in names[:8]))
                lines.append("")
        if lines:
            plan.append(("相关笔记", lines, "h2"))

    # 复习段追加在最后（理由见上）
    if provided.get("review", True):
        from bili_digest.output import review_sheet as _rv
        rl = _rv.build_review_section(ctx, provided)
        if rl:
            plan.append(("复习", rl, "h2"))

    return plan


def _anchor(block_id) -> str:
    """把块 id 渲染成 Obsidian 块锚点，让笔记与检索指向同一个 thing

    为什么是「写」与「读」的桥：检索返回的是 content_block.id，而笔记此前只把
    引用渲染成数字（「证据 12, 34」），读者在笔记里跳不回去。加了锚点之后
    [[某篇笔记#^b211859]] 与检索返回的 block 211859 是同一个地址 ——
    这正是 Ingwersen 的 polyrepresentation 要求的前提：多表示必须能互相指认。

    为什么加 b 前缀，而不是裸 ^211859：
      第三方解析器（moss-core）实现的正则是「空格 + ^ + 字母数字连字符」，
      据此纯数字是合法的；但 Obsidian 本体无法在本机实测，而前缀让结果
      在任何一种读法下都成立。代价是链接多一个字符，收益是不依赖未验证的假设。
      要改回裸数字也只是一处改动（可撤销）。

    为什么只加在「单行段落」上：Obsidian 的块锚点作用于整段，
    多行段落（列表 / callout / 多行引用）的行尾语义实测不了 —— 见
    docs-块锚点桥接.md。这里只锚单行证据行与单行列表项，不碰多行结构。
    """
    # 前置空格由本函数负责：Obsidian 要求 ^ 前有空格，而调用点多处拼接。
    # 少一个空格在渲染上几乎看不出来，链接却会失效 —— 这类错误只能靠
    # 「唯一出口保证格式」来防，不能靠每个调用点记得加。
    if block_id in (None, ""):
        return ""
    return " ^b%s" % block_id


def _clip(text, limit: int = 240) -> str:
    """证据正文截断

    段落块（subtitle_seg）常 400~800 字，整段贴进「证据」等于在笔记里放第二份
    正文，读者反而找不到重点。时间戳在，回原文即可 —— 这里只留能辨认的头部。
    """
    # ★ 必须先压平换行：Obsidian 的块锚点作用于「一行/一段」。
    #   评论块里常有换行（实测一条热门评论里带 5 个 \n），
    #   不压平的话 ^id 会落在最后一行，锚到的是半句话而不是这一段。
    t = " ".join(str(text or "").split())
    return t if len(t) <= limit else t[:limit].rstrip() + "……"


def _append_visual_desc(plan: list, blocks: list) -> bool:
    """画面描述段（kind=visual_desc）—— 有就放，放在证据/评论之上

    ★ 为什么必须有（2026-11-25）：kb visual 产出的块一直在库里、能检索到，
      但**从不进笔记** —— _plan_sections 只处理 evidence_ids 和高赞评论，
      而 visual_desc 既不是「被引用的证据」（derived 提炼它还没跑的条目没有 cites），
      也不是评论。

      后果最明显的是一类条目：零字幕零评论、只有视觉描述。它们的笔记
      【看起来是空的】（只有元信息 + 一句覆盖度声明），而那 283 字描述
      明明在库里、search 里排第一。实测 BV1JnN6eJER4 就是这种：
      笔记 570 字节，含「画面」只因为覆盖度声明里恰好有这两个字。

    放在证据段之前：它是【内容本身】（provenance=primary），
    优先级高于「别人怎么说」（评论）与「机器推的」（摘要）。
    """
    vds = [b for b in blocks if b.get("kind") == "visual_desc"]
    if not vds:
        return False
    lines = []
    for b in vds:
        # 描述本身是多行的分条文本，原样保留；只在外面加锚点便于回查
        lines.extend(b["text"].rstrip().splitlines())
        lines.append("")
        lines.append("*画面描述由 kb visual 从视频帧生成（%s）%s*" % (
            "WeMM-Video-2B", _anchor(b["id"])))
    plan.append(("画面描述", lines, "h2"))
    return True


def _append_top_comments(plan: list, blocks: list, limit: int = 5) -> None:
    """没有可用证据时退回高赞评论（截断避免笔记膨胀）

    抽成函数是因为两条路径都要用它：一条是「压根没有 evidence_ids」，
    另一条是「有 evidence_ids 但全部失效」。此前只有前者，后者会导出一段空的
    「证据」标题 + 一句免责声明。
    """
    top_cm = sorted([b for b in blocks if b["kind"] == KIND_COMMENT],
                    key=lambda x: -(x.get("weight") or 0))[:limit]
    if top_cm:
        plan.append(("高赞评论",
                     [f"- {fmt_loc(b)} {_clip(b['text'], 200)}{_anchor(b['id'])}"
                      for b in top_cm], "h2"))

def _render_note(ctx: dict, budget: dict, provided: dict,
                 plan: list, archive_dir: str = None,
                 con: sqlite3.Connection = None) -> str:
    """把计划渲染成 Markdown（纯拼接，无业务判断）"""
    fm = build_frontmatter(ctx["item"], budget, ctx["tags"], ctx["colls"],
                          provided.get("topics"), ctx.get("prov"))
    L = [fm, "", f"# {ctx['item'].get('title') or '未命名'}"]

    vd = budget["visual_dependency"]

    for title, lines, level in plan:
        if level == "h2":
            L += ["", f"## {title}", ""]
        L += lines

    # 我的思考：人写的批注，自动流程永不覆盖（存在 annotation 表）
    #
    # ★ render_section 的签名是 (con, item_uid)，此前只传了 uid —— TypeError
    #   被下面的 except 吞掉，于是【annotation 表里的批注从未进过笔记】。
    #   实测库里有 4 条真实批注（同一篇），导出的笔记却只有占位提示：
    #   人写的东西在这条链路上等于不存在。现在显式传 con，并在没有 con 时
    #   明确退化成占位（而不是靠异常兜底）。
    _sec = ""
    if con is not None:
        from bili_digest.distill import annotate as _an
        _sec = (_an.render_section(con, ctx["item"]["uid"]) or "").strip()
    # render_section 无批注时也会返回 "## 我的思考" + 一段 HTML 注释。
    # 那段注释在阅读模式里完全不可见，等于没给落笔的地方，所以这种情况
    # 仍走下面的 callout 占位 —— 判据是有没有真正的批注行（"- " 开头）。
    if _sec and not any(ln.lstrip().startswith("- ")
                        for ln in _sec.splitlines()):
        _sec = ""
    if _sec:
        L.append(_sec)
    else:
        # 没有批注时【也要】留出可写区。
        # 此前是 render_section 成功后就直接 append 返回值，而它在无批注时返回空串 ——
        # 于是空壳条目（592 条，没有任何内容块）导出的笔记里根本没有「我的思考」，
        # 用户打开一篇空笔记想记点什么，连个落笔的地方都没有。
        # 用可折叠 callout 而不是「## 标题 + HTML 注释」：HTML 注释在 Obsidian 的
        # 阅读模式里完全不显示，而标题却占着一行。
        L += ["", "> [!note]- 我的思考", "> 写你的判断、疑问、待办"]

    # 处理记录：真·末尾（在我的思考之后、验收指标之前）。
    # 放这里而不是 plan 里 —— plan 的段都排在「我的思考」之前，
    # 而它是台账，不该插在正文与人的批注之间。
    # ★ 「处理记录」不再写进笔记（2026-11-04）。
    #   判据：把这个字段的值抄到另一台机器上，它还有意义吗？
    #     「模型：deepseek-chat / 提炼于：2026-10-31 / 规模：评论 303 · 摘要 1」
    #     —— 换模型、换时间、换库，这三行全是废信息。它是【签发时的系统状态】，
    #     不是【这条视频的事实】。
    #   而它需要的用途（排查「这条为什么这么总结」）查 job_log 就有，不必写进给人看的文件。
    #   它属于「写下那一刻就结束」的一类，跟页脚预算同性质。

    # 写后验收指标（对齐 bili-note 的 score 环节）
    # 块锚点用法：一行说明，放在页脚。读者看到行尾 ^b221306 需要知道它能跳。
    if any(" ^b" in x for x in L):
        _q2 = chr(96)
        L.append("*行尾的 %s^b<id>%s 是块锚点：用 %s本笔记名#^b<id>%s 可从别处跳回这一行；"
                 "它与检索返回的 block id 是同一个地址。*" % (_q2, _q2, _q2, _q2))
        L.append("")
    # ★ 覆盖度声明挪到文末（2026-11-04）。它原来是紧跟标题的第一屏内容：
    #   读者点开笔记的第一眼是「本视频字幕密度偏低…核心信息可能位于画面」——
    #   也就是说，他还不知道这视频讲什么，就先被告知「这份笔记不可靠」。
    #   而这是【限定】，不是【内容】：限定应在读者读完内容之后出现，
    #   用来校准他的信任程度，而不是拦在门口劝退。
    #   位置对「帮他理解」的贡献是零，对「劝退」的贡献是满分 —— 所以挪到文末。
    L += ["", "---", ""]
    if vd["coverage"] == "sparse":
        L += [CALLOUT_SPARSE.format(cps=vd["chars_per_sec"]).rstrip(), ""]
    # ★ 「笔记预算」不再写进笔记（2026-11-04）。
    #   「笔记预算 200~750 字（时长 237s，原文 11133 字，目标压缩比 15:1）」
    #   —— 读者不关心这篇笔记的预算是多少字；而作者要校准时，job_log 里有原始数字。
    #   它是本轮审计里唯一一个「写给人看但完全是给作者看」的字段。
    if vd["warnings"]:
        L.append(f"*覆盖度 {vd['coverage']}：{'；'.join(vd['warnings'])}*")
    if archive_dir:
        L += ["", f"原始材料：`{archive_dir}`"]
    return "\n".join(L) + "\n"


def build_note(con: sqlite3.Connection, item_uid: str,
               related: dict[str, list[str]] | None = None,
               summary: str | None = None,
               key_points: list[str] | None = None,
               insights: list[dict] | None = None,
               topics: list[str] | None = None,
               evidence_ids: list[int] | None = None,
               archive_dir: str | None = None,
               review: bool = True) -> tuple[str, dict]:
    """生成一篇 Obsidian 笔记

    三层分工（原实现把三者混在一个 132 行 / 40 分支的函数里）：
      _collect_note_context  取数据
      _plan_sections         决定有哪些段（纯逻辑，可单测）
      _render_note           渲染 Markdown（纯拼接）
    本函数只做编排。

    summary / key_points / insights 由上游（extract.py）提供；本模块不自己编内容，
    只负责结构、预算、覆盖度声明与引用编号。
    """
    ctx = _collect_note_context(con, item_uid)
    budget = compute_budget(ctx["item"], ctx["blocks"])

    # ★ evidence_ids 为 None 时自己去 derived 里取（2026-11-25 修）。
    #
    #   此前这里直接把 None 传下去，而 _plan_sections 的
    #   ev_ids = provided.get("evidence_ids") or [] 得到空列表 →
    #   笔记里【永远没有 [n] 编号的证据段，也永远没有 ^b<id> 锚点】。
    #
    #   而 collect_derived() 早就实现了「从 insights 的 cites 收集被引用的块」，
    #   只是【只有 kb.py 那条 CLI 入口调它】—— 直接调 build_note/write_note
    #   的路径（批量导出、测试）走的都是无证据分支。
    #   测试 test_generated_note_anchors_are_well_formed_and_stable 正是拿
    #   write_note 验这件事，所以它一直是红的（只是有时因库不可用被 skip）。
    #
    #   修在这里而不是让调用方传：两条路径该共用同一个默认行为，
    #   否则「传了就有、不传就没有」会再分叉一次。
    if evidence_ids is None:
        try:
            evidence_ids = collect_derived(con, item_uid).get("evidence_ids") or None
        except Exception:
            evidence_ids = None

    provided = {"summary": summary, "key_points": key_points,
                "insights": insights, "topics": topics,
                "evidence_ids": evidence_ids, "related": related,
                "review": review}
    plan = _plan_sections(ctx, provided, con=con)
    text = _render_note(ctx, budget, provided, plan, archive_dir,
                          con=con)
    return text, budget


def collect_derived(con: sqlite3.Connection, item_uid: str) -> dict:
    """取该条目的 LLM 提炼结果（供 build_note 的 provided 参数）

    为什么抽到这里：kb.py 与本模块的 CLI 是两条独立入口，此前各取一遍 ——
    而 CLI 那条【根本没取】，于是它导出的笔记只有预算与覆盖度声明、
    没有摘要/要点/洞察（实测一条有 2 条洞察、5 条要点的视频导出成空壳）。
    抽成一处后两条入口共用，不会再分叉。
    """
    try:
        from bili_digest.distill import extract as _ex
        _ex.ensure_table(con)
        d = _ex.get_derived(con, item_uid) or {}
    except Exception:
        return {}

    # 证据编号：从 insights 的 cites 收集被引用的块（去重保序，限 8 条）
    #
    # 渲染侧早就支持 provided["evidence_ids"]（生成带 [n] 编号的「证据」段，
    # 便于回查原文），但两条入口都没传过 —— 于是它一直走 else 分支只列高赞评论。
    # 声明里「正文引用用 [n] 编号」这条约定因此从未生效。
    # 走 cite_ids 而不是自己解 cites：cites 现在可能是
    # [123, …]（旧）或 [{"id":123,"quote":"…"}, …]（新，带引文）。
    # 读取逻辑收口到一处，免得又出现「同一逻辑两处实现、其中一处落后」。
    ids = []
    for ins in (d.get("insights") or []):
        for c in _ex.cite_ids(ins.get("cites")):
            if c not in ids:
                ids.append(c)
    d["evidence_ids"] = ids[:8]
    return d


def _merge_user_notes(old: str, new: str) -> str:
    """保留旧文件里用户手写的内容（「我的思考」callout 下）

    为什么必须有这一步：write_note 是覆盖写。批量重导时（比如改了渲染格式、
    或者修好了双链），用户在这些笔记里写的判断 / 疑问 / 待办会被无声地冲掉 ——
    而这恰恰是 Obsidian 侧最有价值的产出（LLM 生成的部分随时能重建，手写的不能）。

    只认「我的思考」这一处：它是本工具唯一留给用户的区域，其余段落都是派生的。
    """
    import re as _re
    if not old:
        return new
    pat = ("^" + _re.escape("> [!note]- 我的思考") + _re.escape(chr(10))
           + "((?:> .*" + _re.escape(chr(10)) + ")*)")
    m = _re.search(pat, old, _re.M)
    # ★ 不在这里判空返回。旧笔记有批注时用的是「## 我的思考」段（annotate
    #   render_section 的形态），根本没有 callout —— 早退会让下面那段
    #   「## 我的思考」保护变成死代码，用户在 Obsidian 里改的批注就被覆盖。
    if m:
        body = m.group(1).rstrip(chr(10))
        if body.strip() and body.strip() != "> 写你的判断、疑问、待办":
            old_head = "> [!note]- 我的思考" + chr(10) + "> 写你的判断、疑问、待办"
            new_head = "> [!note]- 我的思考" + chr(10) + body
            new = new.replace(old_head, new_head, 1)

    # 「## 我的思考」是 annotate.render_section 的形态（有批注时用它）。
    # 两种形态都要保护：用户在 Obsidian 里编辑的可能是任意一种，
    # 只认 callout 时，改过格式的笔记重导一次就丢。
    def _sectionOf(text):
        m = _re.search(r"^## 我的思考[ \t]*$\n(.*?)(?=^## |^---$|\Z)",
                       text, _re.M | _re.S)
        return m

    om = _sectionOf(old)
    nm = _sectionOf(new)
    if om and nm:
        keep = om.group(1).strip(chr(10))
        if not keep.strip():
            return new
        return new[:nm.start(1)] + keep + chr(10) + new[nm.end(1):]
    if om and not nm:
        keep = om.group(1).strip(chr(10))
        if keep.strip():
            return (new.rstrip(chr(10)) + chr(10) + chr(10)
                    + "## 我的思考" + chr(10) + keep + chr(10))
    return new


def _claimed_uid(old: str) -> str | None:
    """从旧笔记的 frontmatter 读 uid —— 它就是现成的「认领标记」。

    bz-reader 的 export.ts 往导出文件塞 `<!-- bz-reader:export -->` + bookId，
    覆盖前先认领，避免把用户手写笔记当成自己的产物冲掉。本项目不用另加标记：
    frontmatter 第一行就有 `uid: "bilibili:BV…"`，是生成物自带、机器可读、
    Bases 也能查的主键。少一个契约，少一处漂移。
    """
    if not old.startswith("---\n"):
        return None
    end = old.find("\n---", 4)
    if end < 0:
        return None
    for line in old[4:end].splitlines():
        if line.startswith("uid:"):
            return line[4:].strip().strip('"\'') or None
    return None


def write_note(con: sqlite3.Connection, item_uid: str, vault: str | Path,
               subdir: str = "B站", *, dry: bool = False,
               stats: dict | None = None, **kw) -> Path:
    """把笔记写进 Obsidian vault

    dry    只算不写，配合 stats 看「这次会动几篇」。
    stats  可选出参：{changed, action, path}，供批量导出做幂等统计。
    """
    vault = Path(vault)
    outdir = vault / subdir
    outdir.mkdir(parents=True, exist_ok=True)

    row = con.execute("SELECT title,item_id FROM item WHERE uid=?",
                      (item_uid,)).fetchone()
    if not row:
        raise SystemExit(f"知识库中没有 {item_uid}")

    text, budget = build_note(con, item_uid, **kw)

    # ★ 文件名一旦变了，所有指向这篇笔记的 [[双链]] 会静默失效，而 Obsidian 不报错。
    #   B站作者改标题很常见 → 重抓后 upsert_item 的 ON CONFLICT 会覆盖 title
    #   → note_filename 产出新名字 → 旧文件留在原地、新文件另起一份，双链全断。
    #   （同类问题见 douyin-favorites #34；对方断的是一轮 sync，我们断的是所有引用。）
    #
    #   最小修法：磁盘上已有同 uid 的旧文件就【沿用旧名】，不迁移、不阻断。
    #   代价：标题改了但文件名不改，读者看到略旧的标题 —— 远小于断链的代价。
    #   不做：把文件名改成 item_id，那会一次性作废现有全部 1313 篇的链接。
    path = outdir / note_filename({"title": row["title"], "item_id": row["item_id"]})
    pid = row["item_id"] or ""
    if pid and not path.exists():
        suffix = " (%s).md" % pid
        try:
            for old in outdir.glob("*.md"):
                if old.name.endswith(suffix) and old.name != path.name:
                    path = old
                    break
        except OSError:
            pass

    # 已有文件时：先认领 → 合并用户手写内容 → 幂等判断 → 原子写
    old = None
    if path.exists():
        try:
            old = path.read_text(encoding="utf-8")
        except OSError:
            old = None
        if old:
            claimed = _claimed_uid(old)
            if claimed and claimed != item_uid:
                raise SystemExit(
                    "%s 的 frontmatter uid=%s，与要写的 %s 不一致 —— "
                    "疑似文件名撞车，拒绝覆盖（改名请人工处理）"
                    % (path.name, claimed, item_uid))
            text = _merge_user_notes(old, text)

    changed = (old != text) or not path.exists()
    if stats is not None:
        stats.update({"changed": changed, "path": str(path),
                      "action": "skip" if not changed else
                                ("dry" if dry else "write")})
    # 内容一字未变就不写。frontmatter 刻意不写生成时间、只写 gen_src_hash，
    # 就是为了让「源没变 → 文件不变 → 没有 diff」成立（见 build_frontmatter 注释）；
    # 直接覆盖会改 mtime，让 Obsidian 重载 1271 篇、也给 job_log 记下
    # 一批【根本没发出去】的 publish 动作。
    if dry or not changed:
        return path

    # 原子写：同目录 .tmp → os.replace。原先裸 write_text，中途失败或
    # Obsidian 抢读会留下半截文件；同目录保证 rename 不跨卷。
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        _os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
    # 发布落账：发出去的动作必须留痕，否则「发布 → 反馈」这一环不可观测。
    # 实测：vault 里 1372 篇笔记全量重导过，而 job_log 844 行里 publish 一条都没有 ——
    # 回路第一环不是空的，是看不见的（看不见的环节进不了任何回路）。
    try:
        from bili_digest.quality import budget as _bg
        _bg.record(con, actor="publish", step="publish", rows=1,
                   scope=item_uid, detail=str(path.name)[:80])
    except Exception:
        pass
    return path


_BIDIR_CACHE = {}


def related_bidirectional(con, limit: int = 8, force: bool = False,
                          vault: str | Path | None = None) -> dict:
    """只保留【互相推荐】的那些对 —— 语义检索的 top-N 天然不对称

    为什么需要：实测 1252 篇有「## 相关笔记」段，链接 3695 条，
    **其中双向只有 868 条（23.5%），单向 2827 条（76.5%）**。

    而 Obsidian 图谱【默认不显示箭头】—— A->B 单向和 A<->B 双向在图上都是「一条线」。
    于是每个节点凭空多出邻居：图上 3695 条线，语义上只有 868 条是真的双向相关。
    **1282 篇 x 2.88 约等于 2827 个「半个连接」，那是图谱看起来乱的直接原因。
    （不是 bug —— 近邻检索本来就是「A 的最近邻里有 B，B 的最近邻里不一定有 A」。）

    返回 {uid: [uid, ...]}，只含互为推荐的。同进程内缓存（一次导出算一遍）。
    成本：1271 篇 x 约 20ms 约等于 25 秒，只在全量导出时付一次。
    """
    # ★ 磁盘缓存（2026-11-04）—— 实测算一遍 263 秒（1271 篇 x 每次一次检索）。
    #
    #   为什么必须有：它只在【全量导出】时用一次，但导出会被反复跑
    #   （改一处渲染就重导一遍）。不缓存的话每次 4 分钟，没人受得了。
    #   失效判据用 DB 的 mtime —— 库变了就重算，那是最贴切的信号。
    import json as _json
    from bili_digest.paths import DATA_DIR as _DD
    _cf = _DD / "related_bidir.json"
    try:
        _dbm = (Path(__file__).parent.parent.parent / "knowledge.db")
        _dbm = _dbm.stat().st_mtime if _dbm.exists() else 0
    except OSError:
        _dbm = 0
    if not force and _cf.exists():
        try:
            _raw = _json.loads(_cf.read_text(encoding="utf-8"))
            if _raw.get("db_mtime") == _dbm and _raw.get("limit") == limit:
                _BIDIR_CACHE.clear()
                _BIDIR_CACHE.update(_raw.get("map") or {})
                return _BIDIR_CACHE
        except (ValueError, OSError):
            pass
    if _BIDIR_CACHE and not force:
        return _BIDIR_CACHE
    # suggest_related 返回的是 {组名: [笔记文件名, ...]} —— 纯字符串，不是 dict。
    # 所以这里也用「名字」做坐标（文件名由 note_filename 确定性生成，可当 id 用）。
    uids = [r[0] for r in con.execute(
        "SELECT uid FROM item WHERE platform='bilibili'")]
    own = {}
    picks = {}
    for u in uids:
        row = con.execute("SELECT title,item_id FROM item WHERE uid=?", (u,)).fetchone()
        me = note_filename({"title": row["title"] if row else "",
                            "item_id": row["item_id"] if row else ""})[:-3]
        own[u] = me
        try:
            r = suggest_related(con, u, limit=limit, vault=vault)
        except Exception:
            picks[u] = set()
            continue
        s = set()
        for grp in ("语义相关", "同一 UP", "共享主题"):
            for it in (r.get(grp) or []):
                if isinstance(it, str) and it:
                    s.add(it)
        picks[u] = s
    out = {}
    for u, s in picks.items():
        me = own.get(u)
        keep = [v for v in s if me and me in picks.get(
            next((x for x in uids if own.get(x) == v), None), ())]
        if keep:
            out[u] = keep
    _BIDIR_CACHE.clear()
    _BIDIR_CACHE.update(out)
    try:
        _cf.write_text(_json.dumps({"db_mtime": _dbm, "limit": limit, "map": out},
                                   ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return out


# 「磁盘上已有同 uid 的旧文件名」索引，按 vault 缓存。
# 为什么提到模块级：suggest_related 在全量导出时会被调 868 次，
# 若每次都 glob("*.md")，就是 868 × 1289 次 stat。索引一次建好复用。
_DISK_NAME_INDEX: dict[str, dict[str, str]] = {}


def _disk_name_index(vault: str | Path | None) -> dict[str, str]:
    if vault is None:
        return {}
    key = str(Path(vault).resolve())
    if key in _DISK_NAME_INDEX:
        return _DISK_NAME_INDEX[key]
    idx: dict[str, str] = {}
    try:
        for p in (Path(vault) / "B站").glob("*.md"):
            m = re.search(r" \(([^()]+)\)\.md$", p.name)
            if m:
                idx.setdefault(m.group(1), p.name[:-3])
    except OSError:
        pass
    _DISK_NAME_INDEX[key] = idx
    return idx


def suggest_related(con: sqlite3.Connection, item_uid: str,
                    limit: int = 8, vault: str | Path | None = None) -> dict:
    """推荐相关笔记（供双链），基于标签与同 UP

    这只是基于元数据的粗关联；语义关联交由检索层（向量）负责。

    vault  磁盘优先查旧文件名时用。**不传就不查磁盘**（退回 note_filename），
           不猜路径 —— 项目里 find_vault() 曾因候选顺序找到 Documents 下的空库，
           隐式探测会悄悄把双链指向另一个 vault 的文件名。
    """
    row = con.execute("SELECT author_uid,author_name FROM item WHERE uid=?",
                      (item_uid,)).fetchone()
    # ★ 必须初始化成空 dict，不能预置两个空列表。
    #   预置的话 if not out 永远为 False（dict 有两个键就非空），
    #   下面「图谱没建时退回元数据」整段是死代码 —— 而测试恰好用的是无 edge 表的
    #   内存库，于是它一直返回 {"同UP": [], "同标签": []}，谁都没发现。
    out = {}
    if not row:
        return out

    # ★ 双链目标必须与 note_filename 的输出完全一致（去掉 .md 后缀）
    #
    # 这里此前是自己拼的 f"{title} [{pid}]"，而 note_filename 早就改成了
    # 「标题 (pid)」（并把标题里的 [ ] 换成全角）—— 改文件名那次没同步改这里，
    # 于是笔记里写出 [[标题 [BV号]]]，而磁盘上的文件叫「标题 (BV号).md」：
    # 【双链是断的】，Obsidian 匹配不到任何文件。
    # 现在两处都由 note_filename 生成，不会再分叉。
    # ★ 磁盘优先（2026-11-09）。write_note 有一条「磁盘上已有同 uid 的旧文件
    #   就沿用旧名」的规则（本文件 1247 行），因为改名会让所有 [[双链]] 静默失效。
    #   而这里此前只算 note_filename —— 两处口径分叉：
    #     write_note 写的是「…GNU_Linux… (BVxxxxxxxxxx).md」（旧名，沿用）
    #     write_moc  写的是「…GNU／Linux… (BVxxxxxxxxxx)」（新名，现算）
    #   于是 2026-11-09 改 / -> ／ 之后，_主题 目录里冒出 122 个悬空链接。
    #   现在先查磁盘：有同 pid 后缀的旧文件就用它的名字。
    _idx = _disk_name_index(vault)

    def _disk_name(pid):
        return _idx.get(pid) if pid else None

    def link(title, pid):
        return _disk_name(pid) or note_filename({"title": title, "item_id": pid})[:-3]

    # ★ 走图谱边，而不是只查 tag/author。
    #   edge 表有 18739 条边（shared_topic 15926 / same_batch 1392 /
    #   same_author 1268 / shared_tag 520 / wikilink 187），而这里此前只查
    #   tag 与 author —— 最大的 shared_topic（占总边数 85%）一条都没用上。
    #   后果是导出的笔记之间只有「同 UP / 同标签」两种线，Obsidian 的
    #   Graph View 因此很稀：一个笔记连 5 个左右，看不出知识网络。
    #
    #   用 graph.neighbors 而不是自己写 SQL：它已经处理了「空壳邻居」
    #   （一侧没有内容块的条目，实测 28/840 条边会返回这种），自己写会漏。
    from bili_digest.graph import graph as _gp
    # ★ 去掉 shared_tag 与 same_batch —— 它们是噪音源。
    #
    #   实测：从「APP逆向第五课」出发，「同标签」给出的两条是
    #   「『开源免费』安卓绘画软件」和「GitHub 替代 Motrix 下载软件」——
    #   完全不相关。因为标签是「效率工具」这类宽类目，几乎什么都沾。
    #
    #   而「同批收藏」只说明「同一批抓进来的」，那是抓取时机的巧合，不是关联。
    #
    #   保留的三组：语义（最强）> 同一 UP > 共享主题。
    #   宁可少给两条，也不能让 2/3 的链接是死路 ——
    #   「相关笔记」占笔记正文 28.5% 篇幅，比「视频说了什么」(21%) 还多。
    # wikilink 也去掉 —— 它本来就是从标签派生的（见 935 行原注释），
    # 标签污染会原样传过来：去掉「同标签」后，那两条绘画软件/下载工具
    # 立刻从「已有双链」这一组冒出来了，证明二者同源。
    _LABEL = (("same_author", "同一 UP"), ("shared_topic", "共享主题"))
    # 跨组去重：同一条笔记只出现在最强的那个关系里。
    # 否则「同标签」与「已有双链」会列出同一批（wikilink 边本来就是从标签派生的），
    # Obsidian 的 Graph View 里表现为两条线连向同一个节点，看着像重复。
    # _LABEL 的顺序即强弱序：同一 UP > 共享主题 > 同批收藏 > 同标签 > 已有双链。
    _seen = set()

    # ★ 先加「语义相关」—— 它该排第一，因为图谱边不够准。
    #
    #   实测（2026-11-02）：从「APP逆向第五课：Frida安装&基础HOOK」出发，
    #   图谱给出的 4 条出链里有 2 条完全不相关（一个安卓绘画软件、一个下载工具）。
    #   原因不是代码错，是 `shared_topic` 占了 85% 的边，而主题是粗粒度的 ——
    #   「知识科普」209 条、「效率工具」200 条，同主题不等于相关。
    #
    #   而「相关笔记」这一段占了笔记正文 28.5% 的篇幅，比「这条视频说了什么」(21%) 还多。
    #   **占篇幅最大的一段，2/3 是死的** —— 那比少给几条链接严重得多。
    #
    #   所以先用本篇的标题+要点去检索取 top3，那才是语义最近的。
    try:
        from bili_digest.retrieve import rag_core as _rc
        from bili_digest.paths import VEC as _VEC
        _q = (row["title"] if "title" in row.keys() else "") or ""
        if not _q:
            _r = con.execute("SELECT title FROM item WHERE uid=?", (item_uid,)).fetchone()
            _q = (_r[0] if _r else "") or ""
        if _q:
            # 共享实例（见文件顶部 shared_vi 的说明）—— 每篇新建会 mmap 587MB
            _vi = shared_vi()
            if _vi is None:
                raise RuntimeError("索引不可用")
            # top_k 8 -> 24（2026-11-05）
            #   实测：top_k=8 时去重（自身 + 已在 _seen 的）后只剩 3~4 条，
            #   因为 hybrid 返回的 top8 里常有同条目的多个块命中。
            #   给 24 才能填满 8 条。
            _hits = _rc.hybrid(con, _vi, _q, top_k=24)
            _picked = []
            for _h in _hits:
                _u = _h.get("item_uid") or ""
                if not _u or _u == item_uid:
                    continue
                _pid = _u.split(":")[-1]
                if _pid in _seen:
                    continue
                _seen.add(_pid)
                _picked.append(link(_h.get("title"), _pid))
                # 3 -> 8（2026-11-05）
                #
                # 用户要「每个都要互相关联」。而实测「相关笔记」平均只有 2.55 条，
                # 追下去发现三道闸各卡一次：
                #   ① 这里硬编码 >= 3        <- 本节
                #   ② admin.py 的 _picked2 >= 2（已改 6）
                #   ③ top_k=8（够，不用改）
                #
                # 只放宽 ② 没用 —— 因为源头 ① 只给 3 条，加上「同UP」「共享主题」
                # 最多也才 5~6 条，而多数条目那两组是空的。所以改这里才有意义。
                if len(_picked) >= 8:
                    break
            if _picked:
                out["语义相关"] = _picked
    except Exception:
        pass          # 索引不可用时不阻断导出，退回图谱边

    for kind, label in _LABEL:
        try:
            nbs = _gp.neighbors(con, item_uid, kinds=[kind], limit=limit)
        except Exception:
            nbs = []
        picked = []
        for n in nbs:
            pid = n["dst"].split(":")[-1]
            if pid in _seen:
                continue
            _seen.add(pid)
            picked.append(link(n["title"], pid))
        if picked:
            out[label] = picked

    # 图谱没建（edge 空）时退回元数据，保证至少有东西可链
    if not out:
        if row["author_uid"]:
            for r in con.execute(
                    "SELECT i.title,i.item_id FROM item i "
                    "WHERE i.author_uid=? AND i.uid!=? LIMIT ?",
                    (row["author_uid"], item_uid, limit)):
                out.setdefault("同一 UP", []).append(link(r[0], r[1]))
        for r in con.execute(
                "SELECT DISTINCT i.title,i.item_id FROM tag t "
                "JOIN tag t2 ON t2.name=t.name AND t2.item_uid!=t.item_uid "
                "JOIN item i ON i.uid=t2.item_uid "
                "WHERE t.item_uid=? LIMIT ?", (item_uid, limit)):
            out.setdefault("同标签", []).append(link(r[0], r[1]))

    return out




def write_moc(con: sqlite3.Connection, vault: str | Path, min_members: int = 3,
              outdir: str = "_主题") -> dict:
    """为主题生成枢纽笔记（MOC, Map of Content）

    为什么需要：Obsidian 的 Graph View 里，边只来自双链。视频笔记之间互链
    （同 UP / 共享主题）形成的是一张「点对点」的网，看不到结构；而知识网络真正
    的形状是「视频 → 主题 → 另一个视频」。要出现后一种形状，必须有【主题节点】，
    也就是 MOC。

    只对成员 >= min_members 的主题生成：实测 738 个主题里 667 个只有 1 个成员，
    给它们建 MOC 会得到几百个只连一条线的孤儿节点，反而把图弄脏。

    返回 {"written": n, "topics": {主题: 成员数}}，供视频笔记判断该不该链过去。
    """
    vault = Path(vault)
    out = vault / outdir
    out.mkdir(parents=True, exist_ok=True)
    try:
        rows = con.execute(
            "SELECT topic, COUNT(*) c FROM topic_member GROUP BY topic "
            "HAVING c >= ? ORDER BY c DESC", (min_members,)).fetchall()
    except sqlite3.OperationalError:
        return {"written": 0, "topics": {}}

    # EXCLUDE_MOC：不生成 MOC 的 topic（2026-11-04）
    #
    # 为什么排除而不是从 topic_member 删：
    #   实测删掉 topic_member 里的「知识科普」后重跑 moc，它又回来了 ——
    #   因为 cmd_moc 先调 rebuild_entity，而它从 derived.topics 重建 topic_member。
    #   源是 LLM 提炼出的 topic 词，topic_member 只是投影。
    #   唯一正确的位置是生成侧。
    #
    # 排除理由（有数据）：
    #   知识科普 210 / 科普 36 -> 独占成员 0，跨 36 个 community 最大占 12%，是兜底桶
    #   教程 26               -> 形式不是内容（26 条横跨刷机/网络/VR/AI/生活/艺术）
    # ★ 形式词一并排除（2026-11-09）。判据是「它描述的是形态，不是话题」：
    #   知识科普 210 / 科普 36 -> 独占成员 0，是兜底桶
    #   教程 26               -> 形式不是内容（横跨刷机/网络/VR/AI/生活/艺术）
    #   B站短视频 143         -> 说的是「这是短视频」，不是「讲了什么」
    #   B站弹幕文化 123       -> 同上，且与「B站弹幕文化」重叠的条目
    #                            大多已挂着具体主题
    #   后两个是 2026-11-09 补的：它们和「教程」同属形式词，留着就多两个
    #   百人级大桶，而桶里每个成员在别处都有更具体的归属。
    _EXCLUDE = {"知识科普", "科普", "教程", "B站短视频", "B站弹幕文化"}
    _before = len(rows)
    rows = [r for r in rows if r[0] not in _EXCLUDE]
    if _before != len(rows):
        print("  跳过 %d 个兜底/形式型 topic" % (_before - len(rows)))

    def safe(name: str) -> str:
        # 文件名里不能出现路径分隔符与 Obsidian 的非法字符；其余原样保留，
        # 因为主题名本身就是给人看的（[[安卓逆向]] 比 [[android_reverse]] 好读）。
        return re.sub(r'[\\/:*?"<>|]', "_", name).strip() or "未命名主题"

    written = 0
    topics = {}
    for topic, cnt in rows:
        topics[topic] = cnt
        members = con.execute(
            "SELECT i.title, i.item_id FROM topic_member m "
            "JOIN item i ON i.uid=m.item_uid WHERE m.topic=? "
            "ORDER BY i.saved_at DESC", (topic,)).fetchall()
        if not members:
            continue
        # 速览：微软 GraphRAG 的 community report 是 Title/Summary/Rating/Findings
        # 四段（靠 LLM 生成）。本项目不调 LLM，所以只做【能算出来的】那部分：
        # 规模、时间跨度、高频标签、代表主题。这四项已经能让读者判断
        # 「这批视频是什么、什么时候的、值不值得翻」。
        # saved_at 存的是 Unix 时间戳，必须让 SQLite 转 —— 直接取会得到
        # 1773019 这种数字，读者完全无法判断那是哪一年。
        stat = con.execute(
            "SELECT date(MIN(i.saved_at),'unixepoch','localtime') a, "
            "date(MAX(i.saved_at),'unixepoch','localtime') b FROM topic_member m "
            "JOIN item i ON i.uid=m.item_uid WHERE m.topic=?", (topic,)).fetchone()
        tags = con.execute(
            "SELECT t.name, COUNT(*) c FROM topic_member m "
            "JOIN tag t ON t.item_uid=m.item_uid WHERE m.topic=? "
            "GROUP BY t.name HAVING c >= 2 ORDER BY c DESC LIMIT 4", (topic,)).fetchall()
        L = ["---", "type: moc", "topic: %s" % yaml_escape(topic),
             "members: %d" % cnt, "---", "", "# %s" % topic, "", "## 速览", ""]
        span = ""
        if stat and stat[0] and stat[1]:
            span = " · %s ~ %s" % (stat[0], stat[1])
        L.append("**%d 条视频**%s" % (cnt, span))
        if tags:
            L.append("**高频标签**：" + " · ".join("%s(%d)" % (n, c) for n, c in tags))
        L += ["", "## 相关视频（%d）" % cnt, ""]
        # ★ 每条加一句话摘要（2026-11-04）。
        #
        #   为什么这是 MOC 最该补的东西：实测人打开过的 6 个 MOC 全是【大 MOC】
        #   （52~142 成员），而那 46 个只有 3~5 成员的 MOC 一个都没被打开过 ——
        #   **人要的是「宽入口」，不是「精确分类」**。而宽入口的价值在于
        #   「能在 142 个标题里决定点哪个」，那需要摘要，不需要更细的分类。
        #
        #   数据现成：derived 表 868 条 summary，零成本（一条批量 SQL，不做 N+1）。
        _sum = {}
        try:
            _ids = ["bilibili:" + pid for _, pid in members if pid]
            for i in range(0, len(_ids), 400):
                _chunk = _ids[i:i + 400]
                _ph = ",".join("?" * len(_chunk))
                for r in con.execute(
                        "SELECT item_uid, content FROM derived WHERE kind='summary' "
                        "AND item_uid IN (%s)" % _ph, _chunk):
                    _c = r["content"]
                    # derived.content 是 JSON 编码的（字符串时带引号）—— 要解开，
                    # 否则 MOC 里每条摘要都带着一对英文引号。
                    try:
                        _c = json.loads(_c) if isinstance(_c, str) else _c
                    except (ValueError, TypeError):
                        pass
                    _sum[r["item_uid"]] = _c if isinstance(_c, str) else str(_c or "")
        except Exception:
            pass
        # ★ 大 MOC 按社区簇分子组（2026-11-04 加）。
        #
        #   为什么：209 条平铺的列表 = 压缩失效。而注释里那句「人要的是宽入口、
        #   不需要更细的分类」的依据是「实测人打开过的 6 个 MOC」—— 6 个样本，
        #   而它测的是「打不打开」，不是「打开后能不能用」。
        #
        #   实测 community 表 104 个簇（前 8 个覆盖 530 条），而每个条目【只属于一个簇】
        #   —— 那是本库里唯一互斥的分组。用它把大 MOC 切成 3~5 组，
        #   每组落在「一次能处理 5~20 个」的区间（IA 的 breadth 研究：
        #   2 层 × 8~16 个 比 4 层 × 4 个 更快更少错，Larson & Czerwinski 1998）。
        #
        #   小 MOC（<= 40 条）不加分组 —— 分出来每组 2~3 条，反而多一层要翻。
        _comm = {}
        if len(members) > 40:
            try:
                _cids = ["bilibili:" + pid for _, pid in members if pid]
                for _i in range(0, len(_cids), 400):
                    _chunk = _cids[_i:_i + 400]
                    _ph = ",".join("?" * len(_chunk))
                    for r in con.execute(
                            "SELECT item_uid, size, rep_terms FROM community "
                            "WHERE item_uid IN (%s)" % _ph, _chunk):
                        try:
                            _t = json.loads(r["rep_terms"] or "[]")
                        except Exception:
                            _t = []
                        _comm[r["item_uid"]] = (_t[0] if _t else "") or "未分组"
            except Exception:
                _comm = {}

        if _comm:
            _grp = {}
            for _it in members:
                _lab = _comm.get("bilibili:" + (_it[1] or ""), "未分组")
                _grp.setdefault(_lab, []).append(_it)
            # ★ 只留前 6 组，其余归「其他」（2026-11-04 修）。
            #
            #   实测踩到：「知识科普」209 条跨 36 个社区，按簇分出来是【16 组】，
            #   其中 61 条落进「未分组」（它们是 size=1 的孤立簇，rep_terms 是 []）。
            #   16 组已经到 IA 的 breadth 上限（Larson: 8~16 个一层），
            #   再加「未分组 61 条」就等于没分。
            #
            #   而分组的目的不是「精确归类」，是「让人敢往下翻」——
            #   所以留最大的 6 组（覆盖大部分），其余合并。
            # 「未分组」并进「其他」—— 它不该占一个正文位置（2026-11-04）
            #   那 61 条是 size=1 的孤立簇（rep_terms 是 []），
            #   把它们当第一组展示，等于把「没有簇」当成一种簇。
            _none_items = _grp.pop("未分组", [])
            _order = sorted(_grp.items(), key=lambda kv: -len(kv[1]))
            _head, _tail = _order[:6], _order[6:]
            if _none_items:
                _tail = list(_tail) + [("未分组", _none_items)]
            if _tail:
                _head.append(("其他（%d 组共 %d 条）" % (len(_tail), sum(len(x[1]) for x in _tail)),
                              [it for _l, its in _tail for it in its]))
            L += ["", "*按社区簇分成 %d 组 —— 每组是「一起出现的那些视频」*" % len(_head)]
            _walk = [(lab, its) for lab, its in _head]
        else:
            _walk = [(None, members)]

        for _lab, _items in _walk:
            if _lab is not None:
                L += ["", "### %s（%d 条）" % (_lab, len(_items)), ""]
            for t, pid in _items:
                L.append("- [[%s]]" % note_filename({"title": t, "item_id": pid})[:-3])
            _s = _sum.get("bilibili:" + (pid or "")) or ""
            # ★ 跳过元信息开头（2026-11-04）。
            #
            #   实测 868 条 summary 普遍以「这是 UP 主「X」的…时长 44 分 28 秒，围绕…」开头 ——
            #   前半句回答的是「这是什么视频」，不是「这视频讲了什么」。
            #   而 MOC 需要的是后者：**人在 52 个标题里要决定点哪个，靠的是内容一句。**
            #
            #   所以从「围绕/主打/讲解/介绍/演示/盘点/对比/分析」这些动词处起算，
            #   取它之后的第一句。找不到就退回原文。
            import re as _re
            _m = _re.search(r"(围绕|主打|主要|讲解|介绍|演示|盘点|对比|分析|拆解|展示|"
                            r"讨论|梳理|记录|分享|论证|复盘|测试|测评)", _s)
            if _m and _m.start() > 6:
                _s = _s[_m.start():]
            if _s:
                # 取第一句（到第一个句号/问号/感叹号），限 60 字 ——
                # 摘要是 60~200 字，整条贴上去会把 MOC 变成第二份笔记
                _s = " ".join(str(_s).split())
                for _p in ("。", "？", "！", ". "):
                    _i = _s.find(_p)
                    if 0 < _i < 60:
                        _s = _s[:_i + 1]
                        break
                else:
                    _s = _s[:60]
                L.append("  " + _s)
        # 主题之间互链：共享成员 >= 3 的算「相关主题」。
        # 没有这一层，42 个 MOC 就是 42 个互不相连的孤岛，Graph View 里
        # 只能看到「视频 → 主题」的单层星形；有了它，主题之间也成网，
        # 才是 GraphRAG 意义上的层次结构（实体 → 社区 → 上层社区）。
        rel = con.execute(
            "SELECT m2.topic, COUNT(*) c FROM topic_member m1 "
            "JOIN topic_member m2 ON m2.item_uid = m1.item_uid "
            "AND m2.topic != m1.topic WHERE m1.topic = ? "
            "GROUP BY m2.topic HAVING c >= 3 ORDER BY c DESC LIMIT 6",
            (topic,)).fetchall()
        rel = [(t, c) for t, c in rel if t in topics]
        if rel:
            L += ["", "## 相关主题", ""]
            L.append(" · ".join(f"[[{safe(t)}]]（共 {c}）" for t, c in rel))

        p = out / (safe(topic) + ".md")
        p.write_text("\n".join(L) + "\n", encoding="utf-8")
        written += 1

    # ★ 清理不再有成员的主题文件（2026-11-04 加）。
    #
    #   实测踩到：从 topic_member 删掉「知识科普 / 科普」之后重跑 moc，
    #   **那两个 .md 还在** —— 因为 write_moc 只写不删。
    #   于是 vault 里有 107 个 MOC，而数据库只剩 104 个主题，
    #   而 Obsidian 的图谱会继续显示那两个已死的节点（它们还指着旧成员）。
    #
    #   这是「派生物没跟源同步」的第 N 次：源是 topic_member，
    #   产物是 _主题/*.md，而清理从没写过。
    _alive = {safe(t) for t in topics}
    _removed = []
    for _f in out.glob("*.md"):
        if _f.stem.startswith("_") or _f.stem in _alive:
            continue
        try:
            _f.unlink()
            _removed.append(_f.stem)
        except OSError:
            pass
    if _removed:
        print("  清理 %d 个已无成员的主题文件：%s"
              % (len(_removed), " / ".join(_removed[:6])))

    return {"written": written, "topics": topics, "removed": _removed}


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="输出 Obsidian 笔记")
    ap.add_argument("db", nargs="?", default="knowledge.db")
    ap.add_argument("--vault", required=False, help="Obsidian vault 路径")
    ap.add_argument("--subdir", default="B站")
    ap.add_argument("--uid", help="只输出某条")
    ap.add_argument("--budget", metavar="UID", help="只看预算，不写文件")
    a = ap.parse_args()

    c = connect(a.db)
    if a.budget:
        row = c.execute("SELECT * FROM item WHERE uid=?", (a.budget,)).fetchone()
        if not row:
            raise SystemExit("没有该条目")
        blocks = [{k: r[k] for k in r.keys()} for r in c.execute(
            "SELECT id,kind,offset_sec,seq,text,author,weight FROM content_block "
            "WHERE item_uid=?", (a.budget,))]
        b = compute_budget({k: row[k] for k in row.keys()}, blocks)
        for k, v in b.items():
            print(f"  {k:<20} {v}")
    elif a.uid and a.vault:
        d = collect_derived(c, a.uid)
        p = write_note(c, a.uid, a.vault, a.subdir,
                       related=suggest_related(c, a.uid, vault=a.vault),
                       summary=d.get("summary"),
                       key_points=d.get("key_points"),
                       insights=d.get("insights"),
                       topics=d.get("topics"),
                       evidence_ids=d.get("evidence_ids"))
        print(f"  已写入 {p}")
    else:
        print("用法：--budget UID 查预算；--uid UID --vault PATH 输出笔记")
    c.close()


def write_tag_index(con, vault, outname: str = "_全部标签.md") -> dict:
    """写 _全部标签.md —— 从 topic_member 现算，不再是一份手工快照

    为什么必须有生成器（2026-11-09）：

      这个文件此前是一次性产物，全项目没有任何代码写它。于是它停在
      topics: 1701，而库里已经是 1784 —— 而且 1701 个 [[X]] 里 1598 个
      指向不存在的笔记，全库悬空链接几乎全来自这一个文件。

    判据沿用视频笔记那套（本文件 593 行的 ctx["moc_topics"]）：
      有 MOC 的主题   -> [[X]] ★ · N     双链到真实存在的主题页
      没有 MOC 的主题 -> #X · N         hashtag，不产生悬空链接

    为什么不是干脆只列有 MOC 的：单例主题不是噪声，是「这张标签只描述了
    这一个视频」。过滤掉它，那条视频在主题维度上就消失了 —— 而 hashtag
    在 Obsidian 里仍可点、仍进标签面板，只是不进 Graph View。
    """
    vault = Path(vault)
    try:
        rows = con.execute(
            "SELECT topic, COUNT(*) c FROM topic_member "
            "GROUP BY topic ORDER BY c DESC, topic").fetchall()
    except sqlite3.OperationalError:
        return {"written": 0, "topics": 0, "linked": 0}
    if not rows:
        return {"written": 0, "topics": 0, "linked": 0}
    # ★ 与 write_moc 的口径必须完全一致（2026-11-09）：
    #   只判 c >= 3 是不够的 —— write_moc 还有 _EXCLUDE（形式词不建 MOC），
    #   于是「知识科普 210」会被这里当成「有 MOC」写成 [[知识科普]]，
    #   而那个文件根本不存在，仍然悬空。实测第一版有 4 个漏网。
    _FORM_WORDS = {"知识科普", "科普", "教程", "B站短视频", "B站弹幕文化"}
    has_moc = {t for t, c in rows if c >= 3 and t not in _FORM_WORDS}
    groups = {}
    for t, c in rows:
        ch = (t or "?")[0].upper()
        key = ch if (ch.isascii() and ch.isalpha()) else "其他"
        groups.setdefault(key, []).append((t, c))
    L = ["---", "type: tag-index", "topics: %d" % len(rows), "---", ""]
    L.append("# 全部标签（%d）" % len(rows))
    L.append("")
    L.append("> 有主题页的标 ★（可直接点开）；没有的写成 hashtag —— "
             "它仍能在标签面板里搜到，但不会在 Graph View 里留下孤立小点。")
    linked = 0
    for key in sorted(groups, key=lambda k: (k == "其他", k)):
        L += ["", "## %s" % key, ""]
        for t, c in groups[key]:
            if t in has_moc:
                L.append("- [[%s]] ★ · %d" % (t, c))
                linked += 1
            else:
                L.append("- #%s · %d" % (t.replace(" ", "-"), c))
    (vault / outname).write_text(chr(10).join(L) + chr(10), encoding="utf-8")
    return {"written": 1, "topics": len(rows), "linked": linked}
