#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
kb —— B站知识库统一入口

把各模块串成一条链：
  core_schema   通用 schema（平台无关）
  adapters      平台适配与导入（目前 B站可用）
  lifecycle     分级与 TTL
  obsidian_out  笔记输出
  rag_core      混合检索（HNSW 向量 + jieba 全文）

典型流程：
  1. 采内容   python kb.py fetch    BV1xxx --db knowledge.db
  2. 导已有   python kb.py import   --digest bili-digest-out/
  3. 管屏蔽   python kb.py block    add --kind up --value 12345 --label 某UP
  4. 定分级   python kb.py retier   --apply
  5. 建索引   python kb.py index
  6. 出笔记   python kb.py note     --vault D:\\Obsidian --uid bilibili:BV1xxx
  7. 检索     python kb.py search   "造枪的路线"
"""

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

HERE = Path(__file__).parent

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


def db_of(a) -> sqlite3.Connection:
    return connect(a.db)


# ─────────────────────── 运行 ───────────────────────
def cmd_init(a):
    con = db_of(a)
    mode = cs.ensure_fts(con)
    print(f"  已建库 {a.db}")
    print(f"  schema v{cs.SCHEMA_VERSION}  FTS 方案 {mode}"
          f"（jieba {'可用' if cs.has_jieba() else '缺失，已退到 trigram'}）")
    con.close()


def cmd_fetch(a):
    from bili_digest.adapters import adapters
    con = db_of(a)
    ad = adapters.get_adapter(a.platform)
    for raw in a.ids:
        # 两种写法都认（裸 BV 号 / bilibili:BVxxx）—— 前缀不能进 API 请求，
        # 否则 bvid=bilibili:BVxxx 会得到 -400「请求错误」（实测）。
        iid = cs.bare_id(raw)
        try:
            r = adapters.import_item(con, ad, iid, fetch_content=not a.meta_only)
            print(f"  {iid}: {r}")
        except Exception as e:
            print(f"  {iid}: 失败 {type(e).__name__} {str(e)[:60]}")
    con.close()


def cmd_import(a):
    from bili_digest.adapters import adapters
    con = db_of(a)
    base = Path(a.digest)
    raws = []
    if (base / "raw.sqlite").exists():
        # 传入的是单个视频目录：要指向目录里的 raw.sqlite，
        # 而不是目录本身（否则 sqlite3 报 unable to open database file）
        raws = [(base.name, base / "raw.sqlite")]
    else:
        raws = [(d.name, d / "raw.sqlite") for d in sorted(base.iterdir())
                if d.is_dir() and (d / "raw.sqlite").exists()]
    if not raws:
        print(f"  在 {base} 下没找到 raw.sqlite")
        return
    agg = {"ok": 0, "skipped": 0, "blocks": 0}
    for name, raw in raws:
        r = adapters.import_digest(con, raw)
        if r.get("skipped"):
            agg["skipped"] += 1
            print(f"  {name}: 屏蔽跳过（{r['reason']}）")
        elif r.get("error"):
            print(f"  {name}: {r['error']}")
        else:
            blk = r.get("blocks") or {}
            n = sum(blk.values()) if isinstance(blk, dict) else blk
            agg["ok"] += 1
            agg["blocks"] += n
            print(f"  {name}: {n} 块  tier={r['tier']}  score={r['score']}")
    print(f"\n  导入 {agg['ok']} 条，跳过 {agg['skipped']} 条，共 {agg['blocks']} 块")
    print(f"  库内现有 {cs.stats(con)['items']} 条目")
    con.close()


def cmd_block(a):
    con = db_of(a)
    if a.action == "add":
        cs.add_block_rule(con, a.kind, a.value, a.label, a.reason)
        con.commit()
        print(f"  已加屏蔽 {a.kind}:{a.value}"
              f"{' (' + a.label + ')' if a.label else ''}")
        print("  提示：跑 `kb.py retier --apply` 让已入库内容也生效")
    elif a.action == "rm":
        cur = con.execute("DELETE FROM blocklist WHERE kind=? AND value=?",
                          (a.kind, a.value))
        con.commit()
        print(f"  已删 {cur.rowcount} 条规则")
    elif a.action == "list":
        rules = cs.load_blocklist(con)
        for kind in BLOCK_KINDS:
            items = rules[kind]
            if items:
                print(f"  [{kind}] {len(items)} 条")
                for e in items[:20]:
                    print(f"      {e['value']}"
                          f"{'  ' + e['label'] if e['label'] else ''}")
    con.close()


def cmd_retier(a):
    con = db_of(a)
    r = lc.sweep(con, apply=a.apply)
    print(f"  扫描 {r['total']} 条")
    for t, n in sorted(r["by_tier"].items(), key=lambda x: -x[1]):
        print(f"    {t:<12} {n}")
    if a.expire:
        e = lc.expire(con, apply=a.apply)
        print(f"  TTL 到期 {e['expired']}  容量淘汰 {e['evicted']}  "
              f"事后屏蔽 {e['blocked_knowledge']}")
    print("  演练模式；加 --apply 生效" if not a.apply else "  已生效")
    con.close()


def _as_uid(raw: str) -> str:
    """把「裸 id」或「已带平台前缀的 uid」统一成 uid

    为什么抽出来：原先两处直接拼接平台前缀，而项目有约定
    （测试 TestSingleSource 会拦）—— 前缀只能由 adapter 层的
    bili_uid() / source_key() 决定，业务代码自己拼会让「多平台」这个前提失效。
    """
    # bili_uid 已在文件顶部随 source_key 一起导入
    return raw if ":" in (raw or "") else bili_uid(raw)


def cmd_question(a):
    """待验证问题的池子 —— 由 `kb.py synth --questions` 产出，人来标记已解决

    为什么该有独立入口（一次博弈论审视的结论）：
      审视「哪些机制输入为零」时发现 open_question 一直是空的。
      查原因：annotate.py 的注释写着「由 synthesize --questions 产出」，
      但 synthesize 实际只写 synthesis 表 —— 承诺的路径没接上，成了死表。
      三种「零输入」的原因不同，解法也不同：
        open_question  【没有入口】→ 补入口（本条）
        blocklist      有入口但没用 → 那是选择，不是缺陷
        mark           刚建 → 等积累
    """
    con = db_of(a)
    from bili_digest.distill import annotate
    annotate.ensure_table(con)

    if a.resolve or a.drop:
        qid = a.resolve or a.drop
        st = "answered" if a.resolve else "dropped"
        cur = con.execute("UPDATE open_question SET status=? WHERE id=?", (st, qid))
        con.commit()
        if cur.rowcount:
            print(f"  ✓ 问题 #{qid} → {st}")
        else:
            print(f"  没有 #{qid}")
        con.close()
        return

    rows = con.execute("""SELECT id,question,how,status,created_at FROM open_question
                          ORDER BY CASE status WHEN 'open' THEN 0 ELSE 1 END, id""").fetchall()
    if not rows:
        print("  问题池是空的。先跑 kb.py synth --questions 产出一批待验证问题。")
        con.close()
        return
    open_n = sum(1 for r in rows if r["status"] == "open")
    print(f"  待验证问题 {len(rows)} 个（未解决 {open_n}）\n")
    for r in rows:
        mark = {"open": "·", "answered": "✓", "dropped": "×"}.get(r["status"], "?")
        print(f"  {mark} #{r['id']:<4} {r['question'][:76]}")
        if a.verbose and r["how"]:
            print(f"        为什么现有材料答不了: {r['how'][:70]}")
    print(f"\n  标记已解决: kb.py question --resolve <id>")
    print(f"  放弃:       kb.py question --drop <id>")
    con.close()


def cmd_mark(a):
    """给条目打/去「重要」标记 —— marked 维度（权重 0.20）的写入路径"""
    from bili_digest.quality import lifecycle as lc
    con = db_of(a)
    uid = _as_uid(a.uid)
    row = con.execute("SELECT item_id,title FROM item WHERE uid=?", (uid,)).fetchone()
    if not row:
        print(f"  库里没有 {uid}")
        con.close()
        return
    before = lc.score_item(con, uid)["score"]
    lc.set_mark(con, uid, a.name, not a.off)
    after = lc.score_item(con, uid)["score"]
    act = "取消" if a.off else "打上"
    print(f"  {act}「{a.name}」标记: {row['item_id']}  {str(row['title'])[:40]}")
    print(f"  分数 {before:.3f} → {after:.3f}（{after - before:+.3f}）")
    print(f"  提示：跑 kb.py retier --apply 才会写进 lifecycle 表")
    con.close()


def cmd_pick(a):
    """记一次「采纳」—— 检索后哪条真的有用。

    这是本项目唯一的【真实反馈信号】：它同时说明「这条对」与
    「它排在第几名」。（此前只记了问了什么、命中几条，没记哪条被用了，
    导致「评分好不好」「排序对不对」都只能靠抽样看标题来判断。）
    """
    from bili_digest.quality import obs
    con = db_of(a)
    obs.ensure_pick_table(con)

    if a.list:
        rows = con.execute("SELECT * FROM pick_log ORDER BY id DESC LIMIT 30").fetchall()
        if not rows:
            print("  还没有采纳记录。用法：先 kb.py search \"...\"，再看结果，"
                  "然后 kb.py pick <第几条>")
            con.close()
            return
        print(f"  最近 {len(rows)} 条采纳:")
        for r in rows:
            it = con.execute("SELECT item_id, title FROM item WHERE uid=?",
                             (r["item_uid"],)).fetchone()
            print(f"    #{r['rank']:<2} {r['item_uid'].split(':')[-1]:<14} "
                  f"{str(it['title'])[:36] if it else '(条目已不在)'}"
                  f"{'  · ' + r['note'] if r['note'] else ''}")
        # 排名分布 —— 这是「排序质量」的直接证据
        dist = {}
        for r in con.execute("SELECT rank, COUNT(*) n FROM pick_log "
                             "WHERE rank IS NOT NULL GROUP BY rank ORDER BY rank"):
            dist[r["rank"]] = r["n"]
        if dist:
            tot = sum(dist.values())
            top1 = dist.get(1, 0)
            print("  排名分布: " + " · ".join(f"{k}位×{v}" for k, v in dist.items()))
            print(f"  top1 占比 {top1/tot*100:.0f}%（越高说明排序越准）")
        con.close()
        return

    if a.uid:
        # 直接指定条目（跳过「第几条」）
        uid = _as_uid(a.uid)
        it = con.execute("SELECT item_id,title FROM item WHERE uid=?", (uid,)).fetchone()
        if not it:
            print(f"  库里没有 {uid}")
            con.close()
            return
        lq = obs.last_query(con)
        ok = obs.log_pick(con, 0, uid, query_id=lq["id"] if lq else None,
                          question=lq["question"] if lq else None, note=a.note)
        print(f"  {'✓' if ok else '✗'} 采纳 {it['item_id']}  {str(it['title'])[:44]}")
        con.close()
        return

    if not a.rank:
        print("  用法: kb.py pick <第几条>   或   kb.py pick --uid BVxxxx  或  kb.py pick --list")
        con.close()
        return

    lq = obs.last_query(con)
    if not lq:
        print("  还没有检索记录 —— 先跑一次 kb.py search")
        con.close()
        return

    # 从【存下来的命中】里取第 rank 条 —— 不再重跑查询。
    #
    # 为什么不能重跑（这是设计上的一个错误，实测才发现）：
    #   重跑的 top_k / granularity 未必与用户当时看的一致，于是「第 N 条」
    #   可能是另一个块。实测：search 显示第 2 条是某条讲 FRIDA hook 的字幕，
    #   而重跑后 pick 2 记成了另一个条目，并且 pick 2 与 pick 4 指向同一条。
    #   采纳记录的意义就在于「用户确实看到的哪一条」，重跑会破坏这个语义。
    stored = None
    try:
        if lq.get("hits_json"):
            stored = json.loads(lq["hits_json"])
    except Exception:
        stored = None

    if not stored:
        print("  最近那次查询没有存下命中（可能是旧版本记的）—— 重新 search 一次再来")
        con.close()
        return
    if len(stored) < a.rank:
        print(f"  最近查询「{lq['question']}」当时只列出 {len(stored)} 条，"
              f"没有第 {a.rank} 条")
        con.close()
        return
    h = stored[a.rank - 1]
    uid = h.get("uid")
    ok = obs.log_pick(con, a.rank, uid, query_id=lq["id"], question=lq["question"],
                      block_id=h.get("block_id"), note=a.note)
    it = con.execute("SELECT item_id,title FROM item WHERE uid=?", (uid,)).fetchone()
    print(f"  {'✓' if ok else '✗'} 采纳最近查询「{lq['question']}」的第 {a.rank} 条")
    print(f"     {str(it['title'])[:52] if it else uid}")
    print(f"     {str(h.get('text'))[:70]}")
    con.close()


def cmd_note(a):
    from bili_digest.output import obsidian_out as oo
    con = db_of(a)
    if a.list:
        # lifecycle 的主键列是 item_uid（不是 uid）
        for r in con.execute(
                "SELECT i.uid,i.title,l.tier FROM item i "
                "LEFT JOIN lifecycle l ON l.item_uid=i.uid "
                "WHERE COALESCE(l.tier,?) IN (?,?) ORDER BY i.saved_at DESC LIMIT ?",
                (TIER_CACHE, TIER_KNOWLEDGE, TIER_RAW, a.limit)):
            print(f"  {r['tier'] or '?':<10} {r['uid']:<24} {(r['title'] or '')[:44]}")
        con.close()
        return
    if not a.vault:
        raise SystemExit("需要 --vault 指定 Obsidian vault 路径")
    uids = a.uid or []
    if a.all:
        # 注意列名是 item_uid（lifecycle 表），不是 uid ——
        # 这条分支此前没被跑过（没人用 --all 导出过笔记），错误一直藏着
        #
        # 档位不该是硬门槛（见 README 的「评分的定位」），所以这里留口子：
        # 默认仍是 knowledge + raw（vault 是给人看的视图，一次从 79 篇变 353 篇
        # 会失焦），但 --tier 可指定、--all-tiers 可全导。
        if getattr(a, "all_tiers", False):
            tiers = (TIER_CACHE, TIER_KNOWLEDGE, TIER_RAW, "discarded")
        elif getattr(a, "tier", None):
            tiers = tuple(t.strip() for t in a.tier.split(",") if t.strip())
        else:
            tiers = (TIER_KNOWLEDGE, TIER_RAW)
        ph = ",".join("?" * len(tiers))
        uids = [r[0] for r in con.execute(
            f"SELECT item_uid FROM lifecycle WHERE tier IN ({ph})", tiers)]
    if not uids:
        raise SystemExit("没指定 --uid 也没有可输出的条目")
    for uid in uids:
        try:
            rel = oo.suggest_related(con, uid)
            # 取 LLM 提炼结果（含证据编号）一并写入笔记。
            # 用 oo.collect_derived 而不是在这里再取一遍 —— 两条入口
            # （本命令与 obsidian_out 的 CLI）各写一遍时，CLI 那条漏了整件事。
            d = oo.collect_derived(con, uid)
            p = oo.write_note(con, uid, a.vault, a.subdir, related=rel,
                              summary=d.get("summary"),
                              key_points=d.get("key_points"),
                              insights=d.get("insights"),
                              topics=d.get("topics"),
                              evidence_ids=d.get("evidence_ids"))
            lc.touch(con, uid)
            print(f"  {p.name}")
        except SystemExit as e:
            print(f"  {uid}: {e}")
    con.commit()
    con.close()


def cmd_index(a):
    con = db_of(a)
    # --rebuild：清空重建。
    #
    # 为什么必须给一个入口（实测查出来的缺口）：
    #   usearch 索引里会累积【孤儿向量】—— 块被删了（或重新提炼覆盖）
    #   而索引里的向量还在。清理前的实测是 57756 个向量 vs 可索引 57752 个块，
    #   孤儿 6128 个（9.2%，约 12.8MB）。
    #
    #   而 check_index --fix 【不回收它们】：那个「重建」只重建 FTS
    #   与对齐 vec_state，不碰 usearch。所以在此之前整个项目
    #   【没有任何入口】能回收这些孤儿 —— 只能眼看着它涨。
    #
    #   影响不只是空间：usearch 的图结构里多了无用的连接，
    #   会轻微影响召回质量（有孤立向量时 Recall@10 = 87.7%，
    #   清理后见 check_index 的读数）。
    #
    #   rebuild 要全量编码（约 6 万块 / 11 分钟），所以要显式调用，
    #   不该塞进 fix 那种「快速修复」路径里。
    if getattr(a, "rebuild", False):
        print("  ⚠ 清空重建：会全量重新编码（6 万块约 5~7 分钟）")
        n_cb = con.execute("SELECT COUNT(*) FROM content_block").fetchone()[0]
        vi = rc.VectorIndex(a.vec, dtype=a.dtype, rebuild=True)
        r = rc.index_chunks(con, vi, rebuild=True, verbose=True)
        print(f"  重建完成：库 {n_cb} 块 → 索引 {vi.size} 条"
              f"（回收孤儿 {max(0, n_cb - vi.size) if vi.size else '?'}）")
        con.close()
        return
    vi = rc.VectorIndex(a.vec, dtype=a.dtype)
    print(f"  向量后端 {vi.mode}  当前 {vi.size} 条  内存 {vi.memory_mb():.1f}MB")
    if vi.mode == "numpy":
        print("  [!] 未装 usearch，退到内存暴力扫描。")
        print("      小规模可用；到十万级请装：pip install usearch==2.9.2")
    r = rc.index_chunks(con, vi)
    print(f"  新增 {r['new']}，跳过 {r['skipped']}"
          f"{'，耗时 ' + str(r.get('elapsed')) + 's' if r.get('elapsed') else ''}")
    print(f"  索引总量 {vi.size}  内存 {vi.memory_mb():.1f}MB  → {a.vec}")
    con.close()


def _log_search(con, a, hits, mode, gran, t0, top_uid=None):
    """记录一次检索 —— 可观测性的接入点

    为什么失败要吞：观测不该成为主流程的失败点。
    「为了记日志把搜索搞挂」是观测的常见反模式。
    """
    try:
        from bili_digest.quality import obs
        import time as _t
        obs.log_query(
            con, getattr(a, "query", "") or "",
            mode=mode, granularity=gran, n_hits=len(hits),
            top_uid=top_uid, ms=(_t.time() - t0) * 1000.0,
            hits=hits,          # 连命中一起存 —— `kb.py pick N` 要按用户看到的第 N 条记
            filt={"since": getattr(a, "since", None),
                  "until": getattr(a, "until", None),
                  "uid": getattr(a, "uid", None),
                  "partitioned": getattr(a, "partitioned", False)})
    except Exception:
        pass

    # 使用频率信号：把本次命中涉及的 UP 主累加一次。
    #
    # ★ 这个函数（source_weight.bump_usage）早就写好了，注释还写着
    #   「第 6 层的使用频率信号」—— 但【全项目零调用点】，所以
    #   source_weight.usage_count 一直是 0（297 行全 0，扫描发现的）。
    #
    # 接在这里而不是 search 主流程：观测点已经吞异常，累加失败也不影响检索。
    # 它不进权重公式（公式是 0.40 基础 + 0.35 均分 + 0.25 留存率），只作统计展示。
    try:
        from bili_digest.quality import source_weight as _sw
        _uids = {h.get("item_uid") for h in hits if h.get("item_uid")}
        if _uids:
            _sw.bump_usage(con, list(_uids))
    except Exception:
        pass


def cmd_search(a):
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
    if seg_mode:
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
        tip = [f"有用就回一句：kb.py pick <编号>"]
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
    _log_search(con, a, hits, "hybrid", "block", _t0,
                top_uid=(hits[0].get("item_uid") if hits else None))
    for i, h in enumerate(hits, 1):
        print(f"  [{i}] {rc.fmt_hit(h)}")
        if getattr(a, "verbose", False) and h.get("coverage"):
            _note = h.get("coverage_note") or ""
            print(f"      覆盖 {h['coverage']}" + (f" · {_note}" if _note else ""))
        if a.show_source and h.get("title"):
            print(f"        ← 《{h['title'][:40]}》 {h.get('url') or ''}")
    con.close()


def cmd_graph(a):
    """知识图谱边（graph.py）—— 逻辑委托"""
    from bili_digest.graph import graph as gp
    con = db_of(a)
    con.row_factory = sqlite3.Row
    try:
        if a.build:
            vault = a.vault
            if vault is None:
                # 不递归扫家目录：KB_VAULT 环境变量优先，否则浅扫常见位置
                from bili_digest.paths import find_vault
                vault = find_vault()
                if vault is None:
                    print("  找不到 Obsidian vault（用 KB_VAULT 或 --vault 指定）——"
                          "只建「同UP/共享主题」两类边")
            print("  建边中…")
            print("  " + json.dumps(gp.build_all(vault), ensure_ascii=False))
            print("  " + json.dumps(gp.stats(con), ensure_ascii=False))
        elif a.expand:
            r = gp.expand(con, a.expand, hops=a.hops)
            print(f"  从 {a.expand} 扩展 {a.hops} 跳，发现 {r['discovered']} 个条目")
            for lv in r["levels"]:
                print(f"\n  ── 第 {lv['hop']} 跳 ──")
                for it in lv["items"][:8]:
                    print(f"    {it['score']:.3f}  [{it['tier'] or '?'}] "
                          f"{str(it['title'])[:46]}")
        else:
            print(json.dumps(gp.stats(con), ensure_ascii=False, indent=1))
    finally:
        con.close()


def cmd_health(a):
    """库健康总览（quality/health.py）

    为什么单列一个子命令：检查器此前分散在 check_index / doctor / kb_cov /
    lateon 四处，想知道整体状态得挨个跑再在脑子里拼 —— 而「拼起来」这一步
    没人做，某个维度坏几周也未必被发现。
    """
    from bili_digest.quality import health as _h
    rows = _h.snapshot(full=getattr(a, "full", False))
    for ln in _h.render(rows):
        print(ln)


def cmd_stats(a):
    con = db_of(a)
    s = cs.stats(con)
    for k in ("items", "blocks", "collections", "members", "tags"):
        print(f"  {k:<12} {s[k]}")
    for group in ("by_platform", "by_kind", "by_tier", "blocklist"):
        if s.get(group):
            print(f"  {group}:")
            for k, v in s[group].items():
                print(f"      {k:<14} {v}")
    # 不加载 335 MB 的 usearch 索引（实测要 1.79 秒）。
    # 条数取 vec_state（它与索引一一对应，check_index 报的也是这个数），
    # 大小取文件。真正要用索引时自然会加载，那时再付这个代价。
    from pathlib import Path as _Path
    _vp = _Path(a.vec)
    try:
        _n_vec = con.execute("SELECT COUNT(*) FROM vec_state").fetchone()[0]
    except Exception:
        _n_vec = 0
    _mb = _vp.stat().st_size / 1e6 if _vp.exists() else 0.0
    print(f"  向量索引     {_n_vec} 条  {_mb:.1f}MB（文件）")

    # 索引一致性：数据变更不会自动触发重建，静默不一致比报错危险
    # （实际发生过：seg_boundary 重建 393 条 subtitle_seg 后没入索引，
    #   分区检索的 seg 分区其实是空的，而没有任何地方提示）
    # 索引一致性检查默认不跑：实测 check() 要 4.1 秒（cProfile 显示
    # info_len 147482 次调用 1.4 秒、block_hash 144253 次 0.65 秒、fetchall 0.4 秒），
    # 而 stats 只想看数字。深度检查请直接用 python quality/check_index.py。
    if getattr(a, "check", False):
        try:
            from bili_digest.quality import check_index as ci
            r = ci.check(verbose=False)
            if r["consistent"]:
                print(f"  索引一致性   ✓")
            else:
                kinds = ", ".join(f"{k}缺{v}" for k, v in r["missing_by_kind"].items())
                print(f"  索引一致性   ✗ 缺 {r['missing']} 条（{kinds}）"
                      f"  孤立 {r['orphan']}  过期 {r['stale']}")
                print(f"               跑 `python build_kb_index.py` 重建"
                      f"（或 `python check_index.py --fix`）")
        except Exception as e:
            print(f"  索引一致性   检查失败: {type(e).__name__}: {str(e)[:50]}")
    con.close()


def cmd_adapter(a):
    from bili_digest.adapters import adapters
    print("  已注册平台：")
    for name in adapters.ADAPTERS:
        try:
            adapters.get_adapter(name)
            state = "可用"
        except NotImplementedError:
            state = "占位（接口已定）"
        except Exception:
            state = "需要凭证"
        print(f"    {name:<10} {state}")


def cmd_discover(a):
    """搜索视频并采纳进知识库（discover.py）—— 逻辑委托"""
    from bili_digest.ingest import discover as dp
    con = db_of(a)
    con.row_factory = sqlite3.Row
    try:
        dp.run(a, con)
    finally:
        con.close()


def cmd_refine(a):
    """提炼流水线：cache → knowledge（refine.py，参数单一来源）"""
    from bili_digest.ingest import refine as rf
    st = rf.run(a)
    print(f"\n  {json.dumps(st, ensure_ascii=False)}")


def cmd_derive(a):
    """LLM 提炼：摘要/要点/观众视角/主题/洞察（extract.py）"""
    from bili_digest.distill import extract as ex
    con = db_of(a)

    # 建素材指纹基线（不调 LLM）—— 增量机制的前提
    if getattr(a, "baseline", False):
        ex.set_baseline(con)
        con.close()
        return

    # 增量提炼：素材增长后只看新增部分（弹幕评论变多的场景）
    if getattr(a, "incremental", False):
        uids = ([a.uid] if a.uid else
                [r["item_uid"] for r in con.execute(
                    "SELECT item_uid FROM derived WHERE kind='summary' "
                    "ORDER BY created_at DESC LIMIT ?", (a.limit or 100,))])
        need, done = [], 0
        for uid in uids:
            chk = ex.needs_incremental(con, uid)
            if chk["needed"]:
                need.append((uid, chk))
        print(f"  检查 {len(uids)} 条，需要增量 {len(need)} 条")
        for uid, chk in need:
            print(f"\n  增量 {uid}\n    原因：{chk['reason']}")
            r = ex.extract_incremental(con, uid)
            if r:
                done += 1
        print(f"\n  完成 {done}/{len(need)}")
        if done:
            _auto_index(con)
        con.close()
        return

    if a.show:
        d = ex.get_derived(con, a.show)
        if not d:
            print("  无提炼结果")
        for k, v in d.items():
            print(f"\n  [{k}]\n    {json.dumps(v, ensure_ascii=False)[:400]}")
    elif a.uid:
        print(f"  提炼 {a.uid}")
        r = ex.extract_item(con, a.uid, force=a.force)
        if r:
            print(f"    摘要: {str(r.get('summary'))[:90]}")
            print(f"    要点 {len(r.get('key_points') or [])} 条 / "
                  f"观众视角 {len(r.get('audience') or [])} 条 / "
                  f"洞察 {len(r.get('insights') or [])} 条")
            _auto_index(con)
    else:
        r = ex.extract_many(con, limit=a.limit, tier=a.tier, force=a.force)
        print(f"\n  完成 {r['ok']}/{r['total']}，失败 {r['fail']}")
        if r.get("ok"):
            _auto_index(con)
    con.close()


def _auto_index(con, verbose: bool = True) -> bool:
    """提炼后自动增量索引 —— 让「提炼完就能搜到」成为默认行为

    为什么需要（实测反复踩）：
      派生物（summary/key_points/insights）要进 content_block 才能检索，
      而进了 content_block 还得进向量/FTS 索引才真正可搜。
      这个链条此前每步都要手动跑，实测忘了 4 次 ——
      「提炼了但搜不到」不是能力缺失，是链条没闭合。

      增量索引很快（实测新增 3 条 0.3 秒），所以可以直接做，不必让人记。

    返回是否真的索引了（已同步则跳过，不重复编码）。
    """
    try:
        from bili_digest.retrieve import rag_core as rc
        from bili_digest.paths import VEC
        n_blocks = con.execute("SELECT COUNT(*) FROM content_block").fetchone()[0]
        keys = rc.load_index_keys(VEC)
        if keys is not None and len(keys) >= n_blocks:
            return False                      # 已同步
    except Exception:
        pass
    try:
        from bili_digest.tools import build_kb_index as bi
        r = bi.build_vec(con, verbose=False, rebuild=False)
        if verbose:
            print(f"  ✓ 已增量索引 {r.get('indexed', 0)} 条 —— 新提炼的内容现在可检索")
        return True
    except Exception as e:
        if verbose:
            print(f"  [!] 自动索引失败，请手动跑 build_kb_index.py"
                  f"（{type(e).__name__}: {str(e)[:50]}）")
        return False


def cmd_blocksuggest(a):
    """屏蔽增强（block_plus.py）—— 逻辑与参数都委托，本函数只负责建连接"""
    from bili_digest.distill import block_plus as bp
    con = db_of(a)
    con.row_factory = sqlite3.Row
    try:
        bp.run(a, con)
    finally:
        con.close()


def cmd_synth(a):
    """反刍合成（synthesize.py）—— 逻辑委托，本函数只负责建连接"""
    from bili_digest.distill import synthesize as sy
    con = db_of(a)
    con.row_factory = sqlite3.Row
    try:
        sy.run(a, con)
    finally:
        con.close()


def cmd_expand(a):
    """展开一个块的上下文（expand.py）—— 粗索引定位后回到细证据

    渲染走 expand.render —— 与 `python retrieve/expand.py` 共用一份实现，
    避免同一功能在两处各写一遍（那边曾经正常、这边遇 note 就 return，
    于是 kb.py expand 从不显示上下文）。
    """
    from bili_digest.retrieve import expand as _expand
    con = db_of(a)
    try:
        for line in _expand.render(_expand.around(con, a.block_id, a.n)):
            print(line)
    finally:
        con.close()


def cmd_browse(a):
    """按主题浏览（browse.py）—— 匹配「收藏」这个动作的组织轴"""
    from bili_digest.retrieve import browse as _b
    con = db_of(a)
    try:
        if not a.topic:
            ts = _b.topics(con, a.limit)
            print("  共 %d 个主题（按条目数降序）" % len(ts))
            print()
            for t in ts:
                print("    %-24s %3d 条" % (str(t["topic"])[:24], t["n"]))
            print()
            print("  看某个主题：kb.py browse --topic <名字>")
            return
        its = _b.items_of(con, a.topic, a.limit)
        if not its:
            cand = _b.find(con, a.topic)
            if not cand:
                print("  没有匹配的主题：%s" % a.topic)
                return
            print("  「%s」没有精确匹配，相近的主题：" % a.topic)
            for c in cand:
                print("    %-24s %3d 条" % (str(c["topic"])[:24], c["n"] or 0))
            return
        print("  主题「%s」下 %d 条" % (a.topic, len(its)))
        print()
        import time as _t
        for it in its:
            d = _t.strftime("%Y-%m", _t.localtime(it["saved_at"])) if it["saved_at"] else "?"
            print("    %s  %-14s %s" % (d, it["uid"].split(":")[-1], it["title"][:48]))
    finally:
        con.close()

def cmd_weekly(a):
    """每周简报（weekly.py）—— 把「该看什么」主动送到眼前"""

    from bili_digest.distill import weekly as _w
    con = db_of(a)
    try:
        d = _w.build(con)
        c, s = d[chr(34)+chr(34)+chr(34) if False else 'cold'], d['shells']
        print('  ── 每周简报 ─────────────────────────────')
        print()
        print('  从没被查过   %d / %d 条' % (c['total'], c['items']))
        print('  （有检索记录的只有 %d 条）' % c['touched'])
        for b in c['sample'][:a.top]:
            print('    %4d 天  %-14s %s' % (b['days'], b['uid'].split(':')[-1], b['title'][:44]))
        print()
        print('  空  壳       %d 条（收藏了但没内容）' % s['total'])
        for b in s['sample'][:3]:
            print('    %4d 分  %-14s %s' % ((b['duration_sec'] or 0) // 60, b['uid'].split(':')[-1], b['title'][:44]))
        print()
        ps = _w.proposals(d)
        if ps:
            print('  这周可以做')
            for i, x in enumerate(ps, 1):
                print('    %d. %s' % (i, x))
    finally:
        con.close()


def cmd_quiz(a):
    """从库里出题（quiz.py）—— 主动回忆，治「看了就忘」"""
    from bili_digest.distill import quiz as _quiz
    con = db_of(a)
    try:
        qs = _quiz.make_quiz(con, a.n, a.seed, a.recent)
        if not qs:
            print("  没有可出题的条目（需要 derived.topics）")
            return
        print("  共 %d 题。先自己想，再揭晓。" % len(qs))
        print()
        for i, q in enumerate(qs, 1):
            print("  ── 第 %d 题 ─────────────────────────────" % i)
            print("  主题词: %s" % " / ".join(q["topics"]))
            if not a.no_wait:
                try:
                    input("  想好了按回车揭晓…")
                except EOFError:
                    pass
            print()
            print("  摘要: %s" % q["answer_summary"][:300])
            print("  出处: %s《%s》" % (q["uid"].split(":")[-1], q["title"][:40]))
            print()
    finally:
        con.close()


def cmd_lateon(a):
    """晚交互重排缓存：构建 / 查看状态

    只在被显式调用时才构建 —— 模型 1.25 GB，不能让它成为「默认要下」的东西。
    构建后 retrieve 的 item 粒度会自动用它（见 retrieve/lateon.py）。
    """
    from bili_digest.retrieve import lateon as lo
    con = db_of(a)
    try:
        if getattr(a, "build", False):
            r = lo.build(con, force=getattr(a, "force", False))
            if r.get("built"):
                print("  ✓ 已构建：%d 条 · %.1f 秒 · %.1f MB" % (
                    r["items"], r["seconds"], r["mb"]))
            else:
                print("  · 缓存已是最新（%s）" % r.get("reason", ""))
            return 0
        ok = lo.available(con)
        print("  缓存：%s" % (paths.LATEON_CACHE if paths.LATEON_CACHE.is_file() else "（无）"))
        print("  状态：%s" % ("可用（指纹匹配）" if ok else "不可用（未构建或已过期）"))
        if not ok:
            print("  构建：python kb.py lateon --build")
        return 0
    finally:
        con.close()


def cmd_rot(a):
    """知识腐烂检查（rot.py）—— 哪些结论该用新资料复核"""
    from bili_digest.distill import rot as _rot
    con = db_of(a)
    try:
        rows = _rot.stale_conclusions(con, a.days, a.min_newer)
        if not rows:
            print("  没有需要复核的结论（%d 天内、同主题新资料 >= %d 条）"
                  % (a.days, a.min_newer))
            return
        print("  该复核的 %d 条：" % len(rows))
        for r in rows[:20]:
            print()
            print("  %s  《%s》" % (r["uid"].split(":")[-1], r["title"]))
            print("    之后有 %d 条同主题新资料 · 主题 %s"
                  % (r["newer"], " / ".join(r["topics"])))
            print("    结论: %s" % r["conclusion"])
    finally:
        con.close()


def cmd_highlights(a):
    """高能时刻（highlights.py）—— 用弹幕密度找哪段值得看"""
    from bili_digest.distill import highlights as hl
    from bili_digest.paths import bili_uid
    con = db_of(a)
    try:
        uid = a.uid if ":" in a.uid else bili_uid(a.uid)
        w = hl.worthwhile(con, uid, a.bucket)
        if "shape" not in w:
            print("  %s" % w.get("note", "没有弹幕数据"))
            return
        print("  %s · %d 条弹幕 · 时长 %ds" % (
            uid.split(":")[-1], w["total"], w["duration_sec"]))
        print("  形状: %s · 峰值在第 %d 分钟（%d 条 vs 中位 %d，比值 %.1f）" % (
            w["shape"], w["peak_at_min"], w["peak_n"], w["median_n"], w["ratio"]))
        print("  注: %s" % w["note"])
        print()
        KIND_CN = {"debate": "在争论", "hype": "在叫好",
                   "mixed": "有争论也叫好", "neutral": "讨论"}
        for m in hl.moments(con, uid, top=a.top, bucket_sec=a.bucket):
            print("  [%02d:%02d] %d 条 · %s（争论词 %d · 叫好词 %d）" % (
                m["min"], m["sec"], m["n"],
                KIND_CN.get(m.get("kind"), "?"), m.get("debate", 0), m.get("hype", 0)))
            for s in m.get("samples", [])[:4]:
                print("      %s" % str(s)[:56])
    finally:
        con.close()


def cmd_popularity(a):
    """热度（popularity.py）—— 用播放/点赞/弹幕数排序

    两种形态，用途不同：
      不给 uid  在【全库】里排前 --top 条 —— 独立提问「家底里哪些值得看」
      给了 uid  在【这几个】里排          —— 跟着搜索结果、或几个候选比一比
    """
    from bili_digest.retrieve import popularity as pop
    from bili_digest.paths import bili_uid
    con = db_of(a)
    try:
        if not a.uids:
            rows = pop.top(con, by=a.by, n=a.top)
            total = con.execute("SELECT COUNT(*) FROM item").fetchone()[0]
            print("  全库按 %s 排前 %d 条（库内共 %d 条）" % (a.by, len(rows), total))
            if a.by in ("like", "reply"):
                n_have = sum(1 for r in con.execute("SELECT extras FROM item")
                             if pop._parse_extras(r[0]).get(a.by) is not None)
                print("  注：%s 只有 %d 条有数据，其余缺值排在最后（缺值不等于 0）"
                      % (a.by, n_have))
            print()
            for r in rows:
                print("  %-14s 播放=%-10s 点赞=%-8s 弹幕=%-8s  %s" % (
                    r["uid"].split(":")[-1], r.get("play"), r.get("like"),
                    r.get("danmaku"), (r.get("title") or "")[:38]))
            return
        uids = [u if ":" in u else bili_uid(u) for u in a.uids]
        for u, v in pop.rank(con, uids, by=a.by):
            s = pop.stats_of(con, u)
            print("  %-22s %s=%-10s 播放=%-9s 点赞=%-7s 弹幕=%-7s" % (
                u.split(":")[-1], a.by, v, s.get("play"), s.get("like"),
                s.get("danmaku")))
    finally:
        con.close()


def cmd_trends(a):
    """时间维度（trends.py）—— 热点 / UP 主时间线 / 沉寂 / 首发

    为什么单列一个子命令：这四类问题的形态都是「看一批 + 按时间排」，
    而 search 的形态是「找一条」。硬塞进 search 会让它既不像检索也不像统计。
    """
    from bili_digest.distill import trends as tr
    con = db_of(a)
    con.row_factory = sqlite3.Row
    try:
        if getattr(a, "hot", None):
            rows = tr.trends(con, days=a.hot, min_items=a.min_items, verbose=True)
            for t in rows:
                print("    %-24s %2d 条 · %d 个 UP · %s ~ %s" % (
                    t["topic"][:24], t["n_items"], t["n_authors"],
                    t["earliest"], t["latest"]))
            if not rows:
                print("    （这个时间窗内没有达到 %d 条的话题）" % a.min_items)
        elif getattr(a, "author", None):
            r = tr.author_timeline(con, a.author, a.since, a.until, verbose=True)
            if not r["n"]:
                print("    %s" % r.get("note"))
            for it in r["items"][:a.limit if hasattr(a, "limit") else 30]:
                print("    %s  %s" % (it["date"], str(it["title"])[:56]))
            if r["n"] > 30:
                print("    …还有 %d 条（用 --limit 调整）" % (r["n"] - 30))
        elif getattr(a, "dormant", None):
            rows = tr.dormant_topics(con, quiet_days=a.dormant)
            print("  近 %d 天没再被提到的主题：" % a.dormant)
            for t in rows:
                print("    %-26s 共 %2d 条 · 近 %d 天 0 条" % (
                    t["topic"][:26], t["total"], a.dormant))
            if not rows:
                print("    （没有沉寂的话题）")
        elif getattr(a, "first", None):
            rows = tr.first_mention(con, a.first)
            print("  最早提到「%s」的条目：" % a.first)
            for it in rows:
                print("    %s  %-42s UP:%s" % (
                    it["date"], str(it["title"])[:42], str(it["author"])[:14]))
        else:
            print("  用法：--hot N / --author 名字 / --dormant N / --first 关键词")
    finally:
        con.close()


def cmd_weights(a):
    """源权重（source_weight.py）—— 逻辑委托"""
    from bili_digest.quality import source_weight as sw
    con = db_of(a)
    con.row_factory = sqlite3.Row
    try:
        sw.run(a, con)
    finally:
        con.close()


def cmd_annotate(a):
    """我的思考（annotate.py）—— 逻辑委托"""
    from bili_digest.distill import annotate as an
    con = db_of(a)
    con.row_factory = sqlite3.Row
    try:
        an.run(a, con)
    finally:
        con.close()


def main():
    ap = argparse.ArgumentParser(
        prog="kb", description="B站知识库（通用 schema，可扩展多平台）",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--vec", default=DEFAULT_VEC)
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="建库").set_defaults(fn=cmd_init)

    p = sub.add_parser("question", help="待验证问题的池子（由 synth --questions 产出）")
    p.add_argument("--resolve", type=int, help="标记某问题已解决")
    p.add_argument("--drop", type=int, help="放弃某问题")
    p.add_argument("-v", "--verbose", action="store_true", help="显示「为什么答不了」")
    p.set_defaults(fn=cmd_question)

    p = sub.add_parser("pick", help="记一次「采纳」—— 检索后哪条真的有用（唯一的真实反馈）")
    p.add_argument("rank", nargs="?", type=int, help="第几条（对最近一次 search）")
    p.add_argument("--uid", help="直接指定条目，跳过排名")
    p.add_argument("--note", help="为什么有用（可选）")
    p.add_argument("--list", action="store_true", help="看已采纳记录与排名分布")
    p.set_defaults(fn=cmd_pick)

    p = sub.add_parser("mark", help="给条目打/去「重要」标记（影响评分 0.20 的维度）")
    p.add_argument("uid", help="条目 id，如 BVxxxxxxxxxx 或 bilibili:BVxxxxxxxxxx")
    p.add_argument("--name", default="important", help="标记名（important/manual/star）")
    p.add_argument("--off", action="store_true", help="取消标记")
    p.set_defaults(fn=cmd_mark)

    p = sub.add_parser("fetch", help="采集条目（联网）")
    p.add_argument("ids", nargs="+",
                   help="BV 号或 bilibili:BVxxx 两种写法都行")
    p.add_argument("--platform", default="bilibili")
    p.add_argument("--meta-only", action="store_true", help="只取元数据不抓内容")
    p.set_defaults(fn=cmd_fetch)

    p = sub.add_parser("import", help="导入已抓取的 raw.sqlite")
    p.add_argument("--digest", required=True, help="bili-digest-out 目录或某个视频目录")
    p.set_defaults(fn=cmd_import)

    p = sub.add_parser("block", help="屏蔽库")
    p.add_argument("action", choices=["add", "rm", "list"])
    p.add_argument("--kind", choices=BLOCK_KINDS)
    p.add_argument("--value")
    p.add_argument("--label", help="人类可读名称，如 UP 名")
    p.add_argument("--reason")
    p.set_defaults(fn=cmd_block)

    # 参数复用 block_plus 的定义，避免两边漂移
    from bili_digest.distill import block_plus as _bp
    p = sub.add_parser("blocksuggest", help="屏蔽增强：推断/拉黑/采纳")
    _bp.add_cli_args(p, with_db=False)
    p.set_defaults(fn=cmd_blocksuggest)

    # 以下参数定义均复用各模块的 add_cli_args，避免 kb.py 与独立入口漂移
    from bili_digest.ingest import discover as _disc
    p = sub.add_parser("discover", help="搜索视频并采纳进知识库")
    _disc.add_cli_args(p, with_db=False)
    p.set_defaults(fn=cmd_discover)

    p = sub.add_parser("refine", help="提炼流水线：cache → knowledge")
    from bili_digest.ingest import refine as _rf
    _rf.add_cli_args(p)          # 参数定义与 refine.py 共用，避免两处漂移
    p.set_defaults(fn=cmd_refine)

    p = sub.add_parser("derive", help="LLM 提炼：摘要/要点/观众视角/主题/洞察/五维打分")
    p.add_argument("--uid", help="单个条目")
    p.add_argument("--tier", help="按分级批量，如 knowledge / cache")
    p.add_argument("--limit", type=int, default=5)
    p.add_argument("--force", action="store_true", help="已存在也重跑")
    p.add_argument("--show", metavar="UID", help="查看提炼结果")
    p.add_argument("--incremental", action="store_true",
                   help="增量提炼：素材增长后（弹幕评论变多）只提新增部分，"
                        "不覆盖首次成果")
    p.add_argument("--baseline", action="store_true",
                   help="给已有提炼的条目建素材指纹基线（不调 LLM）")
    p.set_defaults(fn=cmd_derive)

    from bili_digest.distill import synthesize as _syn
    p = sub.add_parser("synth", help="反刍合成：综述/矛盾点/待验证问题/行动项")
    _syn.add_cli_args(p, with_db=False)
    p.set_defaults(fn=cmd_synth)

    from bili_digest.quality import source_weight as _sw
    p = sub.add_parser("highlights",
                       help="高能时刻：用弹幕密度找「哪段值得看」，并判别是叫好还是争论")
    p.add_argument("uid", help="条目 uid 或 BV 号")
    p.add_argument("--top", type=int, default=5)
    p.add_argument("--bucket", type=int, default=60,
                   help="分桶秒数（长视频 60、短视频 10）")
    p.set_defaults(fn=cmd_highlights)

    p = sub.add_parser("popularity",
                       help="热度：用库里的播放/点赞/弹幕数排序（这些字段一直在，只是没过）")
    p.add_argument("uids", nargs="*", help="条目 uid 或 BV 号；不给则排全库")
    p.add_argument("--by", default="play", choices=["play", "like", "reply", "danmaku"])
    p.add_argument("--top", type=int, default=20, help="不给 uid 时取前多少条")
    p.set_defaults(fn=cmd_popularity)

    p = sub.add_parser("expand", help="展开一个块的上下文（粗索引→细证据）")
    p.add_argument("block_id", type=int, help="content_block.id（见 search --show-id）")
    p.add_argument("--n", type=int, default=2, help="前后各取几块（默认 2）")
    p.set_defaults(fn=cmd_expand)
    p = sub.add_parser("browse", help="按主题浏览：匹配「收藏」的组织轴，而非提问")
    p.add_argument("--topic", default=None, help="主题名（可模糊）")
    p.add_argument("--limit", type=int, default=40, help="列几条（默认 40）")
    p.set_defaults(fn=cmd_browse)
    p = sub.add_parser("weekly", help="每周简报：从没被查过的 / 空壳 / 这周做什么")
    p.add_argument("--top", type=int, default=8, help="每节列几条（默认 8）")
    p.set_defaults(fn=cmd_weekly)
    p = sub.add_parser("quiz", help="从库里出题：主动回忆，治「看了就忘」")
    p.add_argument("--n", type=int, default=5, help="出几题（默认 5）")
    p.add_argument("--seed", type=int, default=None, help="随机种子（复现同一批题）")
    p.add_argument("--recent", type=int, default=None, help="只从近 N 天的条目出题")
    p.add_argument("--no-wait", action="store_true", help="不逐题停顿，一次全打出来")
    p.set_defaults(fn=cmd_quiz)
    p = sub.add_parser("rot", help="知识腐烂检查：哪些结论该用新资料复核")
    p.add_argument("--days", type=int, default=90,
                   help="结论多久没复核算该看了（默认 90 天）")
    p.add_argument("--min-newer", type=int, default=2,
                   help="之后至少有几条同主题新资料才提示（默认 2）")
    p.set_defaults(fn=cmd_rot)
    p = sub.add_parser("trends", help="时间维度：热点 / UP 主时间线 / 沉寂 / 首发")
    p.add_argument("--hot", type=int, metavar="DAYS",
                   help="近 N 天的热点（被多个条目、多个 UP 讲的主题）")
    p.add_argument("--author", help="某 UP 的视频时间线")
    p.add_argument("--since", help="起始日期 YYYY-MM-DD（配合 --author）")
    p.add_argument("--until", help="截止日期 YYYY-MM-DD（配合 --author）")
    p.add_argument("--dormant", type=int, metavar="DAYS",
                   help="沉寂话题：以前讲得多、近 N 天没人提")
    p.add_argument("--first", help="谁最早讲了某关键词")
    p.add_argument("--min-items", type=int, default=2, help="热点最少被几条讲过")
    p.add_argument("--limit", type=int, default=30)
    p.set_defaults(fn=cmd_trends)

    p = sub.add_parser("weights", help="源权重：反馈淘汰")
    _sw.add_cli_args(p, with_db=False)
    p.set_defaults(fn=cmd_weights)

    from bili_digest.distill import annotate as _an
    p = sub.add_parser("annotate", help="我的思考：批注双向同步")
    _an.add_cli_args(p, with_db=False)
    p.set_defaults(fn=cmd_annotate)

    p = sub.add_parser("retier", help="重新分级")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--expire", action="store_true", help="同时处理 TTL 与容量")
    p.set_defaults(fn=cmd_retier)

    p = sub.add_parser("note", help="输出 Obsidian 笔记")
    p.add_argument("--vault")
    p.add_argument("--subdir", default="B站")
    p.add_argument("--uid", action="append")
    p.add_argument("--all", action="store_true", help="输出所有 knowledge/raw 条目")
    p.add_argument("--tier", default=None,
                   help="指定档位（逗号分隔），如 knowledge,raw,cache,discarded")
    p.add_argument("--all-tiers", action="store_true",
                   help="导出所有档位（含 cache 与 discarded）")
    p.add_argument("--list", action="store_true", help="只列出待输出条目")
    p.add_argument("--limit", type=int, default=30)
    p.set_defaults(fn=cmd_note)

    p = sub.add_parser("index", help="建/更新向量索引")
    p.add_argument("--dtype", default="f16", choices=["f32", "f16", "i8"])
    p.add_argument("--rebuild", action="store_true",
                   help="清空重建（回收孤儿向量；全量编码，6 万块约 5~7 分钟）")
    p.set_defaults(fn=cmd_index)

    p = sub.add_parser("search", help="混合检索")
    p.add_argument("query")
    p.add_argument("-v", "--verbose", action="store_true",
                   help="显示每条结果的覆盖等级（这个条目读到了多少）")
    p.add_argument("--top-k", type=int, default=rc.DEFAULT_TOP_K)
    p.add_argument("--auto-k", action="store_true", help="按问题复杂度自适应 top-k")
    p.add_argument("--uid", help="限定单个条目")
    p.add_argument("--kinds", help="限定内容块类型，逗号分隔")
    p.add_argument("--content-only", action="store_true",
                   help="同 --audience exclude（只返回内容本身，不混评论与弹幕）")
    p.add_argument("--audience", choices=["include", "exclude"],
                   help="观众反应（评论/弹幕）：include 纳入、exclude 排除。"
                        "不给则各粒度按原默认（block 含、item 排除）")
    p.add_argument("--since", help="起始时间：7d / 30d / last_week / 2026-01-01")
    p.add_argument("--until", help="结束时间，省略表示到现在")
    p.add_argument("--time-field", default="saved_at",
                   choices=["saved_at", "published_at"])
    # 形式线索（时长 / 块数）—— 用户会这么问：「那个很长的教程」
    # 「那个弹幕特别多的视频」。数据一直在 item.duration_sec 里，只是缺入口。
    p.add_argument("--min-duration", type=int, metavar="秒", help="最短时长")
    p.add_argument("--max-duration", type=int, metavar="秒", help="最长时长")
    p.add_argument("--min-blocks", type=int, help="内容块数下限（弹幕/评论多 = 块多）")
    p.add_argument("--max-blocks", type=int, help="内容块数上限")
    p.add_argument("--recency", type=float, default=0.0,
                   help="0~1 的近期加权强度，0 不启用")
    p.add_argument("--no-rerank", action="store_true")
    p.add_argument("--deep", action="store_true",
                   help="深查：把口语查询译成术语化表达再审一次（每查询多一次 LLM 调用，"
                        "实测 R@10 +23pt；默认关）")
    p.add_argument("--partitioned", action="store_true",
                   help="分区检索：按块间独立度分组（段落/短句/字幕行），"
                        "各自归一化后融合。推荐用于话题型查询")
    p.add_argument("--granularity", "-g", default="block",
                   choices=["block", "seg", "item", "topic"],
                   help="结果粒度：block=哪句话（默认）/ item=哪个视频（自动聚合+附摘要）"
                        "/ topic=按主题归组")
    p.add_argument("--fast", action="store_true",
                   help="纯全文检索：不加载嵌入模型（约 2.2 秒 → 0.2 秒），"
                        "代价是单路检索（R@10 98.7%% → 95.3%%）。适合只想快速定位的场景")
    p.add_argument("--rerank", action="store_true",
                   help="启用晚交互重排：top-1 81.5%%->97%%，但冷启动多约 5 秒"
                        "（要加载 1.25GB 模型；MCP 服务端默认开启，CLI 默认关闭）")
    p.add_argument("--show-source", action="store_true", help="显示来源视频")
    p.set_defaults(fn=cmd_search)

    p = sub.add_parser("lateon", help="晚交互重排缓存（构建/状态）")
    p.add_argument("--build", action="store_true", help="构建缓存（需下载 1.25GB 模型）")
    p.add_argument("--force", action="store_true", help="强制重建")
    p.set_defaults(fn=cmd_lateon)

    p = sub.add_parser("graph", help="知识图谱边（图扩展）")
    p.add_argument("--build", action="store_true", help="建边")
    p.add_argument("--vault", help="Obsidian vault 路径（读双链）")
    p.add_argument("--subdir", default="B站")
    p.add_argument("--expand", metavar="UID", help="从条目做多跳扩展")
    p.add_argument("--hops", type=int, default=2)
    p.add_argument("--stats", action="store_true")
    p.set_defaults(fn=cmd_graph)

    p = sub.add_parser("stats", help="统计")
    p.add_argument("--check", action="store_true",
                   help="跑完整的索引一致性检查（多 4 秒；深度检查用 python -m bili_digest.quality.check_index）")
    p.set_defaults(fn=cmd_stats)

    p = sub.add_parser("health", help="库健康总览：一致性 / 新鲜度 / 覆盖 / 失败记录")
    p.add_argument("--full", action="store_true", help="加依赖自检与登录态（会出网）")
    p.set_defaults(fn=cmd_health)
    sub.add_parser("adapter", help="列出平台适配器").set_defaults(fn=cmd_adapter)

    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
