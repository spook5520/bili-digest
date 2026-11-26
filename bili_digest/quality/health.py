#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""health —— 一个入口回答「这个库现在健康吗」

为什么需要
    检查器此前分散在五处：check_index（索引一致性）、doctor（依赖与凭据）、
    kb_cov（覆盖分级）、lateon（重排缓存）、audit（端到端探针）。想知道库的
    整体状态，得挨个跑一遍再把结果在脑子里拼起来 —— 而「拼起来」这一步没人做，
    于是某个维度坏了两周也未必被发现（实测过一次：kw_block_total 只有读没有写，
    基线停在旧值，refresh 每次都走重建路径，谁都没注意）。

    Domino 那篇生产 RAG 的复盘里有一句说到点上：系统在生产里退化，原因多半
    与架构无关，是运营性的 —— 陈旧向量、缺访问控制。本项目是本地单人，没有
    访问控制问题，但「陈旧」这一族齐全：陈旧向量、陈旧关键词基线、陈旧重排缓存。

判据
    只看**能自动判定真假**的东西。不做「质量打分」这种模糊评价，每个维度
    要么一致/要么不一致，要么新鲜/要么过期。

    ★ 不跑 LLM、不加载模型 —— health 要能在改完代码后随手跑。
      --full 才加依赖自检与 LLM 连通（会出网）。

用法
    python -m bili_digest.quality.health          # 快速（默认）
    python -m bili_digest.quality.health --full   # 加依赖与 LLM 连通
    python -m bili_digest health                  # 同 CLI 子命令

