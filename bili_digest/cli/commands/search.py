#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""检索命令（cmd_search）—— 块级 / 条目级 / 分区三种链路都在这里"""

import argparse
import json
import sqlite3
import sys
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass


# 必须先导入 paths：模块分目录后，是它把 8 个子目录挂上 sys.path 的。
# 少了这一行，下面的 `import core_schema` 之类的短名导入会解析不到
# （实测报 ModuleNotFoundError: No module named 'core_schema'）。
from bili_digest import paths  # noqa: F401  （导入即生效，不需要它的名字）

from bili_digest.schema import core_schema as cs
from bili_digest.quality import lifecycle as lc
from bili_digest.retrieve import rag_core as rc
from bili_digest.paths import source_key, bili_uid
from bili_digest import paths as cs_paths
from bili_digest.schema.core_schema import (BLOCK_KINDS, TIER_CACHE, TIER_KNOWLEDGE,
                         TIER_RAW, connect)

DEFAULT_DB = str(cs_paths.DB)
DEFAULT_VEC = str(cs_paths.VEC)

from bili_digest.cli.helpers import db_of, _log_search


def _hit_ids(h, a) -> str:
    """每条结果后的短 id：短 uid 常驻，block id 只在 --show-id 时给

    为什么短 uid 要常驻：annotate --add 这条老路要的是 uid，
    而搜索结果此前完全不显示 uid —— 于是那条路实际走不通，
    用户得先去别处把 bilibili:BV1xxx 找出来。这一步是批注最大的摩擦。
    """
    uid = str(h.get("item_uid") or h.get("uid") or "")
    short = uid.split(":")[-1] if uid else ""
    out = (" · " + short) if short else ""
    if getattr(a, "show_id", False):
        bid = h.get("block_id")
        out += (" · block %s" % bid) if bid is not None else ""
    return out


