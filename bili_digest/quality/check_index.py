#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
check_index —— 索引与数据的一致性检查

为什么需要它：
  数据变更不会自动触发索引重建，两者会静默不一致。
  实际发生的实例：
    seg_boundary 重建了 393 条 subtitle_seg（正确切分字幕的产物），
    但没有重新编码入向量索引 —— 结果分区检索的 seg 分区完全是空的，
    而没有任何地方报错或警告。排查了很久才通过手工比对发现。

  「静默不一致」比「报错」危险得多：功能看着在跑，只是少了一部分数据。

检查项：
  ① 向量索引条目数 vs content_block 行数
  ② 按 kind 分别比对（哪个类型漏了最有用）
  ③ 文本变更检测（同 block_id 但 hash 不同 → 向量过期）
  ④ FTS 索引行数 vs content_block 行数
  ⑤ 孤立的向量条目（索引里有、库里没有）

用法：
  python check_index.py           检查并报告
  python check_index.py --fix     检查后重建不一致的部分
"""

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


import hashlib
import sqlite3
import sys
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent

from bili_digest.paths import DB, VEC, EMBED_MODEL  # noqa: E402


def _vec_keys(con) -> set:
    """取向量索引里实际有哪些 block_id

    不读 usearch 的 idx.keys —— 实测该属性在此版本返回的不是全部键
    （13313 条的索引只能读出 1 个值），会得出「索引几乎空」的错误结论。

    用 keys 镜像（key 侧写到与索引同一个文件旁）而不是 vec_state 表：
    vec_state 只是辅助记录、会漂移（gc 清理过它、而索引文件没同步时，
    两者会差出几十条 —— 实测就是这样误报「一致」的）。
    镜像由写入方独占维护，是唯一可信来源（见 rag_core.load_index_keys）。
    """
    try:
        from bili_digest.retrieve import rag_core as _rc
        from bili_digest.paths import VEC as _VEC
        # ★ 必须跟随 CURRENT 指针（2026-11-04 修）。
        #
        #   踩到的形态：索引重建后生成了 vectors.1793731092.usearch（293,549 条），
        #   而 CURRENT 指向它；但这里传的是 paths.VEC（固定名 vectors.usearch，
        #   274 MB / 211,261 条）—— 于是 health 报「库 293650 / 向量 211261，缺 82389」，
        #   而实际索引是完整的。
        #
        #   而 key 镜像也跟着错：_keys_path("vectors.usearch") 返回 vectors.keys.json，
        #   而实际镜像在 vectors.1793731092.keys.json。
        #
        #   这是「版本化文件名 + CURRENT 指针」那套机制的一个缺口 ——
        #   VectorIndex._resolve_current() 会解析指针，但 check_index 只拿路径，
        #   绕过了那一层。**同一个机制两处实现，一处跟随指针一处不跟。**
        keys = _rc.load_index_keys(_rc.resolve_current_path(_VEC))
        if keys is not None:
            return set(keys)
    except Exception:
        pass
    try:
        return {r[0] for r in con.execute("SELECT block_id FROM vec_state")}
    except sqlite3.OperationalError:
        return set()


def gc_vec_state(verbose: bool = True) -> dict:
    """清理孤立向量记录 —— 删条目后 vec_state 会留下指向已删块的记录

    为什么不清理就没法靠「重建」修好：
      build_kb_index 是按 vec_state 的镜像做增量编码的，孤立记录会一直
      留在镜像里，所以「不一致 → 重建」这条路走不通，必须先 GC。

    不清理的后果（实测）：
      content_block 62346 vs vec_state 63377 → 1031 条孤立。
      usearch 按【下标】存向量，孤立记录会让索引与库错位，
      检索命中后取不到内容 —— 表现是「少了一部分结果」而不是报错。

    不变量（本项目该显式持有的）：
      ∀ r ∈ vec_state: r.block_id ∈ content_block.id
    """
    from bili_digest import paths
    con = sqlite3.connect(str(paths.DB))
    con.row_factory = sqlite3.Row
    try:
        orphans = [r["block_id"] for r in con.execute(
            "SELECT block_id FROM vec_state "
            "WHERE block_id NOT IN (SELECT id FROM content_block)")]
        if not orphans:
            if verbose:
                print("  孤立向量记录        0  ✓")
            return {"orphans": 0}
        n = 0
        for i in range(0, len(orphans), 500):
            chunk = orphans[i:i + 500]
            cur = con.execute(
                f"DELETE FROM vec_state WHERE block_id IN ({','.join('?' * len(chunk))})",
                chunk)
            n += cur.rowcount
        con.commit()
        if verbose:
            print(f"  清理孤立向量记录    {n} 条（指向已删除的块）")
        return {"orphans": n}
    finally:
        con.close()


def check_kind_partition(verbose: bool = True, kinds=None) -> dict:
    """每个 derived.kind 必须在「导入」或「排除」中恰好出现一次。

    ★ 为什么把这件事放进健康检查（2026-11-11）：

      「某个 derived.kind 该不该导入」这个判断原本只活在两处文字里 ——
      migrate_unify_content.py 的 docstring 散文，和 IMPORT_DERIVED 字典本身。
      代码不读散文，也没有机器对账，于是那份 docstring 先后漂了两次：
      先停在旧状态（缺 seg_summary/growth/audience/material_state），
      后来又被写成「排除 audience」而字典里 audience 一直在 ——
      而且那次看着一致：docstring 数出 6 项，字典也是 6 个成员，
      只是成员完全不同（docstring 把独立表 annotation 算进了 derived.kind）。

      数个数永远对不上，能对上的只有集合关系。

    返回 {"ok": bool, "both": [...], "unmapped": [...], "ghost": [...]}
    """
    from bili_digest.ingest.migrate_unify_content import classify_kinds
    from bili_digest.paths import DB
    from bili_digest.schema.core_schema import connect

    # kinds 可注入 —— 测试要在不碰真实库的前提下验各档。
    # 上一版硬编码 connect(DB)，于是「同一输入喂两处」只能靠外部搭台子
    # （临时改 paths.DB、临时往 EXCLUDE_DERIVED 塞值），而那种验证
    # 落不成测试，下次改动照样会漂。
    if kinds is None:
        con = connect(DB)
        try:
            kinds = {r[0] for r in con.execute("SELECT DISTINCT kind FROM derived")}
        except Exception as e:
            # ★ 「没初始化」和「读失败」必须分开报（2026-11-11）。
            #
            #   两者都让对账跑不起来，但含义相反：
            #     no such table: derived   全新库，derived 还没建过 —— 预期
            #     locked / I/O / readonly  库在那儿但读不出来 —— 故障
            #
            #   而两侧的职责本来就不同，这个差异是【有意】的：
            #     sync_derived    是建库流程的一部分 —— 空库上强行拦会误伤，
            #                     所以它跳过对账继续写
            #     check_index     检查的是【已建好的库】—— 空库上 return 1
            #                     是预期（CI 该红，因为「还没初始化」也得有人知道）
            #   把这句话写在这里，是因为上一版用一句「两侧都不算通过」概括，
            #   那句话把 no such table 这个例外吞掉了，于是差异看起来已经被消除。
            _msg = str(e).lower()
            _empty = "no such table" in _msg
            if verbose:
                if _empty:
                    print("  · derived 表尚未建立（全新库）—— 对账跳过；"
                          "写入侧同样允许，检查侧在已建好的库上才判定")
                else:
                    print("  ✗ derived kind 对账读库失败：%s" % type(e).__name__)
            return {"ok": False, "both": [], "unmapped": [], "ghost": [],
                    "error": type(e).__name__,
                    "not_initialized": _empty}
        finally:
            try:
                con.close()
            except Exception:
                pass

    # 判据只有一份（classify_kinds），这里只负责呈现。
    r = classify_kinds(kinds)
    if verbose:
        if r["both"]:
            print("  ✗ 同时出现在导入和排除：%s" % "、".join(r["both"]))
        if r["unmapped"]:
            print("  ✗ 既没导入也没排除（新 kind 必须二选一）：%s"
                  % "、".join(r["unmapped"]))
        if r["ghost"]:
            print("  · 清单有、这批数据里没有：%s（不是错误，可能还没跑到）"
                  % "、".join(r["ghost"]))
        if r["ok"]:
            print("  ✓ derived kind 二选一覆盖：%d 种全部有归属" % len(kinds))
    return r


def check_block_kind_coverage(verbose: bool = True) -> dict:
    """库里每个 content_block.kind 都必须在 weights.toml 的 kind_weight 里登记。

    ★ 为什么必须有这条（2026-11-25）：

      weights.py 的 REQUIRED_KINDS 是【手写元组】，注释自己写着「漏一个就等于
      悄悄给它 1.0」。而它确实漏过两次：
        · seg_summary（191 条块）—— 从 import_derived 加进来时没同步
        · visual_desc（kb visual 产出）—— 新功能加进来时没同步
      两个都靠 rag_core.KIND_WEIGHT.get(kind, 1.0) 兜到 1.0，
      值碰巧和期望一样，所以【没有任何症状】—— 删掉 toml 里那行也不会报错。

      这和「沉默的默认值是一种隐藏的第二来源」（weights.py）是同一个坑：
      默认值让「忘了登记」和「有意取 1.0」长得一模一样。

      手写清单一定会再漏。这条检查拿【真实库的 DISTINCT kind】反查，
      是唯一能自动发现漏登记的地方。

    返回 {"ok", "unregistered": [...], "ghost": [...]}
      unregistered  库里有块、权重表没有  -> 硬错误（在拿默认值排序）
      ghost         权重表有、库里没块    -> 只告警（功能还没跑，或已清空）
    """
    from bili_digest.paths import DB
    from bili_digest.retrieve.weights import REQUIRED_KINDS
    from bili_digest.schema.core_schema import connect
    con = connect(DB)
    try:
        db = {r[0] for r in con.execute("SELECT DISTINCT kind FROM content_block")}
    except Exception as e:
        if verbose:
            print("  ✗ block kind 对账读库失败：%s" % type(e).__name__)
        return {"ok": False, "unregistered": [], "ghost": [],
                "error": type(e).__name__}
    finally:
        try:
            con.close()
        except Exception:
            pass
    # 三处手写清单都必须覆盖【库里实际出现过的每种 kind】：
    #
    #   权重      REQUIRED_KINDS    漏了 -> 走 KIND_WEIGHT.get(kind, 1.0)
    #   来源层    _PROV_BY_KIND     漏了 -> 走 provenance_of 的兜底 PROV_DERIVED
    #   显示名    _KIND_LABEL       漏了 -> 结果行直接吐库词汇（"visual_desc"）
    #
    # 三处都是「漏了不报错、只是行为悄悄不对」，所以只能靠反查真实库发现。
    # 2026-11-25 实测：visual_desc 三处全漏（权重那次碰巧是 1.0 所以没症状），
    # growth 漏了显示名。加 kind 时没人会记得回来改三张表 —— 这条检查就是替代方案。
    from bili_digest.retrieve.rag_core import _KIND_LABEL
    from bili_digest.schema.types import _PROV_BY_KIND
    tables = (("权重", set(REQUIRED_KINDS), ""),
              ("来源层", set(_PROV_BY_KIND), ""),
              ("显示名", set(_KIND_LABEL), ""))
    problems = {}
    for _name, _tbl, _ in tables:
        _miss = sorted(db - _tbl)
        if _miss:
            problems[_name] = _miss
    unregistered = problems.get("权重", [])
    ghost = sorted(set(REQUIRED_KINDS) - db)
    ok = not problems
    if verbose:
        for _name, _miss in problems.items():
            print("  ✗ %s 清单缺这些 kind（有块但没登记）：%s"
                  % (_name, "、".join(_miss)))
        if ghost:
            print("  · 权重表有、库里暂时没块：%s" % "、".join(ghost))
        if ok:
            print("  ✓ content_block kind 在权重/来源层/显示名三处都登记了：%d 种"
                  % len(db))
    return {"ok": ok, "unregistered": unregistered, "ghost": ghost,
            "problems": problems}


def check_index_drift(verbose: bool = True) -> dict:
    """索引里实际的 key 与主表该索引的块，差多少

    ★ 这是【真正的】孤儿检查（2026-11-04 加）。

      `gc_vec_state()` 查的是「vec_state 里指向已删块的记录」——
      而 vec_state 只是【记账】，它清了不等于索引里的向量没了。
      真正的孤儿是【索引里存在、而主表已删】的那些 key ——
      它们没人指向，占着空间，而且最危险的是：**id 一旦复用，
      旧向量会被当成新块的向量**（那正是 Duplicate keys 的来源）。

      三方关系：
        content_block  主表（该索引的块，排除 subtitle —— 它出池）
        _vec_keys()    索引里实际有哪些 key（读 keys 镜像，唯一可信）
        vec_state      记账（会漂移，不能当判据）

      判据：
        extra   = 索引有、主表没有  -> 孤儿向量（该删）
        missing = 主表有、索引没有  -> 漏索引（该补）
    """
    from bili_digest import paths
    con = sqlite3.connect(str(paths.DB))
    con.row_factory = sqlite3.Row
    try:
        keys = _vec_keys(con)
        if not keys:
            return {"extra": -1, "missing": -1, "note": "读不到索引 key"}
        # 该索引的块：必须用【与 index_chunks 完全相同的过滤】，否则会误报。
        #
        #   第一版只排除了 kind（_EXCLUDED），没排除「无信息块」——
        #   于是报出 5,435 条「漏索引」，而用生产路径同样的 info_len 判据再算，漏索引是 0。
        #   **那是「同一规则两处表示，只维护一处」的第 N 次。**
        from bili_digest.retrieve import rag_core as _rc
        excluded = set(getattr(_rc, "_EXCLUDED", set())) or {"subtitle"}
        _info_len = getattr(_rc, "info_len", None)
        _min_info = getattr(_rc, "MIN_INFO_CHARS", 0)
        should = set()
        for _r in con.execute("SELECT id, kind, text FROM content_block"):
            if _r["kind"] in excluded:
                continue
            # 无信息块不进索引（与 index_chunks 的判据一致）
            if _info_len is not None and _info_len(_r["text"]) < _min_info:
                continue
            should.add(_r["id"])
        extra = keys - should
        missing = should - keys
        if verbose:
            if extra:
                print("  索引孤儿            %d 条（索引有、主表已删）  ✗" % len(extra))
            else:
                print("  索引孤儿            0  ✓")
            if missing:
                print("  漏索引              %d 条（主表有、索引没有）  ✗" % len(missing))
            else:
                print("  漏索引              0  ✓")
        return {"extra": len(extra), "missing": len(missing),
                "extra_sample": sorted(extra)[:5],
                "missing_sample": sorted(missing)[:5]}
    finally:
        con.close()


def check_data_completeness(verbose: bool = True) -> dict:
    """数据完整性抽查 —— 检出「静默降级」的后果

    代码里有 28 处 `except: pass`，多数是合理的可选功能降级：
      tags 抓取失败 → 置空（屏蔽库按 tag 过滤会失效）
      二级评论抓取失败 → 跳过（评论树不完整）
      已有向量索引加载失败 → 从空重建（结果正确但耗时）
    它们不吞「数据丢失」，只吞「增强信息缺失」。
    问题是**吞完没有痕迹，后果无人发现** —— 与其给 28 处加日志（噪音），
    不如在这里把后果查出来。
    """
    con = sqlite3.connect(str(DB))
    con.row_factory = sqlite3.Row

    r = {}

    # ① 有内容块但缺 meta（meta 抓失败会导致标题/时长/UP 缺失）
    r["缺 meta 的条目"] = con.execute(
        "SELECT COUNT(*) FROM item i WHERE EXISTS"
        "(SELECT 1 FROM content_block cb WHERE cb.item_uid=i.uid) "
        "AND NOT EXISTS(SELECT 1 FROM content_block cb WHERE cb.item_uid=i.uid AND cb.kind='meta')"
    ).fetchone()[0]

    # ② 有内容块但完全无评论（评论抓失败或确实没评论）
    r["有内容但无评论的条目"] = con.execute(
        "SELECT COUNT(*) FROM item i WHERE EXISTS"
        "(SELECT 1 FROM content_block cb WHERE cb.item_uid=i.uid "
        "AND cb.kind IN ('subtitle','subtitle_seg','danmaku')) "
        "AND NOT EXISTS(SELECT 1 FROM content_block cb WHERE cb.item_uid=i.uid AND cb.kind='comment')"
    ).fetchone()[0]

    # ③ 弹幕数异常低（可能抓取被截断；B站弹幕通常远多于 10 条）
    r["弹幕<10 条的（可能截断）"] = con.execute(
        "SELECT COUNT(*) FROM (SELECT item_uid, COUNT(*) n FROM content_block "
        "WHERE kind='danmaku' GROUP BY item_uid HAVING n < 10)"
    ).fetchone()[0]

    # ④ 有字幕但没切出段落（seg_boundary 没跑，或跑失败）
    r["有字幕但无段落的"] = con.execute(
        "SELECT COUNT(*) FROM item i WHERE EXISTS"
        "(SELECT 1 FROM content_block cb WHERE cb.item_uid=i.uid AND cb.kind='subtitle') "
        "AND NOT EXISTS(SELECT 1 FROM content_block cb WHERE cb.item_uid=i.uid AND cb.kind='subtitle_seg')"
    ).fetchone()[0]

    # ⑤ 提炼失败痕迹（job_log 里的 fail）
    try:
        r["job_log 失败记录"] = con.execute(
            "SELECT COUNT(*) FROM job_log WHERE status='fail'").fetchone()[0]
    except sqlite3.OperationalError:
        r["job_log 失败记录"] = None

    # ⑥ 已进 knowledge 档但无提炼结果（分级与提炼脱节）
    try:
        r["knowledge 档但无提炼"] = con.execute(
            "SELECT COUNT(*) FROM lifecycle l WHERE l.tier='knowledge' AND NOT EXISTS"
            "(SELECT 1 FROM derived d WHERE d.item_uid=l.item_uid AND d.kind='summary')"
        ).fetchone()[0]
    except sqlite3.OperationalError:
        r["knowledge 档但无提炼"] = None

    # ⑦ 孤儿：uid 缺平台前缀 —— 会让那条内容在检索里【永远匹配不到】
    #
    # 为什么查：annotation 与 content_block 都没有外键约束，写错 uid 不报错。
    # 实测出过一条：add_conclusion 把【裸 BV】写进 annotation（缺 "bilibili:" 前缀），
    # 于是它的块在检索聚合时匹配不到 item 表里的完整 uid ——
    # 那条【人写的批注】就这样静默失效了，而表里看着一切正常。
    # 而批注是库里唯一由人写的内容，失效一条就是丢一条。
    try:
        from bili_digest.paths import PLATFORM as _PF
        pat = _PF + ":%"
        r["孤儿块（uid 缺平台前缀）"] = con.execute(
            "SELECT COUNT(*) FROM content_block WHERE item_uid NOT LIKE ?",
            (pat,)).fetchone()[0]
        r["孤儿批注（uid 缺平台前缀）"] = con.execute(
            "SELECT COUNT(*) FROM annotation WHERE item_uid NOT LIKE ?",
            (pat,)).fetchone()[0]
    except Exception:
        r["孤儿块（uid 缺平台前缀）"] = None
        r["孤儿批注（uid 缺平台前缀）"] = None

    # ⑧ keyword 二部图的覆盖是否过期
    #
    # 为什么要查：这张表被 query_terms（查询词 IDF）与 expand（共现扩展）读，
    # 但【没有任何代码调用 keywords.build】—— 只能手动建，建过一次就再不更新。
    # 2026-10 实测它停在 62063 块时期：只覆盖当前库的 66%，7.6% 的边指向
    # 已不存在的 block_id（keywords.search 会因此返回 null 块）。
    # ★ 原来这里读 `SELECT MIN(n_blocks) FROM keyword`，把「最小词的覆盖块数」
    #   当成「建表时的块数」。那个前提是错的 —— n_blocks 历史上被写成了
    #   「扫描的总块数」（所有词都一样），所以 MIN 恰好等于总块数、差值恒为 0；
    #   修成真实 df 后 MIN 变成 2，差值变成 14 万，于是这里永远报「差 144951 块」。
    #
    #   与 graph/refresh.py 的 keyword_staleness 同源（那处已改成比 meta_kv 基线）。
    #   这里也改成同一口径：与「上次建图时的块数」比增量。
    try:
        _prev = con.execute(
            "SELECT v FROM meta_kv WHERE k='kw_block_total'").fetchone()
        prev = int(_prev[0]) if _prev and _prev[0] else None
        expect = con.execute(
            "SELECT COUNT(*) FROM content_block WHERE kind IN "
            "('subtitle','subtitle_seg','danmaku','comment','meta')").fetchone()[0]
        if prev is None:
            # 没记过基线：只能报「已建图多少块」（COUNT DISTINCT 才是真值）
            n_cov = con.execute(
                "SELECT COUNT(DISTINCT block_id) FROM keyword_block").fetchone()[0]
            r["keyword 已覆盖块"] = n_cov
        else:
            r["keyword 表差多少块"] = max(0, expect - prev)
    except sqlite3.OperationalError:
        r["keyword 表未建"] = None

    # ⑧ 字幕覆盖度不足（末行时间远早于视频时长）
    #
    # 为什么要查：B站的 AI 字幕常常只覆盖前一段（实测有 3 小时课程只抓到
    # 前 8 分钟的字幕）。提炼用的是字幕，覆盖不全意味着提炼只见了局部，
    # 但结果看起来「正常」—— 属于静默降级。
    # 判据：末行 < 时长的一半，且时长 > 3 分钟（短视频不适用）。
    try:
        r["字幕覆盖不足一半"] = con.execute("""
            SELECT COUNT(*) FROM (
              SELECT i.uid, i.duration_sec d, MAX(cb.offset_sec) last
              FROM item i JOIN content_block cb ON cb.item_uid=i.uid
              WHERE cb.kind IN ('subtitle','subtitle_seg') AND i.duration_sec > 180
              GROUP BY i.uid HAVING COUNT(cb.id) > 5
                AND MAX(cb.offset_sec) < i.duration_sec * 0.5
            )""").fetchone()[0]
    except sqlite3.OperationalError:
        r["字幕覆盖不足一半"] = None

    # ⑧ 字幕时间戳超出视频时长（元数据错误）
    #
    # 实测：某个视频的 API duration=130s，而字幕跨度到 1716s ——
    # 是 B站元数据错了（videos=1，单分P）。这类条目「覆盖度」会算出 >100%，
    # 不能用⑦的判据（它看的是 <50%），必须单独查。
    try:
        r["字幕超出视频时长"] = con.execute("""
            SELECT COUNT(*) FROM (
              SELECT i.uid, i.duration_sec d, MAX(cb.offset_sec) last
              FROM item i JOIN content_block cb ON cb.item_uid=i.uid
              WHERE cb.kind IN ('subtitle','subtitle_seg') AND i.duration_sec > 0
              GROUP BY i.uid HAVING MAX(cb.offset_sec) > i.duration_sec * 1.5
            )""").fetchone()[0]
    except sqlite3.OperationalError:
        r["字幕超出视频时长"] = None

    # ⑨ 字幕与其它来源的词重合 —— 已废弃，理由如下（保留记录以免重复尝试）
    #
    # 原本想用「字幕与弹幕/评论的词重合」判断字幕是否串了轨。
    # 实测证明这个判据在中文上无效：
    #   某视频的字幕是手机评测、弹幕却在讨论游戏交通标志，
    #   两者词重合 90 个 —— 但全是通用词（一个/一些/一定/不会/不是/之后…）。
    #   另一个视频同理，重合 237 个，也全是通用词。
    #   即：任意两段中文都有大量重合 → 判据恒不报警，等于没做检查。
    #
    # 这与本项目既有的认知同源（README 记的「绝对相似度阈值不可用」：
    # 归一化空间里任意两段中文余弦相似度都在 0.7~0.9）。要可靠判断主题一致性，
    # 需要去停用词 + 相对排名，成本高于收益。
    #
    # 所以字幕串轨的检出靠两条：
    #   ⑦⑧ 跨度矛盾（可靠，实测检出 11 条）
    #   提炼时由 LLM 发现（prompt 已要求「若字幕与标题明显不符，以标题/弹幕为准」）

    con.close()

    if verbose:
        print("  数据完整性抽查（检静默降级的后果）：")
        for k, v in r.items():
            mark = "✓" if v in (0, None) else "!"
            print(f"    [{mark}] {k:<28} {v}")

    return r


def check_subtitle_duplicate(verbose: bool = True) -> dict:
    """不同条目的字幕【逐字相同】—— 检出抓取层把同一份字幕写到多个条目上

    ★ 2026-11-25 实测（这条一直没人查过）：
        923 个有字幕的条目里，44 组指纹重复、涉及 156 个条目（15%）。
        最大一组 10 个条目共用同一份字幕，末秒只有 40.7~44.5 秒，
        而它们的时长从 61 秒到 5469 秒不等、标题毫无关系
        （雨声 / 兄弟你好羌 / 3D 高斯泼溅 / 叮咚鸡 / JS 杀手…）。

      典型样本：BV17b3Y6QE4D（OneStep 开源）与 BV15r4y1Q7tL（路由器组网）
      字幕指纹完全相同，内容是歌词「♪ Got me miss understood ♪」。
      两条视频和这段歌词都没有关系。

      为什么危险：subtitle_suspect 会按覆盖率把长条目的错字幕判掉
      （5469 秒只覆盖 0.8%），但【短条目】反而会通过 ——
      61 秒的视频挂 40.7 秒字幕 = 67% 覆盖率，判据不报，
      于是拿一段无关歌词去提炼，产出的 key_points 全部是编造。

    判据：同 (条数, 总字数, 末秒) 三元组出现在多个条目 —— 近似同指纹。
    真正巧合需要三条全等，概率极低；实测抽查两条全部逐字相同。

    不自动修：删掉错字幕会让条目变成「无字幕」，而正确字幕要么重抓、
    要么靠 asr —— 那是人的决定，不是检查器的。
    """
    from bili_digest import paths
    con = sqlite3.connect(str(paths.DB))
    con.row_factory = sqlite3.Row

    rows = con.execute(
        "SELECT item_uid, COUNT(*) n, SUM(LENGTH(text)) ch, "
        "       ROUND(MAX(COALESCE(offset_sec,-1)), 1) mx "
        "FROM content_block WHERE kind='subtitle' GROUP BY item_uid").fetchall()
    groups = {}
    for r in rows:
        groups.setdefault((r["n"], r["ch"], r["mx"]), []).append(r["item_uid"])

    dup = {k: v for k, v in groups.items() if len(v) > 1}
    n_items = sum(len(v) for v in dup.values())
    res = {
        "有字幕的条目": len(rows),
        "重复指纹组": len(dup),
        "涉及条目": n_items,
        "最大组": max((len(v) for v in dup.values()), default=0),
    }
    if verbose:
        print(f"  有字幕的条目 {res['有字幕的条目']} · "
              f"重复指纹 {res['重复指纹组']} 组 / 涉及 {n_items} 条"
              f"（最大一组 {res['最大组']} 个）")
        if dup:
            big = max(dup.items(), key=lambda kv: len(kv[1]))
            print(f"    最大一组（n={big[0][0]} 字={big[0][1]} 末秒={big[0][2]}）:")
            for uid in sorted(big[1])[:5]:
                d = con.execute("SELECT duration_sec, title FROM item WHERE uid=?",
                                (uid,)).fetchone()
                print("      %-14s 时长%-6ss %s" % (
                    uid.split(":")[-1], (d["duration_sec"] if d else "?"),
                    ((d["title"] or "")[:26] if d else "")))
    con.close()
    return res


def check_decision_consistency(verbose: bool = True, sample: int = 100000) -> dict:
    """多处判定的一致性 —— 「同一件事在多处各判各的」是本项目反复出现的病

    已发生过并修掉的实例（都是撞见、不是检出）：
      · 算分：score_item vs score_from_prefetch（曾差 0.14）
      · 分级：decide vs sweep（曾 78 条不同）
      · 源权重缺省：一处用中位数、别处用 0.5（曾 4/60 条不一致）
      · 无信息块口径：FTS / 向量 / 检查工具三处（曾数字对不上）

    这个检查把「两条路径是否给同样的答案」变成自动的：任一处改动后，
    跑它就能立刻看到差异，不用等到某个具体现象暴露出来。

    ★ 必须用【全量】样本：滞回（HYSTERESIS）只在分数落在阈值带内的条目上
      起作用，而前 60 条恰好都不在带内 —— 用小样本时，即使真的把
      sweep 的 prev_tier 断掉，检查仍报「一致」（实测如此）。
    """
    from bili_digest.retrieve import rag_core as rc
    from bili_digest.quality import lifecycle as lc
    con = sqlite3.connect(str(DB))
    con.row_factory = sqlite3.Row
    r = {}
    try:
        pf = lc._prefetch(con)
        rules = lc.load_blocklist(con)
        uids = [x["uid"] for x in
                con.execute(f"SELECT uid FROM item LIMIT {int(sample)}")]
        score_diff = []
        for uid in uids:
            a = lc.score_item(con, uid, rules)
            row = con.execute("SELECT * FROM item WHERE uid=?", (uid,)).fetchone()
            if not row or a.get("score") is None:
                continue
            b = lc.score_from_prefetch(dict(row), pf, rules)
            if abs((a.get("score") or 0) - (b.get("score") or 0)) > 1e-6:
                score_diff.append(uid)
        r["算分两路径差异"] = len(score_diff)
        r["算分样本"] = len(uids)

        # 分级两路径：decide（逐条查）vs sweep（预取）。它们曾差 78 条。
        # 注意：这两者【是独立实现】—— 对比才有意义。
        # （先前这里比的是 pf.src_median vs median_weight，而前者就是调后者
        #   得来的，等于比同一个函数的两次调用，永远相等 —— 那是个无效检查，
        #   改一处缺省值它仍报「一致」。）
        try:
            dec = {}
            for uid in uids:
                d = lc.decide(con, uid, apply=False)
                if isinstance(d, dict) and d.get("tier"):
                    dec[uid] = d["tier"]
            sw_res = lc.sweep(con, apply=False, limit=100000, with_uid=True)
            sw_map = sw_res.get("by_uid") or {}
            if sw_map:
                diff = [u for u in dec if sw_map.get(u) and sw_map[u] != dec[u]]
                r["分级两路径差异"] = len(diff)
                r["分级样本"] = len(dec)
            else:
                r["分级两路径差异"] = None      # sweep 未返回逐条结果
        except Exception as e:
            r["分级两路径差异"] = None
            r["分级检查错误"] = f"{type(e).__name__}: {str(e)[:60]}"
    except Exception as e:
        r["error"] = f"{type(e).__name__}: {e}"
    finally:
        con.close()
    if verbose:
        print("\n  判定一致性：")
        d = r.get("算分两路径差异", 0)
        print(f"    算分（score_item vs score_from_prefetch）："
              f"{'✓ 一致' if not d else f'✗ {d} 条不同'}"
              f"（样本 {r.get('算分样本', 0)}）")
        g = r.get("分级两路径差异")
        print(f"    分级（decide vs sweep）："
              f"{'✓ 一致' if g == 0 else (f'✗ {g} 条不同' if isinstance(g, int) else '（无法比对）')}"
              f"（样本 {r.get('分级样本', 0)}）")
        if r.get("分级检查错误"):
            print(f"      {r['分级检查错误']}")
        if r.get("error"):
            print(f"    ✗ {r['error']}")
    return r


def check(verbose: bool = True, migrate: bool = False) -> dict:
    con = sqlite3.connect(str(DB))
    con.row_factory = sqlite3.Row

    # 取 hash 列而不是自己算 —— core_schema 的算法是
    # md5(f"{kind}|{offset_sec}|{seq}|{text}")，自己算 md5(text) 会全都不匹配
    # ⚠ 2026-11-06 TAOCP 审计：原来这一句 `SELECT id, kind, text, hash FROM content_block`
    #   拉**全表 49 万行的 text**（其中 subtitle 占 248,231），再在 Python 里逐行算
    #   `info_len` 过滤 —— 实测这一段加后面 ③ 的比对合计 ~3,800 ms，
    #   而 `check()` 总耗时 5,368 ms。**health 的 72% 在这里。**
    #
    #   而 `text` 只有一个消费者：③ 陈旧向量的 `block_hash(kind, text)` 比对。
    #   而那个比对**只对 vec_state 里已有的块**（237,607 行）做 —— 不是全表。
    #
    #   所以拆两步：
    #     ① `id, kind, hash` 全表（不带 text，SQLite 不读溢出页 —— 快几十倍）
    #     ② `id, kind, text` 只取 vec_state 覆盖到的那些
    rows = con.execute("SELECT id, kind, hash FROM content_block").fetchall()
    _n_all_blocks = len(rows)      # 「全部块」—— 报告里的 blocks 用它，别用过滤后的
    # 排除无信息块：它们本来就不进索引（见 rag_core.MIN_INFO_CHARS），
    # 不排除的话这里会把「正确的不在索引里」报成缺失。
    #
    #   而 info_len 需要 text —— 所以「排除」这一步不能在①做（①没有 text）。
    #   改成：先按「该索引的 kind」过滤（那是便宜的集合运算），
    #   再只对剩下的那份取 text 算 info_len。
    try:
        from bili_digest.retrieve import rag_core as _rg0
        _ex0 = set(getattr(_rg0, "_EXCLUDED", set())) or {"subtitle"}
    except Exception:
        _ex0 = {"subtitle"}
    from bili_digest.retrieve.rag_core import info_len, MIN_INFO_CHARS
    _cand = [r for r in rows if r["kind"] not in _ex0]
    _info_ok = set()
    if _cand:
        # ★ 读 info_len 列（2026-11-06 加的），不再逐行算正则。
        #
        #   列在写入时算好（add_block + 三处直写）。而**老数据是 NULL** ——
        #   用 COALESCE(info_len, -1) 把它们标出来：-1 走下面的逐行兜底。
        #
        #   那让加列成为【可选优化】：新库全走快路径，老库慢但正确。
        #   而回填只是一次性 `--migrate` 的事，不该让每次 health 都付。
        _kinds_keep = sorted({r["kind"] for r in _cand})
        _phk = ",".join("?" * len(_kinds_keep))
        _need_row = []
        for _r in con.execute(
                "SELECT id, COALESCE(info_len, -1) AS il FROM content_block "
                "WHERE kind IN (%s)" % _phk, _kinds_keep):
            if _r["il"] < 0:
                _need_row.append(_r["id"])
            elif _r["il"] >= MIN_INFO_CHARS:
                _info_ok.add(_r["id"])
        # 兜底：只对 NULL 的那些逐行算（老库第一次跑会慢，回填后为 0）
        if _need_row:
            _phn = ",".join("?" * len(_need_row)) if len(_need_row) <= 900 else None
            if _phn:
                for _r in con.execute(
                        "SELECT id, text FROM content_block WHERE id IN (%s)" % _phn,
                        _need_row):
                    if info_len(_r["text"] or "") >= MIN_INFO_CHARS:
                        _info_ok.add(_r[0])
            else:
                _want_ids = set(_need_row)
                for _r in con.execute(
                        "SELECT id, text FROM content_block WHERE kind IN (%s)" % _phk,
                        _kinds_keep):
                    if _r[0] in _want_ids and info_len(_r["text"] or "") >= MIN_INFO_CHARS:
                        _info_ok.add(_r[0])
    rows = [r for r in _cand if r["id"] in _info_ok]
    # text 只在 ③ 用，而 ③ 只对 vec_state 覆盖到的块比 —— 所以这里不带 text，
    # 需要时按 id 单独取（见 ③）。
    by_id = {r["id"]: (r["kind"], r["hash"], None) for r in rows}
    kinds = {}
    for r in rows:
        kinds[r["kind"]] = kinds.get(r["kind"], 0) + 1

    keys = _vec_keys(con)

    # ① 总体
    #
    # 「漏索引」的基准必须是【该索引的块】—— 不是「全部块」。
    # 否则 subtitle（出池）永远算「缺」，而它本来就不该进索引：
    # 实测 248,231 条 subtitle 让整条报告永远显示 ✗ 不一致，
    # 而那会把「真的漏了」和「本来就该出池」混成同一个信号。
    from bili_digest.retrieve import rag_core as _rg
    _ex_now = set(getattr(_rg, "_EXCLUDED", set())) or {"subtitle"}
    _want = {bid for bid, (k, _h, _t) in by_id.items() if k not in _ex_now}
    missing = sorted(_want - keys)               # 库里该索引、索引没有
    orphan = sorted(keys - _want)                # 索引有、但库里已删或不该索引

    # ② 按 kind 统计缺失
    miss_by_kind = {}
    for bid in missing:
        k = by_id[bid][0]
        miss_by_kind[k] = miss_by_kind.get(k, 0) + 1

    # ③ 文本变更检测（向量过期）—— 比对库里的 hash 列
    stale = []
    try:
        # ★ 判据要落在【文本层】，不能直接用 block_hash ——
        #   block_hash 的输入是 (kind, text, offset_sec, seq)，
        #   而向量只由 text 决定。实测撞到过：回填了 536 条 subtitle_seg 的
        #   hash（把它们统一到 block_hash 的公式，text 一字未动），
        #   结果这里报「文本已变但向量未更新 536」—— 纯误报。
        #
        #   所以比较的是「文本指纹」：block_hash(kind, text)（不带 offset/seq）。
        #   若 vec_state 里没有这一列（老记录），则不据它判断（保守跳过，
        #   宁可漏报也不误报 —— 误报会让人去跑不必要的全量重建）。
        # ⚠ 只读约定（2026-11-06 TAOCP 审计）：
        #
        #   `check()` 是**审计**函数，被 `kb health` 和 MCP 都会调。
        #   而它此前在这里 `ALTER TABLE`、在下面 `executemany UPDATE` + `commit()` ——
        #   **审计动作产生写**。那违反「只读命令不改变状态」这条不变量，
        #   而它的后果很具体：一次 health 会把 14 万行 vec_state 全改一遍。
        #
        #   现在：迁移只在 `migrate=True` 时做（CLI 的显式 `--migrate` 才传），
        #   默认路径只【报告】列缺失并给出该跑什么命令。
        cols = [r[1] for r in con.execute("PRAGMA table_info(vec_state)")]
        if "text_hash" not in cols and migrate:
            try:
                con.execute("ALTER TABLE vec_state ADD COLUMN text_hash TEXT")
                con.commit()
                cols.append("text_hash")
            except sqlite3.OperationalError:
                pass
        elif "text_hash" not in cols:
            # 只读模式下不迁移，但要让人知道这一项现在是瞎的
            return {"ok": False, "state": "WARN",
                    "detail": "vec_state.text_hash 列缺失 —— 陈旧向量检查不生效",
                    "hint": "跑 python -m bili_digest.quality.check_index --migrate"}

        # 回填 text_hash。
        #
        # 这一列是上面 ALTER TABLE 加的，但 rag_core 的写入路径此前只写
        # (block_id, hash, indexed_at) —— 于是 144253 行全是 NULL，
        # 而下面那句 if not cur: continue 把它们全部跳过：
        # 这个检查从未生效过。
        #
        # 回填不需要重新嵌入：text_hash 就是 block_hash(kind, text)，纯 MD5。
        if "text_hash" in cols and migrate:
            from bili_digest.schema.core_schema import block_hash as _bh
            _miss = con.execute(
                "SELECT COUNT(*) FROM vec_state WHERE text_hash IS NULL").fetchone()[0]
            if _miss:
                _pairs = [(r[0], r[1], r[2]) for r in con.execute(
                    "SELECT v.block_id, b.kind, b.text FROM vec_state v "
                    "JOIN content_block b ON b.id = v.block_id "
                    "WHERE v.text_hash IS NULL")]
                con.executemany(
                    "UPDATE vec_state SET text_hash=? WHERE block_id=?",
                    [(_bh(k, t), bid) for bid, k, t in _pairs])
                con.commit()
        if "text_hash" in cols:
            from bili_digest.schema.core_schema import block_hash as _bh
            vs = {r["block_id"]: r["text_hash"] for r in
                  con.execute("SELECT block_id, text_hash FROM vec_state")}
            # 只对【有指纹】的块取 text —— 那正是 vs 的键集（237,607），
            # 而不是全表（492,909）。这是 2026-11-06 那次「拆两步取数」的下半：
            # 上半把 text 从 by_id 里拿掉了，这里按需补回，且范围收窄到 vs。
            # 同样不传 id 列表（上限问题）—— 用 join 一步拿「有向量的块的 text」
            _txt = {}
            for _r in con.execute(
                    "SELECT b.id, b.text FROM content_block b "
                    "JOIN vec_state v ON v.block_id = b.id "
                    "WHERE v.text_hash IS NOT NULL"):
                _txt[_r[0]] = _r["text"] or ""
            for bid, cur in vs.items():
                if not cur:
                    continue          # 老记录没指纹 → 跳过（不误报）
                k = by_id[bid][0] if bid in by_id else None
                if k is None:
                    continue          # 索引里有、库里没了（孤儿，已在上面报过）
                if cur != _bh(k, _txt.get(bid, "")):
                    stale.append(bid)
    except sqlite3.OperationalError:
        pass

    # ④ FTS
    #
    # ★ 只比对行数【不够】：fts_search 一度因为一个错误的列名（LENGTH(text)
    #   而 block_fts 没有 text 列）而恒返回空，而这里的行数一直显示一致 ——
    #   索引在、查询全空，没人发现。所以再加一项「真的能查到吗」：
    #   用几个高频词做一次实际检索，至少得有一条命中。
    try:
        fts_n = con.execute("SELECT COUNT(*) FROM block_fts").fetchone()[0]
    except sqlite3.OperationalError:
        fts_n = None

    fts_works = None
    if fts_n:
        try:
            from bili_digest.retrieve import rag_core as rc
            probe = con.execute(
                "SELECT tok FROM block_fts LIMIT 1").fetchone()
            word = (probe[0] if probe else "") or ""
            if word:
                fts_works = len(rc.fts_search(con, word, 3)) > 0
            else:
                fts_works = False
        except Exception:
            fts_works = False

    con.close()

    report = {
        "blocks": _n_all_blocks, "kinds": kinds,
        "vec": len(keys),
        "missing": len(missing), "missing_by_kind": miss_by_kind,
        "orphan": len(orphan), "stale": len(stale),
        "fts": fts_n,
        "fts_works": fts_works,
        "consistent": not missing and not orphan and not stale,
    }

    if verbose:
        print(f"  content_block   {report['blocks']}")
        # 只列「该索引的」kind —— subtitle 这类出池的不参与核对。
        # 否则会打出「subtitle 248231 ✗ 缺 248231」，而它本来就不该进索引。
        # 那是我修 rebuild 之后踩到的：向量索引与库对齐了，
        # 而这行输出还说「缺 248231」，看起来像重建没生效。
        _ex_now = set(getattr(rc, "_EXCLUDED", set())) or {"subtitle"}
        for k, n in sorted(kinds.items(), key=lambda x: -x[1]):
            if k in _ex_now:
                print(f"    {k:<16} {n:>6}  — 出池（不参与核对）")
                continue
            m = miss_by_kind.get(k, 0)
            flag = f"  ✗ 缺 {m}" if m else "  ✓"
            print(f"    {k:<16} {n:>6}{flag}")
        print(f"  向量索引        {report['vec']}")
        if missing:
            print(f"    ✗ 库里有但索引没有：{len(missing)}"
                  f"（按类型 {miss_by_kind}）")
        if orphan:
            print(f"    ✗ 索引有但库里没有：{len(orphan)}（应重建）")
        if stale:
            print(f"    ✗ 文本已变但向量未更新：{len(stale)}")
        if fts_n is not None:
            # 基准是 report["vec"]（该索引的块数），不是 report["blocks"]（全部块）。
            # 拿全部块比会永远 ✗ —— 因为出池的行本来就不该在 FTS 里。
            flag = "✓" if fts_n == report["vec"] else "✗"
            extra = ""
            if fts_works is False:
                extra = "  ★ 但实际查不到任何结果（fts_search 失效）"
            elif fts_works is True:
                extra = "（实查可用）"
            print(f"  FTS 索引        {fts_n}  [{flag}]{extra}")
        print(f"\n  {'✓ 一致' if report['consistent'] else '✗ 不一致 —— 跑 build_kb_index.py 重建'}")

    return report


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="索引一致性 + 数据完整性检查")
    ap.add_argument("--fix", action="store_true", help="索引不一致时自动重建")
    ap.add_argument("--gc", action="store_true", help="清理孤立向量记录（重建前置）")
    ap.add_argument("--data", action="store_true", help="只看数据完整性")
    a = ap.parse_args()

    if a.gc:
        print("  清理孤立向量记录：")
        gc_vec_state()

    if not a.data:
        r = check()
        check_decision_consistency()
    else:
        r = {"consistent": True}

    print()
    check_data_completeness()

    # 字幕跨条目复用（2026-11-25）：44 组 / 156 条。只报告，不修 ——
    # 删错字幕会让条目变成「无字幕」，重抓还是靠 asr 是人的决定。
    print()
    _dup = check_subtitle_duplicate()
    if _dup.get("涉及条目"):
        _dup_failed = True

    # ★ 接上 kind 二选一（2026-11-11）。此前 check_kind_partition 写好了
    #   却全库 0 调用点 —— 「能抛」和「一定会被跑到」是两件事，
    #   而项目已经踩过两次 0 调用点（core_schema.ensure 那次）。
    #   both / unmapped 是硬错误（任何库上都不该出现），ghost 只告警。
    print()
    # 内容层（content_block.kind vs weights.toml 的 kind_weight）——
    # 与上面派生层（derived.kind vs IMPORT/EXCLUDE_DERIVED）是两张不同的对账：
    # 派生层管「提炼结果该不该进内容块」，内容层管「进了内容块的有没有权重」。
    _kc = check_block_kind_coverage()
    print()
    _kp = check_kind_partition()
    if not _kp.get("ok"):
        # 不影响 r["consistent"]（那是索引一致性），但要影响退出码 ——
        # 只 print 一行的报告式检查，容易被 budget 检查路径忽略，故不计入失败计数。
        _kp_failed = True
    else:
        _kp_failed = False

    if a.fix:
        # 顺序不能反：先 GC 再重建。
        # 孤立记录不清掉，重建也只是把它们照原样镜像一遍（见 gc_vec_state 说明）。
        print("\n  先清理孤立向量记录…")
        g = gc_vec_state()
        if not r.get("consistent") or g.get("orphans"):
            print("\n  重建索引…")
            import subprocess
            rc = subprocess.run([sys.executable, "-m", "bili_digest.tools.build_kb_index"],
                                cwd=str(paths.HERE))
            if rc.returncode == 0:
                print("\n  重建后复检：")
                r2 = check()
                print(f"\n  {'✓ 已修复' if r2['consistent'] else '✗ 仍不一致'}")
    # kind 划分错误（both/unmapped）影响退出码 —— 那是结构错误，
    # 和索引不一致同级：CI / 人一眼能看见。
    if _kp_failed:
        print("\n  ✗ derived kind 划分有错误，见上面的 ✗ 行")
        return 1
    # 字幕跨条目复用也进退出码：它是【数据错误】而不是「质量欠佳」——
    # 拿错字幕提炼出的要点全部是编造，和索引不一致同级。
    if _dup_failed:
        print("\n  ✗ 有 %d 个条目的字幕与其他条目逐字相同（抓取层串数据），见上面的分组"
              % _dup.get("涉及条目", 0))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