退出码：0 = 全绿；1 = 有 WARN；2 = 有 FAIL（可作 CI 门禁）。
"""

import sqlite3
import sys

from bili_digest import paths
from bili_digest.paths import DB, VEC
from bili_digest.schema.core_schema import STATUS_REPAIRED, status_in

# 「已修好」的状态子集（成功，或明确判定不必再试），由 core_schema 统一维护。
# 不在各处写死 ('ok','skip') —— 它原先在本文件出现两次、mark_gone.py 一次，
# 改口径时要同时改三处，漏一处就静默不一致，而三处都不会报错。
_SA = status_in(STATUS_REPAIRED)


def _q(con, sql, args=()) -> object:
    try:
        return con.execute(sql, args).fetchone()[0]
    except sqlite3.OperationalError:
        return None


def shell_stats(con) -> dict:
    """空壳归因：没有内容块的条目，分别是「从未尝试」还是「试过失败」

    纯 SQL，不碰 LLM 与索引。health 的一行与 harvest 的建议都从这里取数，
    避免同一事实两处实现（此前 harness 自己数 total/empty，health 也数一遍）。
    """
    total = con.execute("SELECT COUNT(*) FROM item").fetchone()[0] or 0
    empty = [r[0] for r in con.execute(
        "SELECT uid FROM item WHERE uid NOT IN "
        "(SELECT DISTINCT item_uid FROM content_block)")]
    tried = {r[0] for r in con.execute(
        "SELECT DISTINCT scope FROM job_log WHERE scope LIKE 'bilibili:%'")}
    oked = {r[0] for r in con.execute(
        "SELECT DISTINCT scope FROM job_log WHERE scope LIKE 'bilibili:%' AND status='ok'")}
    never = [u for u in empty if u not in tried]
    failed = [u for u in empty if u in tried and u not in oked]
    other = len(empty) - len(never) - len(failed)

    # ★ 把「从未尝试」按收藏年龄拆两档 —— 这一刀是今晚最该切的一刀。
    #
    #   实测（2026-11-02，983 条收藏）：触达率随收藏年龄断崖下跌
    #     <90 天   31.8%（22 条）
    #     90-365 天  9.6%（508 条）
    #     >1 年     2.1%（291 条）
    #   而「从未尝试」的那批 100% 落在最老的两档（<90 天 0 条）。
    #   把它们混在一个数字里，health 每天报「还有 283 条没抓」，
    #   制造的是【慢性压力】，不是【行动指引】—— 那正是 collector's fallacy 的形状。
    #
    #   所以：
    #     stale_never  >365 天且从未尝试 → 单列「历史沉积」，不作判据、不催动作
    #     recent_never ≤365 天且从未尝试 → 这才是真待办（有 31.8%/9.6% 的触达概率支撑）
    #   只有当某人某天真的搜到它们（触达）时，才按需抓那一条。
    from bili_digest.retrieve.temporal import now_sec as _now
    _cut = _now() - 365 * 86400
    _saved = {}
    try:
        _saved = {r[0]: r[1] for r in con.execute(
            "SELECT uid, saved_at FROM item WHERE saved_at IS NOT NULL")}
    except sqlite3.OperationalError:
        pass          # 老库/测试库没有 saved_at 列 → 全部按「年龄未知」归入待办（保守）
    stale_never = [u for u in never if (_saved.get(u) or 0) and _saved[u] < _cut]
    recent_never = [u for u in never if u not in set(stale_never)]

    pct = (100.0 * len(empty) / total) if total else 0.0
    note = "待办 %d（≤1年未尝试）· 历史沉积 %d（>1年未尝试）· 尝试失败 %d" % (
        len(recent_never), len(stale_never), len(failed))
    if other:
        note += " · 其它 %d" % other
    # 动作词必须写进 detail，否则这条永远推不出去。
    #
    # 2026-11-27 实测：9 项检查里只推 2 项（字幕串数据、主题具体度），而这一项
    # 「待办 1458」是唯一「做了有回报」的——≤1 年且从未尝试，触达率 31.8%/9.6%——
    # 却因为数字写在 value 里被静默。actionable() 只看 title + detail，
    # 而 detail 原来只有数字，一个动作词都没有。
    #
    # 含义相反的照抄最糟：这里不是「有人做错了什么」，是「排队就有」。
    if recent_never:
        note += " · 要重抓才有的读（受风控约束，一晚几十条）"
    return {"total": total, "empty": len(empty), "never": len(never),
            "recent_never": len(recent_never), "stale_never": len(stale_never),
            "failed": len(failed), "other": other, "pct": pct, "note": note}


_ELAPSED: dict = {}


def snapshot(full: bool = False) -> dict:
    """采集全部维度 —— 每项给 (状态, 值, 说明)"""
    from bili_digest.quality import check_index as ci

    con = sqlite3.connect(str(DB))
    con.row_factory = sqlite3.Row
    rows = {}

    # ⓪ 金丝雀 —— 唯一能抓「请求成功但结果空」的检查，放最前面
    #
    #   为什么它排第一：下面所有检查都是「比对型」（库 vs 向量、基线 vs 实际、
    #   声明 vs 实抓），而【空的时候没有任何东西可比】——
    #   多 P 视频一个分 P 都没抓到时，「库 0 / 向量 0」也是相等的，全绿。
    #   只有「我预先知道这条应该在」的探针能说话。
    #
    #   四步全过才算通：块在 → FTS 里 → 向量里 → 检索 top1 是它。
    #   前三步查「存在」，第四步查「可用」—— 缺第四步，
    #   「索引里有一条但检索拿不到」会被漏掉。
    try:
        from bili_digest.quality import canary as _can
        _can.ensure(con)
        _r = _can.check(con, None)
        rows["金丝雀"] = ("OK" if _r["ok"] else "FAIL",
                          "四步全过" if _r["ok"] else "有环节不通",
                          _r["note"])
    except Exception as e:
        rows["金丝雀"] = ("WARN", "-", "%s: %s" % (type(e).__name__, str(e)[:40]))

    # ⓪b 向量路可遍历 —— 金丝雀只判「探针能否进 top1」，而 RRF 融合下 FTS 一路
    #   就能满足；图不可遍历、搜索恒返回同一个 key 时金丝雀仍然全绿。
    #   这里改问「向量路返回了几个不同块」，与查询语义无关，故用固定种子随机
    #   向量，不需要加载 embedding 模型；readonly 走 mmap，不写索引文件。
    #   key=0 不是合法 block_id（content_block.id 从 1 起），一并剔除。
    try:
        import numpy as _np
        from bili_digest.paths import VEC as _VEC
        from bili_digest.retrieve import rag_core as _rc
        _vi = _rc.VectorIndex(str(_VEC), readonly=True)
        _probe = _np.random.RandomState(20261112).randn(_vi.dim).astype(_np.float32)
        _got = [b for b in _vi.search(_probe, 16) if b != 0]
        _uniq = len(set(_got))
        _ok = _uniq >= 2
        rows["向量可遍历"] = (
            "OK" if _ok else "FAIL",
            "%d 个不同块" % _uniq,
            "" if _ok else
            "搜索仅返回 %r —— 图不可遍历或 keys 读取通道失效，跑一次 index --rebuild" % (_got[:4],),
        )
    except Exception as e:
        rows["向量可遍历"] = ("WARN", "未测",
                             "%s: %s" % (type(e).__name__, str(e)[:40]))

    # ① 索引一致性（复用 check_index 的判断，不重写）
    #
    #   ⚠ 结果存起来给 ② 复用（2026-11-06 TAOCP 审计）：
    #   `ci.check()` 实测 6,009 ms，而 ② 陈旧向量又调了**同一函数**一次 ——
    #   于是 health 12,493 ms 里 ~12 秒是**同一个 6 秒跑了两遍**。
    #   而那两次要的字段（consistent / stale）在同一次返回里都有。
    _ci_r = None
    _T0 = __import__("time").perf_counter()      # 逐项耗时（见 record）
    try:
        _ci_r = ci.check(verbose=False)
        # 记耗时（毫秒）—— 它是 health 全量的大头（实测 6,009 ms / 全量 7,067）
        _ELAPSED["check_index"] = round(
            (__import__("time").perf_counter() - _T0) * 1000, 1)
        r = _ci_r
        rows["索引一致性"] = (
            "OK" if r["consistent"] else "FAIL",
            "库 %d / 向量 %d / FTS %s" % (r["blocks"], r["vec"], r["fts"]),
            "" if r["consistent"] else
            "缺 %d · 孤儿 %d · 陈旧 %d" % (r["missing"], r["orphan"], r["stale"]),
        )
    except Exception as e:
        rows["索引一致性"] = ("FAIL", "-", "%s: %s" % (type(e).__name__, str(e)[:50]))

    # ①b 字幕跨条目复用（2026-11-25）
    #
    # 为什么单独一项而不并进「索引一致性」：索引一致性问的是「块/向量/FTS 对不对得上」，
    # 这条问的是「字幕是不是这条视频的」—— 两件事，混在一行里读者分不清该修哪个。
    #
    # 为什么它必须进 health 而不只留在 check_index：
    # superagent 的 kb-watch 跑的是 health --json，check_index 的 main() 它看不到。
    # 检查器写在 check_index 里、信息却只出现在 check_index 的终端输出上，
    # 等于「看见了但没告诉那个要做决定的人」。
    #
    # 判据复用 ci.check_subtitle_duplicate（不重写）：同 (条数, 总字数, 末秒)
    # 三元组出现在多个条目 —— 两条无关视频产出同一份字幕，只有拿错源这一种解释。
    # verbose=False：这个模块的 stdout 是 JSON，任何 print 都会破坏它。
    try:
        _dup = ci.check_subtitle_duplicate(verbose=False)
        _n_dup = _dup.get("涉及条目") or 0
        rows["字幕串数据"] = (
            "WARN" if _n_dup else "OK",
            ("%d 条与其他条目逐字相同" % _n_dup) if _n_dup else "无跨条目重复",
            ("抓取层给了同一份轨道；重抓或走 asr 是人的决定" if _n_dup else ""),
        )
    except Exception as e:
        rows["字幕串数据"] = ("WARN", "未测", "%s: %s" % (type(e).__name__, str(e)[:40]))

    # ①b FTS 覆盖 —— 「索引一致性」只比 库 vs 向量，FTS 少多少都不管。
    #
    #   实测过这个缺口有多大：`seg_boundary` 写 subtitle_seg 是绕过 add_block 直接 INSERT 的，
    #   于是写完段从不写 FTS —— 1716 个段（占当时全部 seg 的 34%）只能走向量路，
    #   字面搜索完全命中不到。而 health 一直是 ✓，因为向量和库对得上。
    #
    #   判据要带白名单，否则永久红：
    #     · 要求覆盖：kind ∈ (subtitle_seg, subtitle, comment, danmaku, annotation)
    #       且 info_len(text) >= MIN_INFO_CHARS（实义字符数，不是 LENGTH）
    #     · 不要求：info_len < 2 —— 这类块向量也没有区分度，索引与 FTS 都不收是【设计】
    #   实测当前：不在 FTS 的 3686 块，全部 info_len < 2 → 真缺口 0。
    try:
        from bili_digest.schema.core_schema import info_len as _il, MIN_INFO_CHARS as _MIC
        # ⚠ 2026-11-06 TAOCP 审计：原来 `SELECT kind, text FROM content_block` 遍历
        #   **全部 492,909 行**逐行调 `info_len()`（Python 层正则）—— 实测 2,834 ms，
        #   占 health 全量的 18%。而 health 全量 15,528 ms 里 SQL 只占 808 ms，
        #   **92% 花在 Python 层，这一项是最大的一笔。**
        #
        #   而这个判据要的是「应进 FTS 但没进」—— **已经在 FTS 里的块不需要再算**。
        #   所以先取差集，只对那 3,686 个块算 info_len。
        #
        #   为什么不用 SQL 近似（LENGTH(REPLACE(...))）：info_len 的定义是
        #   「去空白与标点后的实义字符数」，SQL 里那串 REPLACE 既慢又和 Python 版
        #   不同源 —— 而「同一件事两处各判各的」正是这个项目栽过五次的坑。
        # ★ 单一真源（2026-11-12 修）：设计出池的 kind 不能要求进 FTS。
        #   cmd_index --rebuild 会按 rag_core._EXCLUDED 同步 DELETE 出池行，
        #   而白名单若仍含 subtitle，重建后必然报「subtitle 缺 202771/202771」
        #   的永久假红，把真正的 FTS 缺口淹掉。判据与 index_chunks 同源，
        #   别再「同一件事两处各判各的」。
        from bili_digest.retrieve import rag_core as _rg
        _excluded = set(getattr(_rg, "_EXCLUDED", set()) or ())
        _KINDS = tuple(k for k in
                       ("subtitle_seg", "subtitle", "comment", "danmaku", "annotation")
                       if k not in _excluded)
        # 全被出池时 IN () 是语法错，退化成永不匹配的 IN (NULL) → 判 OK
        _ph = ",".join("?" * len(_KINDS)) or "NULL"

        # ① 已进 FTS 的（快，走 block_fts 自身）
        _have = {}
        for _r in con.execute(
                "SELECT cb.kind, COUNT(*) AS n FROM content_block cb "
                "JOIN block_fts f ON f.rowid = cb.id "
                "WHERE cb.kind IN (%s) GROUP BY cb.kind" % _ph, _KINDS):
            _have[_r["kind"]] = _r["n"]

        # ② 没进 FTS 的块里，有多少【本该进】（info_len >= MIN）—— 那就是缺口。
        #
        #   注意这里算的是【缺口】而不是「应进总数」：应进 = 已进 + 缺口，
        #   而「已进」上面直接查得出来。**这样就不必为报一个总数去扫全表。**
        _miss = {}
        _n_no_fts = 0
        for _r in con.execute(
                "SELECT cb.kind, cb.text FROM content_block cb "
                "WHERE cb.kind IN (%s) " % _ph +
                "AND NOT EXISTS (SELECT 1 FROM block_fts f WHERE f.rowid = cb.id)",
                _KINDS):
            _n_no_fts += 1
            if _il(_r["text"] or "") >= _MIC:
                _miss[_r["kind"]] = _miss.get(_r["kind"], 0) + 1

        _gaps = []
        for _k, _n in _miss.items():
            # 阈值按【应进总数】算，而不是按缺口算 —— 否则缺口小的时候永远不报
            _should = _have.get(_k, 0) + _n
            if _n > max(3, int(_should * 0.005)):
                _gaps.append("%s 缺 %d/%d" % (_k, _n, _should))
        _n_have = sum(_have.values())
        _n_miss = sum(_miss.values())
        rows["FTS 覆盖"] = ("OK" if not _gaps else "FAIL",
                           "已进 %d 块 · 缺口 %d 块 · 未进 %d 块（其中 info_len<%d 的不该进）"
                           % (_n_have, _n_miss, _n_no_fts, _MIC),
                           " · ".join(_gaps))
    except Exception as e:
        rows["FTS 覆盖"] = ("WARN", "-", "%s: %s" % (type(e).__name__, str(e)[:40]))

    # ② 陈旧向量（Domino 点名的第一号退化源）
    try:
        # 复用 ① 的结果；① 挂了才自己再跑一次（那时是故障路径，慢也没关系）
        n_stale = len((_ci_r if _ci_r is not None else ci.check(verbose=False)).get("stale") or [])
        rows["陈旧向量"] = ("OK" if not n_stale else "FAIL",
                        "%d 条文本已变未重编" % n_stale, "")
    except Exception:
        rows["陈旧向量"] = ("WARN", "未测", "check_index 不可用")

    # ③ 关键词二部图的基线
    #
    # 判据：meta_kv 里的 kw_block_total 是 keywords.build 写的基线。
    # 有读无写过一次（127.7），所以这里查「基线是否存在且与实际块数一致」。
    try:
        base = _q(con, "SELECT v FROM meta_kv WHERE k='kw_block_total'")
        real = _q(con, "SELECT COUNT(*) FROM content_block WHERE kind IN "
                       "('subtitle','subtitle_seg','danmaku','comment','meta')")
        if base is None:
            rows["关键词基线"] = ("WARN", "未记录",
                                  "跑 python -m bili_digest.retrieve.keywords --build")
        else:
            # 阈值：相对容差，不是绝对相等（2026-11-06 改）。
            #
            # 为什么：块一直在长（抓取/切段/重提炼都会加块），差几块是正常状态。
            # 而「gap == 0」这个判据几乎永远亮黄灯 —— 22 次里 3 次 WARN，
            # 那会训练人忽略它，然后它就失效了。docs-一阶判据扫描.md ② 早写过这条。
            gap = int(real) - int(base)
            tol = max(50, int(real) * 0.002)      # 0.2% 或 50 块，取大
            if abs(gap) <= tol:
                rows["关键词基线"] = ("OK", "基线 %s / 实际 %d（差 %+d，容差 %d）"
                                      % (base, real, gap, tol), "")
            else:
                rows["关键词基线"] = ("WARN", "基线 %s / 实际 %d" % (base, real),
                                      "差 %+d 块 > 容差 %d · 跑 retrieve.keywords --build"
                                      % (gap, tol))
    except Exception as e:
        rows["关键词基线"] = ("WARN", "-", str(e)[:50])

    # ④ 切段完整性：有字幕却没有段落
    try:
        n = _q(con, """SELECT COUNT(*) FROM item i WHERE
                       EXISTS(SELECT 1 FROM content_block cb
                              WHERE cb.item_uid=i.uid AND cb.kind='subtitle')
                       AND NOT EXISTS(SELECT 1 FROM content_block cb
                              WHERE cb.item_uid=i.uid AND cb.kind='subtitle_seg')""")
        rows["切段完整性"] = ("OK" if not n else "WARN", "%d 条缺段落" % (n or 0), "")
    except Exception as e:
        rows["切段完整性"] = ("WARN", "-", str(e)[:50])

    # ⑤ 提炼覆盖率：knowledge 档有素材可提炼、却没有提炼的条目
    #
    # ★ 2026-11-25 改判据。原来的判据只数「knowledge 档无 summary」，报 76 条、
    #   永远 WARN。逐条盘完发现可提炼的是【0 条】：
    #     无字幕（只能靠评论）58 · 字幕串数据（弃用）16 · 完全无素材 2
    #   也就是说它把「不可提炼」也算成了「缺提炼」—— 这正是 Google SRE 所说的
    #   vanity metric：数字的变化无法归因到任何单一动作，所以它永远修不好，
    #   也没人会去修。真正对应动作（跑 derive）的只有「有素材却没提炼」这一类。
    #
    #   判据：有可用字幕（且不是串数据），或评论/弹幕多到能独立支撑（>=50 块）。
    #   50 的依据：全库评论 15.9 万 / 1296 条 ≈ 122 条均值，取不到一半作下限。
    try:
        _fp = {}
        for _r in con.execute(
                "SELECT item_uid, COUNT(*) n, SUM(LENGTH(text)) ch,"
                " ROUND(COALESCE(MAX(offset_sec),-1),1) mx"
                " FROM content_block WHERE kind='subtitle' GROUP BY item_uid"):
            _fp.setdefault((_r[1], _r[2], _r[3]), []).append(_r[0])
        # 串数据的条目：字幕不是这条视频的，提炼只会产出编造内容
        _dup_uids = {u for _k, _us in _fp.items() if len(_us) > 1 for u in _us}

        _todo = 0
        for _r in con.execute(
                "SELECT i.uid,"
                " (SELECT COUNT(*) FROM content_block b"
                "   WHERE b.item_uid=i.uid AND b.kind='subtitle') sub_n,"
                " (SELECT COUNT(*) FROM content_block b"
                "   WHERE b.item_uid=i.uid AND b.kind IN ('comment','danmaku','reply')) other_n"
                " FROM item i JOIN lifecycle l ON l.item_uid=i.uid"
                " WHERE l.tier='knowledge' AND NOT EXISTS("
                "   SELECT 1 FROM derived d WHERE d.item_uid=i.uid AND d.kind='summary')"):
            _sub = _r[1] or 0
            # 只认「有可用字幕」。第一版还给「评论/弹幕 >= 50」开了个口子，
            # 结果报 70 条 —— 而 extract.select_evidence 自己的判据写着
            # 「评论/弹幕再多也补不出视频内容，不提炼」。两处判据打架时，
            # 该听执行侧那条：真跑一遍 derive，那些条目还是会报不可提炼。
            if _sub and _r[0] not in _dup_uids:
                _todo += 1
        rows["提炼覆盖"] = (
            "OK" if not _todo else "WARN",
            "%d 条有素材却没提炼" % _todo,
            "要跑 kb derive --tier knowledge" if _todo else "",
        )
    except Exception as e:
        rows["提炼覆盖"] = ("WARN", "-", str(e)[:50])

    # ⑤c 产出缺口：harvest 从产出反推的缺口，接进体检
    #
    # 为什么放在 health 而不是让人去敲 kb harvest：
    # harvest 的判断是这套系统里最接近「该做什么」的一层 —— 它会区分
    # 「缺口」和「状态」，还会明说「142 条独特内容不该修」。
    # 但它是独立命令，kb-watch 跑的是 health，于是这套结论从未进过通知通道。
    # 实测 gaps() 只要 0.25s，接进来的代价可以忽略。
    #
    # 只取带 hint 的两类（值得补的主题 / 可修的孤点）：
    # 积压是状态不是缺口，空壳属于积压，独特内容明确写着不该修。
    try:
        from bili_digest.quality import harvest as _hv
        _gaps = _hv.gaps(con)
        _act = [g for g in _gaps
                if g.get("kind") in ("值得补的主题", "可修的孤点") and g.get("hint")]
        if _act:
            rows["产出缺口"] = (
                "WARN",
                " · ".join(str(g["what"])[:28] for g in _act)[:70],
                " | ".join(str(g["hint"])[:60] for g in _act)[:120],
            )
        else:
            rows["产出缺口"] = ("OK", "无可派动作的缺口", "")
    except Exception as e:
        rows["产出缺口"] = ("WARN", "-", "%s: %s" % (type(e).__name__, str(e)[:40]))

    # ⑤b 空壳归因：487 条没有内容块的条目，到底卡在哪
    #
    # 为什么必须分开算：三种情况的处置完全不同 ——
    #   从未尝试  → 排进抓取队列就有救（受预算与风控约束）
    #   尝试失败  → 要看懂失败原因（退避/登录态/条目已删）
    #   其它      → 试过、有成功记录却没块，那是提炼/切段链路的问题
    # 混成一个「空壳 487」只会得到一个没人能处置的数字。
    # 纯 SQL，不碰 LLM、不碰索引。实现收在 shell_stats 一处，harvest 也调它。
    try:
        _st = shell_stats(con)
        # ★ 判据只看「待办」档（≤1 年且从未尝试），不看总数。
        #
        #   为什么改：366 条空壳里 254 条是「>1 年且从未尝试」的历史沉积 ——
        #   按年龄分档的触达率是 <90 天 31.8% / 90-365 天 9.6% / >1 年 2.1%，
        #   而那批 100% 落在最老两档。把它们算进「待办」，health 每天报
        #   「还有 366 条没抓」，制造的是慢性压力而不是行动指引 ——
        #   collector's fallacy 的形状。
        #
        #   沉积那批不删、不快照丢弃，只是不再催：真被搜到时按需抓那一条。
        if not _st["empty"]:
            rows["空壳"] = ("OK", "0 条", "")
        elif not _st.get("recent_never"):
            rows["空壳"] = ("OK", "无待办（%d 条历史沉积，按需抓）" % _st["empty"],
                            _st["note"])
        else:
            rows["空壳"] = ("WARN", "待办 %d 条（空壳共 %d，%.1f%%）"
                            % (_st["recent_never"], _st["empty"], _st["pct"]),
                            _st["note"])
    except Exception as e:
        rows["空壳"] = ("WARN", "-", str(e)[:50])

    # ⑥ 规模与可读性 —— 已删除
    #
    # 审计（docs-指标消费审计.md）：这一项零读取点，而它报的三个数
    # （条目 / 块 / 有字幕条数）在 core_schema.stats() 里各有一个键，
    # kb stats 还更全（items_with_content / items_empty / by_kind）。
    # 留着就是同一事实两处实现 —— 正是「单一真相源」禁止的形状。
    # 要看规模：kb stats。

    # ⑦ 抓取失败记录
    #
    # 判据改过：原来数【全表】的 fail，于是历史失败永远挂着 —— 实测 36 条里
    # 26 条是包化之前的（detail 是 Error while finding module / No module named
    # bili_digest），早已不适用却被当成当前问题，health 一直 WARN。
    #
    # 改成两条都满足才算：
    #   · 最近 7 天内的失败
    #   · 该条目之后【没有】成功或【明确标记失效】的记录
    #
    # ★ 2026-11-02 加 skip：像「62012 稿件不可见」这种条目永远不会成功，
    #   若只认 'ok'，它会永远挂在 WARN 里 —— 而那正是「失效条目该被标出来、
    #   而不是永远报警」的反面。所以 status='skip' + detail 写清原因也算已处理。
    try:
        from bili_digest.retrieve.temporal import now_sec as _now
        # 注意 _q 是 fetchone()[0]（只取一个标量），所以这里必须自己 con.execute。
        fails = con.execute(f"""
            SELECT j.scope, j.detail FROM job_log j
            WHERE j.status='fail' AND j.ts > ?
              AND NOT EXISTS(SELECT 1 FROM job_log k
                             WHERE k.scope=j.scope
                               AND k.status IN {_SA} AND k.ts > j.ts)
            """, (_now() - 7 * 86400,)).fetchall()
        # ★ 分型判据与计数都在 fail_kinds() 里（模块级，单一真源）。
        #
        #   原来只报「N 条近期未修复的失败」——数字对了，但**人看不出该干什么**：
        #   超时该重试、62012 该标失效、登录态失效该人去重新授权，三者混在一个数里。
        #
        #   分类沿用业界一致的 transient / permanent 二分
        #   （maddhruv/absolute failure-patterns：503/429/超时可重试，
        #     400/401-403/404/409/422 不重试；local-deep-research 的
        #     failure_classifier 也是先标 Temporary、显式升级才转 terminal）。
        #   这里再拆两类，因为「不可重试」里「该标失效」与「代码/输入错了」
        #   的处置完全不同。
        #
        #   分出来的计数既写进 note（给人看），也由 fail_kinds 直接返回
        #   （给 selfheal 读）—— 后者不再解析这句 note 的文案。
        cnt = fail_kinds(con)
        n = cnt["total"]
        parts = ["%s %d（%s）" % (k, cnt[k], FAIL_DO[k])
                 for k, _ in FAIL_KINDS if cnt[k]]
        if cnt["other"]:
            parts.append("other %d（%s）" % (cnt["other"], FAIL_DO["other"]))
        rows["抓取失败"] = ("OK" if not n else "WARN",
                            "%d 条近期未修复的失败" % n,
                            " · ".join(parts) if parts else "")
    except Exception as e:
        rows["抓取失败"] = ("WARN", "-", str(e)[:50])

    # ⑦b 向量索引容量余量
    #
    # ★ 这条检查原先基于一个已被证否的假设。原注释说「capacity 不够时只能扩图，
    #   158k 规模下极慢，实测 idx.add >5 分钟 CPU 满载且不报错」。
    #   但那次实测的归因是错的 —— 真实原因是两个索引进程并发抢文件，不是扩容慢。
    #   rag_core.py 里记着复核结论：「capacity 158455 时直接 idx.add 一条 → 0.0 秒，
    #   capacity 自己涨到 262144。usearch 的扩容只是预留空间，不重排图」。
    #
    #   所以 size == capacity **不是故障**，rag_core 在 load 时还会主动 reserve 15%。
    #   这里保留检查只为一件事：capacity 异常为 0（文件损坏或维度不符）。
    #   仍然报出 size/capacity 数字，但不因「余量为 0」判 WARN ——
    #   否则每次扩库后都亮一个假警报，久了就没人看它了。
    try:
        from bili_digest.retrieve import rag_core as _rc
        _vi = _rc.VectorIndex(str(paths.VEC), readonly=True)
        _sz, _cap = _vi.size, int(getattr(_vi.idx, "capacity", 0) or 0)
        _free = _cap - _sz
        if not _cap:
            rows["索引余量"] = ("WARN", "capacity 读不到（%d/%d）" % (_sz, _cap),
                                "索引文件可能损坏，跑 kb index --rebuild")
        else:
            # 「剩 0 位」不等于要满：usearch 扩容只是预留空间、不重排图
            # （实测 idx.add 一条 → 0.0 秒，capacity 自涨到 262144）。
            # 所以余量 0 时换一句说明，避免每次扩库后亮个看起来像故障的数字。
            _val = ("满额 %d（%d/%d）· 再加自扩，不是故障" % (_sz, _sz, _cap)
                    if _free <= 0 else
                    "剩 %d 位（%d/%d，不足时自动扩）" % (_free, _sz, _cap))
            rows["索引余量"] = ("OK", _val, "")
    except Exception as e:
        rows["索引余量"] = ("WARN", "-", str(e)[:40])

    # ⑧ 晚交互重排缓存（可选功能，缺失不算故障）
    try:
        import os
        exists = os.path.exists(str(paths.LATEON_CACHE))
        rows["重排缓存"] = ("OK", "已建" if exists else "未建（可选）", "")
    except Exception:
        rows["重排缓存"] = ("WARN", "-", "")

    # ⑨ 缺口线索（第 13 项）—— 「我缺什么」，只报数不打清单
    #
    #   为什么放这里而不是做成独立工具：24 个 MCP 工具已经够多，
    #   而这一项零额外调用（数据全在 content_block 里，一条 SQL + 正则）。
    #   每次体检顺带报「第 1 层 X 个候选」，不占用户决策带宽；
    #   真要看清单时再跑 `kb clues`。
    #
    #   第 1 层 = UP 在 meta 里主动引用的 BV（原曲/配套课/前置资料），
    #   实测 523 个不在库的 BV 里第 1 层 130 个，抽 10 个验证约 30% 是真该收的。
    try:
        import re as _re2
        _BV = _re2.compile(r"BV[0-9A-Za-z]{10}")
        _have = {r[0] for r in con.execute(
            "SELECT item_id FROM item WHERE platform='bilibili' AND item_id IS NOT NULL")}
        _tier1 = set()
        for _uid, _txt in con.execute(
                "SELECT item_uid, text FROM content_block WHERE kind='meta' AND text LIKE '%BV%'"):
            for _bv in _BV.findall(_txt or ""):
                if _bv not in _have:
                    _tier1.add(_bv)
        _n = len(_tier1)
        # ★ 原来写的是 ("OK" if _n else "OK") —— 两个分支都是 OK，
        #   于是这一项【永远不 WARN】，也就永远不进「该修什么」的列表。
        #   （2026-11-04 修）
        #
        #   它的语义是「UP 在视频简介/评论里提到过、但库里没收藏的 BV」——
        #   那是「值得补抓的候选」。数量持续增长说明「提过但没抓」在堆积。
        #   阈值 200 是经验值：130 个是这两个月的常态，翻倍说明该跑一轮 clues 了。
        rows["缺口线索"] = ("WARN" if _n > 200 else "OK",
                            "第 1 层 %d 个候选（UP 主动引用、库里没有）" % _n,
                            "要看清单：kb clues --tier 1" if _n else "")
    except Exception as _e2:
        rows["缺口线索"] = ("WARN", "-", str(_e2)[:40])

    # ⑲ 字幕新鲜度 —— 「上次探测『无正文条目有没有字幕了』是哪天」
    #
    #   为什么需要（2026-11-04）：B站的 AI 字幕是【发布后异步生成】的
    #   （官方公告：「在稿件对观众发布一段时间后，算法若判定其无字幕，
    #    会自动为其添加字幕」）。所以「无字幕」这个判定会过期。
    #
    #   而这一轮的实测说明它不能外推：
    #     历史  重扫 1062 条 -> 352 条有（33%），其中 344 条 ai-zh（97.7%）
    #     本轮  再扫剩下的 860 条 -> 有字幕 0（0%）· 稿件失效 4 · 190 秒
    #   **0% 不是「字幕没在长」，是「那 352 条已经进库了，剩下的是重扫后仍没有的」。**
    #
    #   所以这项检查不是「有没有 bug」，是「该不该再扫一次」：
    #     上次探测超过 90 天 -> WARN（该重跑了，成本约 3 分钟）
    try:
        import json as _j
        row = con.execute("SELECT ts, detail FROM job_log "
                          "WHERE step='probe_subtitle' ORDER BY ts DESC LIMIT 1"
                          ).fetchone()
        if not row:
            rows["字幕新鲜度"] = ("WARN", "从未探测",
                                  "跑 python -m bili_digest.quality.probe_subtitle"
                                  "（约 3 分钟，857 条）")
        else:
            from bili_digest.retrieve.temporal import now_sec
            _ts, _d = int(row[0]), str(row[1] or "")
            _days = (now_sec() - _ts) / 86400.0
            try:
                _info = _j.loads(_d) if _d.startswith("{") else {}
            except ValueError:
                _info = {}
            _hit = _info.get("hit", "?")
            rows["字幕新鲜度"] = (
                "OK" if _days < 90 else "WARN",
                "上次探测 %.0f 天前 · 860 条里命中 %s" % (_days, _hit),
                "" if _days < 90 else
                "超过 90 天，建议重扫（AI 字幕是发布后异步生成的，判定会过期）")
    except Exception:
        pass

    # ⑱ 内容层密度 —— 「可搜的池子里，有多少是内容本身」
    #
    #   为什么需要（2026-11-04）：检索不准的根因不是权重，是【密度】。
    #   实测 298,964 块按 provenance 分：
    #     reaction 210,704（70.5%）  comment 152,263 + danmaku 58,441
    #     primary   83,637（28.0%）  但其中 80,000 是 subtitle（已出池做时间定位）
    #     derived    3,693（ 1.2%）
    #     context      930（ 0.3%）
    #   → **可搜池 218,964 里，内容本身只有 3,637 = 1.7%**，而观众反应占 96.2%。
    #
    #   而 usearch 不支持 metadata filter（只有「搜向量返回 key/distance」），
    #   所以「检索时过滤」必然是「拉 candidate_k → 回 SQL 查 → 内存滤」。
    #   candidate_k 128→512 时 top3 零变化 —— 因为瓶颈不是候选数量，是候选里
    #   本来就只有 1.7% 是正文。**这个指标就是那句话的量化。**
    try:
        from bili_digest.schema.types import provenance_counts as _pc
        _c = _pc(con)
        _tot = sum(v["blocks"] for v in _c.values()) or 1
        # 分母排除 subtitle（它出池了，只做时间定位）—— 那才是「可搜池」
        _sub = _q(con, "SELECT COUNT(*) FROM content_block WHERE kind='subtitle'") or 0
        _searchable = max(1, _tot - int(_sub))
        _prim = 0
        _prim += _q(con, "SELECT COUNT(*) FROM content_block WHERE kind='subtitle_seg'") or 0
        _prim += _q(con, "SELECT COUNT(*) FROM content_block WHERE kind='body'") or 0
        _rate = _prim / _searchable
        rows["内容层密度"] = (
            "OK" if _rate >= 0.05 else "WARN",
            "primary %d / 可搜 %d（%.1f%%）" % (_prim, _searchable, 100 * _rate),
            "观众反应占 %.0f%% · 检索时若不过滤，top-10 里正文期望不到 1 条"
            % (100 * (_c.get("reaction", {}).get("blocks", 0)) / _searchable))
    except Exception as _e4:
        rows["内容层密度"] = ("WARN", "-", str(_e4)[:40])

    # ⑰ 主题具体度 —— 「提炼出来的 topic 有没有区分力」
    #
    #   为什么需要：实测 876 个有条目的笔记、3996 个 topic 引用里，
    #     df>=50（泛词，如「知识科普」209、「效率工具」204）占 34%
    #     df<=3（这个条目独有）占 44%
    #   **一篇的 5 个 topic 平均只有 2 个真正描述了内容。**
    #
    #   而其中 69 篇（7.9%）的 topic **全是泛词** —— 不是「排序选错」，
    #   是「提炼本身失败」：某期 Windows 视频的 4 个 topic 是
    #   Windows(111)/知识科普(209)/B站弹幕文化(123)/操作系统(64)，
    #   没有一个能区分它讲的是「优化」还是「安装」。
    #
    #   判据：min(df of topics) 仍然 >= 50 -> 这篇的 topic 没有区分力。
    #   补救不是「重排序」（无具体词可选），是重新提炼 —— 但重提炼前
    #   得先改 prompt 要求「至少 2 个词 df < X」，否则会得到同样的泛词。
    try:
        _df = {r[0]: r[1] for r in con.execute(
            "SELECT topic, COUNT(*) FROM topic_member GROUP BY topic")}
        _per = {}
        for r in con.execute("SELECT item_uid, topic FROM topic_member"):
            _per.setdefault(r[0], []).append(_df.get(r[1], 1))
        _tot2 = len(_per)
        _bad2 = sum(1 for v in _per.values() if v and min(v) >= 50)
        _rate = _bad2 / _tot2 if _tot2 else 0
        rows["主题具体度"] = (
            "OK" if _rate < 0.02 else "WARN",
            "%d/%d 篇全是泛词（%.1f%%）" % (_bad2, _tot2, 100 * _rate),
            "目标 <2% · 根治要改提炼 prompt（要求至少 2 个词 df 小），重排序无用")
    except Exception as _e3:
        rows["主题具体度"] = ("WARN", "-", str(_e3)[:40])

    # ⑯ 表示一致性 —— 「同一事实有两处存处，而读取只认一处」
    #
    #   为什么需要它：这一夜查出五次同类分裂，每一次都【不报错】——
    #     ① 日志     CLI 写 job_log、MCP 不写        -> 误判「MCP 零使用」
    #     ② 字幕     subtitle 与 subtitle_seg 并存    -> top-10 同句出现两次
    #     ③ 标签     extras.tags 与 tag 表            -> 82.5% 的「缺失」是假的
    #     ④ 引用     笔记 ^b<id> 与块重建             -> 81% 失效
    #     ⑤ 播放量   extras.play 与 extras.view       -> 1175 篇播放量丢失
    #
    #   **共同形状：写入按「谁方便写谁」分岔，读取按「注释里以为的」只认一处。**
    #   每一处单独看都对，所以它只能靠【比例】发现：
    #   统计每个派生字段的「写出篇数 / 该有篇数」，低于 90% 就是分裂。
    try:
        _tot = con.execute("SELECT COUNT(*) FROM item WHERE platform='bilibili'").fetchone()[0]
        # ★ 原来用 LIKE '%view%' OR '%play%' 判「有没有播放量」——
        #   而那把「只有 play 没有 view」这 1175 篇算成「有」（2026-11-04 修）。
        #   而 build_frontmatter 只读 view，所以那 1175 篇的 views 字段实际是空的。
        #   LIKE 只判存在性，判不出「这个键名是不是前端认的那个」。
        #
        #   改成 json_extract 精确取 keys —— 和 build_frontmatter 的读取口径一致。
        _n_view = con.execute(
            "SELECT COUNT(*) FROM item WHERE platform='bilibili' AND ("
            "  json_extract(extras,'$.view') IS NOT NULL"
            "  OR json_extract(extras,'$.play') IS NOT NULL)").fetchone()[0]
        _n_tag = con.execute("SELECT COUNT(DISTINCT item_uid) FROM tag").fetchone()[0]
        _n_tx = con.execute(
            "SELECT COUNT(DISTINCT item_uid) FROM content_block "
            "WHERE kind IN ('subtitle','subtitle_seg')").fetchone()[0]
        _r_view = _n_view / _tot if _tot else 0
        _r_tag = _n_tag / _tot if _tot else 0
        _r_tx = _n_tx / _tot if _tot else 0
        _bad = []
        if _r_view < 0.9: _bad.append("播放量 %d/%d=%.0f%%" % (_n_view, _tot, 100*_r_view))
        if _r_tag < 0.9: _bad.append("标签 %d/%d=%.0f%%" % (_n_tag, _tot, 100*_r_tag))
        _msg = "播放量 %.0f%% · 标签 %.0f%% · 正文 %.0f%%" % (100*_r_view, 100*_r_tag, 100*_r_tx)
        if _bad:
            rows["表示一致性"] = ("WARN", " · ".join(_bad), _msg)
        else:
            rows["表示一致性"] = ("OK", _msg, "")
    except Exception as _e:
        rows["表示一致性"] = ("WARN", "-", str(_e)[:40])

    # ★ 检查存活（2026-11-06）—— 二阶信号：一项检查在 N 次里状态从不改变，那它就是【没在检查】。
    #
    #   一阶：偏差 -> 动作 -> 再测偏差          「我做的事对不对」
    #   二阶：偏差【持续】超出范围时，换掉规则    「我的规则对不对」
    #
    #   今晚所有「health 说假话」都停在一阶层 —— reported 置真、starting 卡住、
    #   paused 混两种成因、3 行被当在用 —— 修法永远是「补一个检查」或「把条件写对」。
    #
    #   而按 138.4 的规矩：**不重写判据**。这里直接读 job_log 的 GROUP BY，
    #   不另算一套 —— 这个项目已经五次栽在「同一件事两处各判各的」上。
    try:
        _hrows = con.execute(
            "SELECT step, status, COUNT(*) FROM job_log "
            "WHERE step LIKE 'health:%' GROUP BY step, status").fetchall()
        _agg = {}
        for _step, _status, _n in _hrows:
            _d = _agg.setdefault(_step, {"runs": 0, "bad": 0})
            _d["runs"] += _n
            if (_status or "").lower() not in ("ok", "pass", "✓"):
                _d["bad"] += _n
        # 把自己排除在外（2026-11-27）：这项检查报告的是「别的检查有没有变化」，
        # 而它自己的结论几乎总是 WARN（库里总有几项长期为真），于是它必然把自己
        # 算进「永远WARN」——一个自指的噪音位，每轮都占着一个名额。
        _self = 'health:检查存活'
        _seen = [k for k, d in _agg.items() if d["runs"] >= 5 and k != _self]
        _silent = [k.split(":", 1)[1] for k in _seen if _agg[k]["bad"] == 0]
        _stuck = [k.split(":", 1)[1] for k in _seen if _agg[k]["bad"] == _agg[k]["runs"]]
        _live = len(_seen) - len(_silent) - len(_stuck)
        _detail = "永远OK %d · 永远WARN %d · 有变化 %d" % (len(_silent), len(_stuck), _live)
        if _silent:
            _detail += "（永远OK: %s）" % "、".join(_silent[:3])
        if _stuck:
            # 全部列出，不只前两个（2026-11-27）：这 6 项是「判据永远为真」的常态项，
            # 名字本身就是结论 —— 看到「内容层密度、表示一致性」就知道不用天天查，
            # 看到一个新名字才知道该动。只报数量等于每天重新问一遍「是哪 6 个」。
            _detail += "（永远WARN: %s）" % "、".join(_stuck)
        # 永远不变的那几项不携带信息 —— 无论红还是绿。
        rows["检查存活"] = ("OK" if not (_silent or _stuck) else "WARN", _detail,
                          "永远OK 可能是判据写宽或读不到；永远WARN 可能是判据永远为真")
    except Exception as _e:
        rows["检查存活"] = ("WARN", "-", "%s: %s" % (type(_e).__name__, str(_e)[:36]))

    # 逐项耗时记在 `_ELAPSED` 里（写入点是上面 ci.check 之后那一行）。
    #
    # 为什么只记 check_index 一项：`record()` 的 `seconds` 列一直是 0，
    # 于是「哪个检查从 60ms 涨到 2.8s」看不出来（quality 报告第三条）。
    # 但给 15 项各加一行计时是噪声 —— check_index 一项就占全量 85%（6,009/7,067），
    # 其余 14 项加起来不到一秒。**记最贵的那一项，比记 15 项更能看出「它在变慢吗」。**

    con.close()

    if full:
        rows.update(_full_checks())
    return rows


def _full_checks() -> dict:
    """--full：依赖版本与 LLM 连通（会出网）"""
    out = {}
    try:
        import importlib
        miss = [m for m in ("fastembed", "usearch", "jieba", "numpy")
                if importlib.util.find_spec(m) is None]
        out["核心依赖"] = ("OK" if not miss else "FAIL",
                        "齐全" if not miss else "缺 " + ", ".join(miss), "")
    except Exception as e:
        out["核心依赖"] = ("WARN", "-", str(e)[:50])
    # ★ 登录态：用探针代替「查字段」—— 这是一阶判据的教科书反例。
    #
    #   原来判的是 `cred.get("sessdata")` 非空。而实战根因是【值缺了 SESSDATA= 前缀】：
    #   字段在、值也在、检查通过、接口全空（每个分P返回空轨，code=0 不报错）。
    #   那时改的是 http_get 拼 cookie 的地方，**判据本身没动** ——
    #   于是「有值但不可用」这一类（前缀缺 / 过期 / 格式变 / 需额外字段）全部漏报。
    #
    #   改成打一次 nav 接口，并且**三分而不是二分**：
    #     0     → 已登录
    #     -101  → 凭证失效或格式错
    #     其它  → 凭证非空但无法验证（网络/接口异常，不是凭证的问题）
    #   第三支是关键：把「网络不通」与「凭证错」分开，
    #   否则网络一断就报登录态失败 —— 那会训练人忽略这个警告。
    try:
        from bili_digest.ingest import fetcher
        cred = fetcher.load_credential()
        if not cred.get("sessdata"):
            out["B站登录态"] = ("WARN", "缺 SESSDATA", "未配置登录态")
        else:
            code = None
            try:
                j = fetcher.http_get("https://api.bilibili.com/x/web-interface/nav",
                                     cred.get("cookie") or cred["sessdata"])
                code = (j or {}).get("code")
            except Exception:
                code = None
            if code == 0:
                out["B站登录态"] = ("OK", "nav code=0", "凭证有效（已实际验证）")
            elif code == -101:
                out["B站登录态"] = ("FAIL", "nav code=-101",
                                    "凭证失效或格式错（有值但不可用）")
            else:
                out["B站登录态"] = ("WARN", "nav code=%s" % code,
                                    "凭证非空但无法验证（网络/接口异常，不判凭证错）")
    except Exception as e:
        out["B站登录态"] = ("WARN", "未配置", str(e)[:40])
    return out


def record(con, rows: dict) -> None:
    """把这次 health 的每一项写进 job_log —— 让判据有历史

    ★ 为什么这是「动态超稳」的入口，而不是又一项检查：

      现在 health 跑完就丢，于是「关键词基线长期 WARN」这件事没人当信号 ——
      **因为没人知道它红了多久**。差 466 块是 WARN，差 1 块也是 WARN，
      连着红两周还是 WARN，人就开始忽略它，判据随之失效。

      落盘之后能算三件事：
        过去 30 天红 28 次  → 阈值错了（该调阈值，不是改数据）
        过去 30 天红 0 次   → 可能太松（该加严，或确认它真查得出东西）
        红绿反复横跳        → 判据不稳定（该改形态）

      这才是二阶反馈：**不调节数据，调节判据本身**。
      而它的前提只有一个 —— 判据的状态得留下来。

    失败不影响 health 本身（观测不得成为失败点）。
    """
    try:
        from bili_digest.retrieve.temporal import now_sec
        import json as _j
        ts = now_sec()
        for name, (st, val, note) in rows.items():
            con.execute(
                "INSERT INTO job_log(scope, step, status, detail, ts, actor, seconds) "
                "VALUES(?,?,?,?,?,?,?)",
                ("health", "health:" + name,
                 "fail" if st == "FAIL" else ("warn" if st == "WARN" else "ok"),
                 _j.dumps({"v": str(val)[:120], "n": str(note)[:120]},
                          ensure_ascii=False), ts, "health",
                 _ELAPSED.get("check_index") if name == "索引一致性" else None))
        con.commit()
    except Exception:
        pass


# ── 抓取失败的分类：单一真源（2026-11-25）────────────────────────────
#
# ★ 为什么要有这个函数，而不是让 selfheal 去字符串匹配 health 的输出文案：
#
#   selfheal 原来靠 `if "gone " in note` 决定要不要加「标 skip」动作。
#   而 note 是**给人看的散文** —— 文案一改、标点一动、顺序一变，
#   匹配就失效，且**静默失效**：动作不再被触发，health 照旧 WARN，
#   没有任何地方会报错。
#
#   出处：whyisthisdown.com 那篇「The Log Alerting Trap」说得最直接 ——
#   「A log line is prose. It depends on mood, spelling, refactors,
#     localization... Causes silent failures when strings change.」
#   arXiv 2506.17512 也指出子串搜索对结构化字段脆弱。
#   而 awesome-agentic-patterns 的「Agent-First Tooling and Logging」给了解法：
#   输出要能被 agent 解析，而不是被人扫一眼。
#
#   所以分型结果既给人看（note），也给机器读（这里）。两处共用一份判据。
FAIL_KINDS = (
    # 顺序即优先级：412 既可能是风控限流也可能是登录态过期，
    # 先判 auth 才不会把「该重新登录」误报成「稍后重试」。
    ("auth",      ("hive", "permission denied", "登录态", "unauthorized")),
    ("gone",      ("62012", "稿件不可见", "已删除", "未能从参数", "识别 bv")),
    # 关键词必须是【短前缀】：实测 job_log 里的 detail 会被截断，
    # 有一条存的是 "...python.exe: No module nam"（少了 d），
    # 用完整短语 "no module named" 匹配不上、会误落进 other。
    # 判据要迁就已经落盘的数据，而不是要求数据保持完好。
    ("env",       ("no module nam", "modulenotfound",
                   "error while finding mod", "syntaxerror")),
    ("transient", ("超时", "timeout", "412", "429", "503", "502",
                   "connection", "reset", "precondition")),
)

# 每类该谁动手 —— 人看 note 时直接告诉他要做什么。
FAIL_DO = {
    "transient": "退避后重试",
    "gone": "标 skip",
    "env": "要人修",
    "auth": "要人重新授权",
    "other": "需人看一眼",
}


def fail_kinds(con, window_days: int = 7) -> dict:
    """近期未修复的抓取失败，按类型计数 —— **机器可读的单一真源**。

    返回形如 {"gone": 2, "env": 1, "transient": 0, "auth": 0, "other": 0,
              "total": 3}，键齐全（没有该类就是 0，调用方不用判 None）。

    谁该用它：selfheal 决定「要不要加 mark_gone 动作」时读 gone 的计数，
    而不是去字符串匹配 health 那句 note。
    """
    from bili_digest.retrieve.temporal import now_sec
    fails = con.execute(f"""
        SELECT j.detail FROM job_log j
        WHERE j.status='fail' AND j.ts > ?
          AND NOT EXISTS(SELECT 1 FROM job_log k
                         WHERE k.scope=j.scope
                           AND k.status IN {_SA} AND k.ts > j.ts)
        """, (now_sec() - window_days * 86400,)).fetchall()
    cnt = {k: 0 for k, _ in FAIL_KINDS}
    cnt["other"] = 0
    for (detail,) in fails:
        low = (detail or "").lower()
        for k, kws in FAIL_KINDS:
            if any(w in low for w in kws):
                cnt[k] += 1
                break
        else:
            cnt["other"] += 1
    cnt["total"] = len(fails)
    return cnt


# 判据历史的最小样本数。低于它不给结论 —— 一次观察不构成「从没红过」。
MIN_RUNS = 5


def history(con, days: int = 30) -> list:
    """每个判据过去 N 天红过几次 —— 判据自我修正的前提

    三种模式对应三种处置：
      红了很多次   → 阈值错了（调阈值，不是改数据）
      从没红过     → 可能太松（加严，或确认它真查得出东西）
      红绿反复横跳 → 判据不稳定（改判据形态）
    """
    from bili_digest.retrieve.temporal import now_sec
    cut = now_sec() - days * 86400
    rows = list(con.execute(
        "SELECT step, status, COUNT(*) AS n FROM job_log "
        "WHERE scope='health' AND ts > ? GROUP BY step, status", (cut,)))
    agg = {}
    for r in rows:
        name = (r["step"] or "").replace("health:", "")
        agg.setdefault(name, {"ok": 0, "warn": 0, "fail": 0})[r["status"]] = r["n"]
    out = []
    for name, c in sorted(agg.items()):
        total = c["ok"] + c["warn"] + c["fail"]
        bad = c["warn"] + c["fail"]
        if total == 0:
            continue
        ratio = bad / total
        # 样本不够时不判 —— 刚加落盘时全是「跑 1 次」，
        # 那时说「从没红过（可能太松）」是拿一次观察当结论，比不判更糟。
        if total < MIN_RUNS:
            out.append({"check": name, "runs": total, "warn": c["warn"],
                        "fail": c["fail"], "bad_ratio": round(ratio, 2),
                        "hint": "样本不足（%d 次，至少 %d 次才判）" % (total, MIN_RUNS)})
            continue
        if ratio >= 0.8:
            hint = "阈值可能错了（几乎一直红）"
        elif bad == 0:
            hint = "从没红过（可能太松）"
        elif 0.2 <= ratio <= 0.8:
            hint = "红绿反复（判据可能不稳）"
        else:
            hint = ""
        out.append({"check": name, "runs": total, "warn": c["warn"],
                    "fail": c["fail"], "bad_ratio": round(ratio, 2), "hint": hint})
    return out


def ages(con, days: int = 60) -> dict:
    """每一项【连续挂了多久】—— 让 WARN 有年龄，超期才能升级

    为什么需要（2026-11-04）：`record()` 已经把每次状态写进 job_log，
    `history()` 也能数「过去 30 天红过几次」。**但屏幕上看不到「挂了多久」** ——
    而「差 1 块」和「差两周」在输出里长得一模一样。

    这正是 record() 那段注释说的问题：
      「差 466 块是 WARN，差 1 块也是 WARN，连着红两周还是 WARN，
        人就开始忽略它，判据随之失效。」

    修法只有一条：**要么修，要么承认不修。挂着是最坏的状态。**
    所以这里算「连续 WARN 的天数」，render() 里超过 7 天就显示成 ✗。

    返回 {项名: 连续天数}（只含当前 WARN/FAIL 且能查到历史的项）。
    """
    from bili_digest.retrieve.temporal import now_sec
    now = now_sec()
    cut = now - days * 86400
    out = {}
    try:
        rs = list(con.execute(
            "SELECT step, status, ts FROM job_log WHERE scope='health' AND ts > ? "
            "ORDER BY ts DESC", (cut,)))
    except Exception:
        return out
    # 每项取最近一次状态，再往回数「连续非 ok 的最早时间」
    seen = {}
    for step, st, ts in rs:
        name = step.replace("health:", "", 1)
        if name in seen:
            continue
        seen[name] = st
    for name, st in seen.items():
        if st == "ok":
            continue
        first = None
        for step, st2, ts in rs:
            if step != "health:" + name:
                continue
            if st2 == "ok":
                break
            first = ts
        if first:
            out[name] = (now - first) / 86400.0
    return out


def render(rows: dict, ages_map: dict | None = None) -> list:
    """渲染成表格。ages_map 是 {项名: 连续挂了几天} —— 超期就升级成 ✗

    为什么要有 ages_map（2026-11-04）：WARN 不产生行动，就变成背景噪音，
    下一条 WARN 也不会被看见，于是 health 永远不绿，于是你再也不看 health。
    **要么修，要么承认不修 —— 挂着是最坏的状态。**

    这也是数据工程里 freshness SLA 的思路：不只报「当前值」，还报「这个值
    已经这样多久了」。而「多久」这件事事件驱动抓不到（没发生不会触发）。
    """
    ages_map = ages_map or {}
    STALE_DAYS = 7.0
    lines = ["", "  ── 库健康 ─────────────────────────────", ""]
    # 金丝雀排第一 —— 它是唯一能抓「请求成功但结果空」的检查，
    # 其余都是比对型（库 vs 向量、基线 vs 实际），而空的时候没有东西可比。
    # ★ 这个 order 是硬编码白名单 —— 新增检查项【必须】同时加进这里，
    #   否则检查会算、会写进 job_log，但屏幕上永远不显示。
    #   实测踩到（2026-11-02）：加了「缺口线索」这一项，health 输出里看不到它，
    #   因为只改了 snapshot() 没改这里。这与「加了字段没接降权」是同一类：
    #   **一个东西存在，但没接到出口。**
    order = ["金丝雀", "向量可遍历", "索引一致性", "陈旧向量", "关键词基线", "切段完整性", "提炼覆盖",
             "空壳", "抓取失败", "索引余量", "重排缓存", "表示一致性", "主题具体度",
             "内容层密度", "字幕新鲜度", "核心依赖", "B站登录态", "缺口线索"]
    for k in order:
        if k not in rows:
            continue
        st, val, note = rows[k]
        mark = {"OK": "✓", "WARN": "!", "FAIL": "✗"}.get(st, "?")
        # 超期升级：WARN 挂了 > 7 天就显示成 ✗，并计入下面的失败数。
        # 这不是「更严格」，是「让状态有时效」—— 挂两周的 WARN 和刚出现的
        # WARN 不该长得一样，而原来它们确实一样。
        age = ages_map.get(k)
        if st == "WARN" and age is not None and age >= STALE_DAYS:
            mark = "✗"
            st = "FAIL"
            note = (note + " " if note else "") + "（WARN 已挂 %.0f 天，超 %.0f 天阈值）" % (
                age, STALE_DAYS)
            rows[k] = ("FAIL", val, note)
        elif age is not None and age >= 1:
            note = (note + " " if note else "") + "（挂 %.0f 天）" % age
        lines.append("  [%s] %-10s %-28s %s" % (mark, k, val, note))
    bad = [k for k, (st, _, _) in rows.items() if st == "FAIL"]
    warn = [k for k, (st, _, _) in rows.items() if st == "WARN"]
    lines.append("")
    if bad:
        lines.append("  ✗ %d 项失败：%s" % (len(bad), "、".join(bad)))
    elif warn:
        lines.append("  ✓ 无失败 · %d 项需留意：%s" % (len(warn), "、".join(warn)))
    else:
        lines.append("  ✓ 全部正常")
    return lines


def main() -> int:
    import argparse
    paths.enable_utf8_stdout()
    ap = argparse.ArgumentParser(description="库健康总览：一致性 / 新鲜度 / 覆盖 / 失败记录")
    ap.add_argument("--full", action="store_true", help="加依赖自检与登录态（会出网）")
    # 给机器读的出口。表格是给人看的，解析它等于让调用方依赖排版；
    # 而退出码在这里也表达「有几项 WARN」，用 `code != 0` 判成败会把正常结果当成失败。
    ap.add_argument("--json", action="store_true", help="输出 JSON（findings 数组），退出码恒为 0")
    a = ap.parse_args()
    rows = snapshot(full=a.full)
    if a.json:
        import json as _json
        out = [{"id": k, "state": st, "title": k, "value": str(v), "detail": str(d), "age_days": None}
               for k, (st, v, d) in rows.items() if st in ("WARN", "FAIL")]
        print(_json.dumps({"findings": out, "total": len(rows)}, ensure_ascii=False))
        return 0
    for ln in render(rows):
        print(ln)
    bad = [k for k, (st, _, _) in rows.items() if st == "FAIL"]
    warn = [k for k, (st, _, _) in rows.items() if st == "WARN"]
    return 2 if bad else (1 if warn else 0)


if __name__ == "__main__":
    sys.exit(main())