def _parse_ranks(raw, n: int) -> list:
    """解析 --pick 1,4,6 → [1,4,6]；越界/非法一律丢掉（不静默改数）"""
    out = []
    for part in str(raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            k = int(part)
        except ValueError:
            continue
        if 1 <= k <= n and k not in out:
            out.append(k)
    return out


def _apply_feedback(con, a, hits, qid) -> None:
    """--pick / --note / --pin：把反馈折进检索这一条命令

    为什么必须折进来（实测，不是推想）：
      pick N 要 2 次进程（search + pick），且绑定 last_query；
      annotate --add 要的 uid 在屏幕上根本不存在；
      而结果页上的提示语早就写着这两件事 —— 145 次检索只换来 3 条采纳。
    提醒已经试过且无效，所以这里改的是「少开一条命令」，不是「说得好听一点」。
    """
    from bili_digest.quality import obs

    done = []
    for r in _parse_ranks(getattr(a, "pick", None), len(hits)):
        h = hits[r - 1]
        uid = h.get("item_uid") or h.get("uid")
        ok = obs.log_pick(con, r, uid, query_id=qid,
                          question=getattr(a, "query", ""),
                          block_id=h.get("block_id"))
        done.append(("采纳", r, uid, ok))

    note = getattr(a, "note", None)
    if note:
        try:
            r, text = int(note[0]), str(note[1]).strip()
        except (TypeError, ValueError):
            r, text = 0, ""
        if text and 1 <= r <= len(hits):
            from bili_digest.distill import annotate as _an
            uid = hits[r - 1].get("item_uid") or hits[r - 1].get("uid")
            ok = _an.add_note(con, uid, text)
            done.append(("批注", r, uid, ok))
        elif text:
            print("  ! --note 的编号超出本次命中范围，未记录")

    if getattr(a, "pin", False):
        q = (getattr(a, "query", "") or "").strip()
        if q:
            from bili_digest.distill import annotate as _an
            from bili_digest.schema.core_schema import now_sec as _now
            try:
                _an.ensure_table(con)
                if con.execute("SELECT COUNT(*) FROM open_question WHERE question=?",
                               (q,)).fetchone()[0]:
                    done.append(("问题池", 0, "（已存在，未重复登记）", True))
                else:
                    con.execute(
                        "INSERT INTO open_question(item_uid,question,how,status,created_at)"
                        " VALUES(NULL,?,?,'open',?)",
                        (q, "检索时登记（--pin）", _now()))
                    con.commit()
                    done.append(("问题池", 0, q, True))
            except Exception as e:
                done.append(("问题池", 0, str(e)[:40], False))

    for kind, r, uid, ok in done:
        tail = str(uid).split(":")[-1]
        print("  %s %s%s → %s" % ("✓" if ok else "✗", kind,
                                  ("第 %d 条" % r) if r else "", tail))


def cmd_search(a) -> None:
    con = db_of(a)
    from bili_digest.retrieve import temporal as tp
    import time as _t
    _t0 = _t.time()

    # ── 晚交互重排：CLI 默认【关】──
    #
    # 实测（item 粒度，干净进程）：
    #   LATEON_DEPTH=0   首次 1.44 秒
    #   LATEON_DEPTH=30  首次 6.49 秒    <- +5.05 秒
    # 那 5 秒是加载 mLateOn（1.25 GB）—— 它只服务 item 粒度，
    # 而 CLI 是【每次冷启动】，所以这笔钱每查一次都要重付。
    #
    # 对比：MCP（kb_mcp.py）是常驻进程，只付一次然后每次 +48 ms ——
    # 那才是晚交互的正确场景，所以 MCP 那边保持开着。
    #
    # 换来的是 top-1 81.5% -> 97.0%（实测，200 条）。要这个精度就加 --rerank。
    if not getattr(a, "rerank", False):
        from bili_digest.retrieve import retrieve as _rv
        _rv.LATEON_DEPTH = 0

    gran = getattr(a, "granularity", "block")

    # 观众反应（评论/弹幕）的开关：两个粒度此前默认不一致 —— block 含、
    # item 排除，而 item 那个开关（include_audience_blocks）没暴露到 CLI。
    # 统一成 --audience：不给就跟各自原默认，给了就覆盖。
    # 注意必须在这里定义：item 粒度在 block 分支之前就 return 了。
    _aud = getattr(a, "audience", None)
    if _aud is None and getattr(a, "content_only", False):
        _aud = "exclude"

    # ── 形式参数的合法性 ──
    # min > max 时 form_filter 会【静默返回空】—— 界面照常显示
    # 「形式 时长 10~5分」与「命中 0 条」，用户很容易读成「库里没有」。
    # 这是项目一贯反对的「默认值恰好静默地错」，所以在入口就拦掉。
    for _lo, _hi, _name in (
            (getattr(a, "min_duration", None), getattr(a, "max_duration", None), "时长"),
            (getattr(a, "min_blocks", None), getattr(a, "max_blocks", None), "块数")):
        if _lo is not None and _hi is not None and _lo > _hi:
            raise SystemExit(
                f"{_name}范围反了：min={_lo} > max={_hi}，不可能有结果"
                f"（若确实想按上限筛，去掉 min）")

    # ── 段级：把召回限定在【语义段】上 ──
    #
    # 为什么加这一档（依据 Visual Agentic Memory, arXiv 2605.16481）：
    #   它的核心论点是「Embeddings alone are insufficient for episodic
    #   retrieval over long timelines」，解法是把记忆分成两条通路 ——
    #   事件摘要走【情境检索】，原始观测走【检视】，两者共享时间元数据。
    #
    #   对照本项目：我有「条目级摘要」（summary，太粗）与「块」（seg 原文、
    #   字幕行、弹幕，太细），中间那层【段】虽然在库里有（729 条 subtitle_seg），
    #   也能作为普通块被召回，但【没有段级的检索入口】——
    #   于是用户问「哪一段讲了 X」时，返回的是零散的字幕行与弹幕，
    #   而不是那一段本身。这正是 VAM 说的「时间通路」缺失。
    #
    #   实现上它不需要新链路：段就是块，只是把 kinds 限定住。
    seg_mode = (gran == "seg")
    if seg_mode:
        gran = "block"

    # ── 条目级 / 主题级：走统一检索入口（retrieve.py）──
    # 概念上粒度不是「另一种检索器」，而是「召回后如何聚合」；
    # 这里把两种链路的块级召回结果交给 retrieve 做聚合。
    if gran in ("item", "topic"):
        from bili_digest.retrieve import retrieve as rv
        if getattr(a, "partitioned", False):
            from bili_digest.retrieve import partitioned_search as ps
            from fastembed import TextEmbedding
            vi = ps._load_index()
            model = TextEmbedding(model_name=ps.EMBED_MODEL,
                                  cache_dir=str(Path(__file__).parent / "models"))
            mode = "partitioned"
        else:
            # 只读检索：mmap 加载（实测 0.03 秒 vs load 0.43 秒，常驻内存 1 MB vs 565 MB）
            vi = rc.VectorIndex(a.vec, readonly=True)
            model = None
            mode = "hybrid"
        kw = {}
        if a.uid:
            kw["item_filter"] = a.uid
        if a.since or a.until:
            kw["since"] = a.since
            kw["until"] = a.until
            kw["time_field"] = a.time_field
        if getattr(a, "deep", False):
            print("  深查：改写查询中（每查询一次 LLM 调用）…")
        if _aud == "include":
            kw["include_audience_blocks"] = True
        hits = rv.retrieve(con, vi, a.query, granularity=gran, top_k=a.top_k,
                           mode=mode, model=model,
                           termify=getattr(a, "deep", None), **kw)
        print(f"  {gran} 粒度 命中 {len(hits)} 条（链路 {mode}）")
        # ★ 请求数 > 实得数时要说清为什么，否则用户以为「库里只有这么多」。
        #   条目级有条结构上限：RECALL_K["item"]=60 只召回 60 个块再聚合去重，
        #   实测 --top-k 100 只能返回 25 条（2026-11-24）。
        #   「命中 N 条」不解释上限，等于把结构限制说成内容结论 —— 静默失效的一种。
        if len(hits) < a.top_k and gran in ("item", "topic"):
            from bili_digest.retrieve.retrieve import RECALL_K as _RK
            _cap = _RK.get(gran)
            if _cap:
                print(f"  ⚠ 要了 {a.top_k} 条、只能给 {len(hits)} 条 —— "
                      f"{gran} 粒度的召回上限是 {_cap} 个块（RECALL_K），"
                      f"聚合去重后条目数更少。这不是「库里只有这么多」。")
        print()
        _log_search(con, a, hits, mode, gran, _t0,
                    top_uid=(hits[0].get("item_uid") if hits else None))
        for i, h in enumerate(hits, 1):
            if gran == "item":
                print(f"  [{i}] {h['score']:.3f} 《{str(h['title'])[:40]}》"
                      f"  命中 {h['n_hits']} 块 {h['matched_kinds']}")
                ev = h["evidence"]
                print(f"        证据[{ev['kind']}/{ev['origin_hint']}] "
                      f"{ev['text'][:60]}")
                if h["summary"]:
                    print(f"        摘要: {h['summary'][:64]}")
                if a.show_source and h.get("url"):
                    print(f"        {h['url']}")
            else:
                print(f"  [{i}] {h['score']:.3f} 「{h['topic']}」"
                      f"  {h['n_items']} 个条目")
                for it in h["items"][:4]:
                    print(f"        {it['score']:.3f} {it['evidence'][:58]}")
        con.close()
        return

    if getattr(a, "partitioned", False):
        # 分区检索：按「块间独立度」分组，各自归一化后融合
        # （见 partitioned_search.py 的说明：字幕行与弹幕在同一向量空间
        #   竞争时尺度不可比，且绝对相似度阈值不可用）
        from bili_digest.retrieve import partitioned_search as ps
        from fastembed import TextEmbedding
        vi = ps._load_index()
        model = TextEmbedding(model_name=ps.EMBED_MODEL,
                              cache_dir=str(Path(__file__).parent / "models"))
        hits = ps.search(con, vi, model, a.query, a.top_k, item_filter=a.uid)
        dropped = None
        if hits and "_dropped_partitions" in hits[-1]:
            dropped = hits.pop()["_dropped_partitions"]
        print(f"  分区检索 命中 {len(hits)} 条\n")
        _log_search(con, a, hits, "partitioned", "block", _t0)
        for i, h in enumerate(hits, 1):
            loc = {"subtitle_seg": "段落", "subtitle": "字幕行", "danmaku": "弹幕",
                   "comment": "评论", "meta": "标题简介"}.get(h["kind"], h["kind"])
            tm = ""
            if h.get("offset_sec") is not None:
                m, s = divmod(int(h["offset_sec"]), 60)
                tm = f" {m:02d}:{s:02d}"
            print(f"  [{i}] {h['part_score']:.3f} [{h['partition']}/{loc}]{tm} "
                  f"{h['text'][:60]}")
            if a.show_source:
                print(f"        ← 《{str(h['title'])[:40]}》 {h.get('url') or ''}")
        if dropped:
            print(f"\n  （分区被门控丢弃：{dropped} —— 最高相似度低于阈值，"
                  f"视为该分区无相关内容）")
        con.close()
        return

    # --fast：纯全文检索，不碰向量索引（也就不会触发模型加载）。
    # 实测端到端 2.19 秒 -> 0.21 秒；代价是单路（R@10 98.7% -> 95.3%）。
    _fast = getattr(a, "fast", False)
    vi = None if _fast else rc.VectorIndex(a.vec)
    if vi is not None and not vi.size:
        raise SystemExit("向量索引为空，先跑 `kb.py index`")
    k = rc.auto_top_k(a.query, a.top_k) if a.auto_k else a.top_k
    # 段级（-g seg）：只召回语义段。用 kinds 限定即可 ——
    # 段就是块，只是要把「字幕行 / 弹幕 / 评论」排除在外，
    # 这样返回的才是「那一段」，而不是围绕它的零散碎片。
    #
    # --content-only：只召回「内容本身」的块（字幕段 / 摘要 / 要点 / 洞察 /
    # 观众视角 / 元数据），排除评论与弹幕。实测（fragment 档 40 条）：
    #   默认      不同视频 6.20 · 平均 228 字 · 每条查询混入 4.78 条评论/弹幕
    #   只内容类   不同视频 5.83 · 平均 316 字 · 混入 0 条
    # 即：信息密度 +40%、噪音归零，代价是多样性 -6%。默认行为已被大量评估
    # 验证过（R@10 三档都不变），所以做成开关而不是改默认。
    _CONTENT = ("subtitle", "subtitle_seg", "summary", "key_points",
                "insights", "audience", "seg_summary", "meta")
    # --sources：按证据角色选来源（2026-11-04 加）。
    #
    # 为什么加：--kinds 早就能精确指定，但要记 12 个 kind 名，
    # 而用户真正想说的是「我只要视频讲的」「连摘要一起」「全都要」。
    # 三档正好对应 provenance（schema/types.py 的角色定义）：
    #   primary   只用正文             subtitle_seg / body
    #   derived   再加摘要要点与标题    summary / key_points / insights /
    #                                 seg_summary / audience / meta
    #   all       全部（含评论弹幕）    <- 默认行为，保持兼容
    #
    # 注意 subtitle 不在任何档里 —— 它已出池（与 subtitle_seg 重叠 99%，
    # 只做时间定位），只在 -g seg / --kinds 显式指定时才可能出现。
    _SRC = getattr(a, "sources", None)
    if _SRC:
        from bili_digest.schema.types import provenance_of as _pof
        # human（批注）只在 all 里 —— 它是人写的判断，
        # 不属于「正文」「提炼产物」任何一档；单独成档的语义是
        # 「我要看我自己的判断」，而现在的 CLI 没有那个用法。
        _want = {"primary": {"primary"},
                 "derived": {"primary", "context", "derived"},
                 "all": {"primary", "context", "derived", "reaction", "human"}}[_SRC]
        _POOL_KINDS = ("subtitle_seg", "body", "meta", "summary", "key_points",
                       "insights", "audience", "seg_summary", "annotation",
                       "growth", "comment", "danmaku")
        _kinds = [k for k in _POOL_KINDS if _pof(k) in _want]
    elif seg_mode:
        _kinds = ["subtitle_seg"]
    elif _aud == "exclude":
        _kinds = list(_CONTENT)
    else:
        _kinds = a.kinds.split(",") if a.kinds else None
    hits = rc.hybrid(con, vi, a.query, top_k=k,
                     no_vector=_fast,
                     item_filter=a.uid, kinds=_kinds,
                     since=a.since, until=a.until,
                     time_field=a.time_field, recency=a.recency,
                     min_duration=a.min_duration, max_duration=a.max_duration,
                     min_blocks=a.min_blocks, max_blocks=a.max_blocks)
    if not a.no_rerank:
        hits = rc.heuristic_rerank(hits, a.query)
    tinfo = ""
    if a.since or a.until:
        tinfo = f"  时间 {tp.describe(a.since, a.until)}（按 {a.time_field}）"
    if a.recency:
        tinfo += f"  近期加权 {a.recency}"
    # 形式过滤也要回显 —— 否则「结果变少了」会被误当成「库里没有」。
    # （这是检索界面的一条老规矩：任何筛选条件都要说清，
    #   因为「N 条」这个数字本身看不出是被筛过的。）
    finfo = []
    if a.min_duration is not None or a.max_duration is not None:
        lo, hi = a.min_duration, a.max_duration
        if lo and hi:
            finfo.append(f"时长 {lo // 60}~{hi // 60}分")
        elif lo:
            finfo.append(f"时长 ≥{lo // 60}分")
        else:
            finfo.append(f"时长 ≤{hi // 60}分")
    if a.min_blocks is not None or a.max_blocks is not None:
        lo, hi = a.min_blocks, a.max_blocks
        if lo is not None and hi is not None:
            finfo.append(f"块数 {lo}~{hi}")
        elif lo is not None:
            finfo.append(f"块数 ≥{lo}")
        else:
            finfo.append(f"块数 ≤{hi}")
    if finfo:
        tinfo += "  形式 " + "·".join(finfo)
    # --fast 走纯全文：既不是混合检索，也拿不到查询向量相似度，
    # 两个标签都得跟着改，否则界面会说谎。
    _mode_label = "全文检索（--fast）" if _fast else "混合检索"
    print(f"  {_mode_label} 命中 {len(hits)} 条（top-k={k}"
          f"{'，自适应' if a.auto_k else ''}）{tinfo}")
    # 查询级向量相似度：融合分只有相对次序，这个量能大致区分
    # 「库里有没有相关内容」（实测中位数 0.82 vs 0.55）。只报数，不下结论。
    # --fast 没有查询向量，这个数不存在；打印 0.00 会被读成「完全不贴题」。
    _vs = None if _fast else (hits[0].get("query_vec_sim") if hits else None)
    if _vs is not None:
        print(f"  语义贴近度 {_vs:.2f}（0~1，越高说明库里有越贴题的内容）")
    # 断崖提示 —— 把「注意力成本」与「结果分布」说清楚。
    #
    # ★ 措辞必须只描述分布、不断言结论（这是实测踩出来的）：
    #   「齐平」有两种成因，而只看比值【分不清】：
    #     多条都相关（如「Frida hook 怎么用」——3 条字幕都讲这件事，分数自然接近）
    #     都不相关（分数也接近，但那是噪声齐平）
    #   最初我把齐平直接写成「库里可能没有真正相关的」—— 实测立刻误报：
    #   Frida 那条明明命中 3 条高度相关的字幕，却被判「可能没有」。
    #   所以我只说「没有明显优劣，需要你自己判断」，把结论留给看得见内容的人。
    # 覆盖信息（-v）：让「这条我读到哪一步」跟着结果走。
    #
    # quality/coverage.py 的 annotate_hits 早就写好了（docstring 说这是
    # 「答库里没有时能分清三种情况」的落地点），但零调用点 —— 2026-10-30 审计发现。
    # 接在这里：默认关（每条要多查一次 coverage），加 -v 才付这个成本。
    if getattr(a, "verbose", False):
        try:
            from bili_digest.quality import kb_cov as _cov
            _cov.annotate_hits(con, hits)
        except Exception as _e:
            print(f"  （覆盖信息不可用：{type(_e).__name__}）")

    _cl = rc.cliff(hits)
    if _cl["flat"]:
        print(f"  · 结果分数齐平（最小相邻比值 {_cl['ratio']}）——"
              f"没有哪条明显突出，请自己看内容判断")
    elif _cl["cut"] < len(hits):
        print(f"  ↓ 第 {_cl['cut']} 条之后有断层（比值 {_cl['ratio']}）——"
              f"再往后的 {len(hits) - _cl['cut']} 条多半是填充")

    # ── 降低反馈摩擦（「反者道之动」审视的落地）──
    #
    # 那次审视发现一条最隐蔽的反向运动：
    #   系统做的事越多（抓取/提炼/建边/评分/社区/导出），
    #   就越需要判据来判断「做得好不好」；而判据的质量取决于【人给的信号量】，
    #   后者零增长（6 个需要人给信号的机制，总共只有 8 条输入，3 个是零）。
    #   即：自动化越成功 → 越依赖反馈 → 反馈越少。
    #
    # 对策不是催人多用，而是把【反馈的成本降到接近零】——
    # 就在他看到结果的那一刻提示，而且说清「用了会带来什么」。
    try:
        from bili_digest.quality import obs as _obs
        rows_n = con.execute("SELECT COUNT(*) FROM pick_log").fetchone()[0]
        same = con.execute("SELECT COUNT(*) FROM query_log WHERE question=?",
                           (a.query,)).fetchone()[0]
        tip = ["当场采纳：加 --pick 3（可 --pick 1,4,6 一次多条）"]
        if same > 1:
            tip.append(f"这个问题你问过 {same} 次")
        # 「5 条」是有依据的：《Introduction to Information Retrieval》(Manning
        # et al., Cambridge 2008) 讲相关反馈的评估时明确说 ——
        #   「Successful use of relevance feedback requires enough judged
        #     documents, otherwise the process is unstable in that it may
        #     drift away from the user's information need. Accordingly,
        #     having at least five judged documents is recommended.」
        # 也就是说：少于 5 条时，用它去改排序反而会【漂移离开用户的需求】。
        # 而这里原本写的是「到 10 条」—— 那是我拍的数字，没有依据。
        #
        # 顺带记两条同一节里的结论（以后真要做反馈学习时会用到）：
        #   · 「one round of feedback is often very useful. Two rounds is
        #      sometimes marginally more useful」→ 一轮就够，别做多轮
        #   · 评估反馈有个陷阱：在【全部文档】上评会作弊（已判相关的本来
        #     就排高了），而在【残余集合】上评又可能比原查询还差 ——
        #     所以最靠谱的评估是用户视角（用户多快找到相关文档）。
        #     本项目 pick 记录的正是「用户采纳了哪条」，属于用户视角的信号。
        if 0 < rows_n < 5:
            tip.append(f"已攒 {rows_n} 条采纳（满 5 条才够用，见下方注释）")
        print(f"  · {' · '.join(tip)}")
        # 「感受」这条线索的入口提示。
        # 按 INTERACT 2025 那篇 Obsidian 案例核对「用户会怎么问」与
        # 「库里存了什么」时，annotation 是半通状态：能存（kb.py annotate）、
        # 能搜（进了 FTS），但【没有任何地方提示它存在】——
        # 用户不知道可以写，于是那条线索实际上是空的。
        # 提示只在「结果看起来还没定论」（命中少或分数齐平）时出现，
        # 免得每次检索都刷一行噪声。
        if len(hits) < 3 or _cl["flat"]:
            print("  · 想留一句自己的判断：kb.py annotate --add <条目> \"...\""
                  "（会进检索，以后能搜到）")
    except Exception:
        pass

    # ── 同条目集中的提示 ──
    #
    # 依据：Carbonell & Goldstein 的 MMR (SIGIR 1998) 引出的「结果多样性」问题。
    # 我按它去量化本项目的冗余，结果推翻了自己的假设 ——
    # 实测（8 条改写查询）：top-10 里单条目占比均值 48%、最高 100%，
    # 但【时间相邻对只 0.4】、【近似重复 0 对】。
    #   —— 2026-10 复核（8 条查询 × k=8 与 k=24，共 2432 对）：近重复
    #      （结果内两两向量相似度 ≥0.92）只有 1 对，仍是 0.0%。
    #      同条目占比 k=8 时 53.1% / k=24 时 34.9%（加大 k 会引入别的条目）。
    #      对照：Lineage Collapse (Zenodo 22331060) 报的是【文档集合】场景下
    #      重复占 top-5 槽位 89.4%（去重后准确率 +16.6 点）—— 本项目不同：
    #      已有 text[:40] 的字面去重 + 短块降权，且语料是内容块而非文档副本。
    # 也就是说：冗余不是「同一视频的相邻段各占一席」，也不是「重复文本」，
    # 而是【同一视频的不同位置都相关】—— 而那往往是合理的：
    # 查「25岁在不同类型单位上班的感受」，那期视频的 12 段都在讲这件事，
    # top-10 全来自它是对的。
    #
    # 所以【不该上 MMR】：那会牺牲「该视频就是答案」的情形，去展示相关性
    # 更低的其它条目。正确做法是【切粒度】—— 条目级聚合（-g item）
    # 本来就能回答「是哪一期」。这里只加一行提示，让用户知道那个入口存在
    # （否则他只会看到 10 条同源结果，不知道该换粒度）。
    if gran == "block" and len(hits) >= 4:
        from collections import Counter as _C
        _c = _C(h.get("item_uid") for h in hits)
        _top_uid, _top_n = _c.most_common(1)[0]
        if _top_n >= max(4, len(hits) // 2):
            _t = next((h.get("title") for h in hits
                       if h.get("item_uid") == _top_uid), "")
            print(f"  · 其中 {_top_n}/{len(hits)} 条来自《{str(_t)[:28]}》"
                  f"—— 想只看「是哪一期」用 -g item；看整段用 -g seg")

    print()
    qid = _log_search(con, a, hits, "hybrid", "block", _t0,
                      top_uid=(hits[0].get("item_uid") if hits else None))
    for i, h in enumerate(hits, 1):
        print(f"  [{i}] {rc.fmt_hit(h)}{_hit_ids(h, a)}")
        if getattr(a, "verbose", False) and h.get("coverage"):
            _note = h.get("coverage_note") or ""
            print(f"      覆盖 {h['coverage']}" + (f" · {_note}" if _note else ""))
        if a.show_source and h.get("title"):
            print(f"        ← 《{h['title'][:40]}》 {h.get('url') or ''}")
    _apply_feedback(con, a, hits, qid)
    con.close()
