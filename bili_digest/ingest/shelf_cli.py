#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""收藏夹对齐检查 —— 回答「收藏夹里有什么是本地库还没有的」

分工：
  · 联网同步收藏夹到 shelf.db 由 bili_shelf.do_folders 负责（带自适应节流）
  · 本模块只做**比对**：shelf.db 里允许进库的来源（见 source_policy）、
  knowledge.db 没有的，就是落后于收藏夹的部分；搬运 UP 的合集不算。

用法：
  python -m bili_digest.ingest.shelf_cli new            # 只比对，不联网
  python -m bili_digest.ingest.shelf_cli new --sync     # 先同步再比对（慢，要节流）
"""
import argparse
import json
import sqlite3
import sys


def _utf8() -> None:
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")


def _kb_ids(kb_path) -> set:
    """本地库认识的 bvid。item.item_id 是 bvid，platform 区分来源。"""
    con = sqlite3.connect(str(kb_path))
    try:
        return {r[0] for r in con.execute("select item_id from item where platform='bilibili'")}
    finally:
        con.close()


def shelf_ids(con: sqlite3.Connection) -> set:
    return {r[0] for r in con.execute("select bvid from video")}


def missing(con: sqlite3.Connection, known: set, limit: int = 0, rules: dict | None = None) -> list:
    """搬运 UP 的合集之外、本地库没有的条目，按收藏时间倒序（新的先看）。

    ★ 搬运 UP 的合集不进这个队列（2026-11-28）：第一版把全部合集都挡了，
      用户追问「你一刀切了吗」—— 实测只有搬运 UP 的合集该挡，音乐 / 游戏 /
      原创向的合集照常报。判据见 source_policy.mirror_ups（标题带
      「| 原频道名」的占比；live 实测搬运 UP 83.3%，其他 UP 最高 1.8%）。
      用户亲手收藏的条目无论作者是谁都照常报 —— 包括那 3 条。
      判据在 source_policy（唯一真源），不在本函数里另写一套。

    ★ 必须过滤 blocklist（2026-11-25 实测）：
      `purge --up` 只删本地，不取消 B站收藏。删完之后收藏夹里还在，
      于是这里判定「本地没有」→ 每一轮都当新增报出来 —— 删过的东西会一直回来。
      blocklist 是唯一能表达「这条我知道，但我不要」的地方。
      实测：删掉某个 UP 的 7 条后，shelf-watch 一轮报了 7 条「收藏夹新增」。

    用 is_blocked 而不是自己比字符串：它已经处理了 video / up / partition /
    keyword / tag 五类规则，自己写一遍只会漏掉其中几类。
    """
    from bili_digest.ingest import source_policy as sp

    # bvid → 它的全部来源 folder；用「有没有非合集来源」区分「用户收藏过」
    # 与「只在合集里」。没有 membership 的孤儿不算任何来源。
    mems = {}
    for bvid, fid in con.execute("select bvid, folder_id from membership"):
        mems.setdefault(bvid, []).append(fid)
    ingest_bvids = {b for b, fs in mems.items()
                    if any(sp.is_ingest_source(f) for f in fs)}
    mirror = sp.mirror_ups(con)
    rows = con.execute(
        "select bvid, title, upper, pubtime, duration, fav_time, upper_mid from video"
        " order by fav_time desc"
    ).fetchall()
    out = []
    for b, t, u, p, d, f, mid in rows:
        if b in known:
            continue
        if b not in mems:
            continue
        if b not in ingest_bvids and str(mid) in mirror:
            continue          # 只在搬运 UP 的合集里
        if rules:
            from bili_digest.schema.core_schema import is_blocked
            hit, _why = is_blocked(rules, item_id=b, author_uid=str(mid or ""))
            if hit:
                continue
        out.append({"bvid": b, "title": t or "", "upper": u or "",
                    "pubtime": p, "duration": d, "fav_time": f})
    return out[:limit] if limit else out


def _triage(kb_path) -> dict:
    """分级结果 —— 回答「哪些该提炼、哪些该扔」，而不是只对账。

    ★ 为什么这个函数存在（2026-11-25）：
      shelf-watch 此前的报告是「收藏夹与库一致（收藏夹 2244 条，库 2368 条）」。
      数字没错，但**对 superagent 毫无用处** —— 它不知道哪条该动。
      而 lifecycle 早就在算分级（KEEP_THRESHOLD=0.55 / DISCARD_THRESHOLD=0.18、
      迟滞、成本不对称、冗余替代），结论一直躺在 lifecycle 表里没人读。

      对照 MoonDigest 的定位：「收藏了却没看的视频，用 AI 帮你读完、整理好，
      **挑出真正要看的**」。挑拣才是价值，对账不是。

    返回三件事，每件都对得上一个可执行动作：
      need_distill  knowledge 档但没有 summary → 该跑 derive
      cache_lowest  分数最低的 cache 条目       → 该考虑清掉
      tiers         各档条数                    → 全景
    """
    con = sqlite3.connect(str(kb_path), timeout=20)
    try:
        tiers = {r[0]: r[1] for r in
                 con.execute("SELECT tier, COUNT(*) FROM lifecycle GROUP BY tier")}
        # knowledge 档却没有 summary 的 —— 这是「标为该读、实际没提炼」
        need = con.execute("""
            SELECT COUNT(*) FROM lifecycle l
            WHERE l.tier='knowledge'
              AND NOT EXISTS(SELECT 1 FROM derived d
                             WHERE d.item_uid=l.item_uid AND d.kind='summary')
            """).fetchone()[0]
        # cache 里分数最低的几条 —— 只是候选，不是删除指令。
        #
        # ★ 必须排除 canary: —— 金丝雀探针是 health 用来验「请求成功但结果空」
        #   的那条假条目（lifecycle 里 score=0.172、tier=cache）。它天然是
        #   最低分，会稳定排在第一位。若有人照这份清单清 cache，
        #   第一个被删的就是它，而删掉之后 health 的金丝雀检查会静默失效
        #   —— 那是「体检仪器把自己删了」。
        # ★ 只报【真的低于 DISCARD_THRESHOLD】的，不要报「分数最低的几条」。
        #
        #   第一版报的是 cache 里 score 最低的 5 条，标题叫 cache_lowest ——
        #   但实测 cache 的分数区间是 0.1716..0.4283，DISCARD_THRESHOLD 是 0.18，
        #   也就是说那 5 条【全都高于阈值、本来就不该丢】。
        #   其中最低的一条是一条技术教程（0.203）——
        #   那是用户真在学的方向。
        #
        #   把「最低分」当「可清理」报出去，等于制造「有东西该删」的假象，
        #   而人照它删就会误伤。lifecycle 的规则本来就是
        #   「低于阈值【且】有替代才丢」，这条也得照同一套判据。
        from bili_digest.quality.lifecycle import DISCARD_THRESHOLD as _DT
        disc = [{"uid": r[0], "score": round(r[1] or 0, 3),
                 "title": (r[2] or "")[:56]}
                for r in con.execute("""
                    SELECT l.item_uid, l.score, i.title
                    FROM lifecycle l LEFT JOIN item i ON i.uid=l.item_uid
                    WHERE l.score < ?
                      AND l.tier != 'discarded'
                      AND l.item_uid NOT LIKE 'canary:%'
                    ORDER BY l.score ASC LIMIT 10""", (_DT,))]
        # 已丢弃的不再催：它们已经过了这道闸，报出来是重复劳动（实测那 7 条
        # 一直在 discarded 档，却天天出现在「低于丢弃阈值」里）。
        # 判卷：gate 的四档结论比「各档多少条」有用 —— 后者只说有多少，前者说其中多少条站得住。
        # 只读（apply 要人点头），并且包在 try 里：判卷比计数慢，它失败不该让整份 triage 丢掉。
        try:
            from bili_digest.quality.gate import plan as _gate_plan
            # gate 按列名读行（row["verdict"]），这条连接默认给的是元组 —— 不设 row_factory
            # 会抛 TypeError，而 try 会把整个判卷吞成 {}（实测踩过）。用完还原，
            # 别的读者仍按位置取。
            saved_factory = con.row_factory
            con.row_factory = sqlite3.Row
            try:
                verdicts = _gate_plan(con, "knowledge").get("verdicts") or {}
            finally:
                con.row_factory = saved_factory
        except Exception:
            verdicts = {}
        return {"tiers": tiers, "need_distill": need, "discardable": disc,
                "verdicts": verdicts}
    except Exception as e:
        return {"error": "%s: %s" % (type(e).__name__, str(e)[:80])}
    finally:
        con.close()


def cmd_new(args) -> int:
    from bili_digest.ingest import bili_shelf as bs
    from bili_digest import paths

    if args.sync:
        # do_folders 会打印进度（"共 N 个收藏夹…"）。stdout 是 JSON 通道，任何打印都会
        # 让调用方解析失败（实测：shelf_cli stdout is not JSON）。进度改走 stderr。
        import contextlib
        import sys as _sys
        cred = bs.load_credential()
        # ★ --sync 必须真的同步内容，不能只刷文件夹元数据（2026-11-25 修）。
        #
        #   原先这里只调 do_folders()，而它只做 list_folders + 写 folder 表 ——
        #   一个视频都不拉。于是这个开关名叫 sync，实际只是刷新"每个收藏夹有几个"。
        #   实证：shelf.db 的 membership 里没有任何 folder_id=-1 的行，
        #   而 -1 就是「稍后再看」的固定 id —— 说明稍后再看从未被同步过。
        #
        #   四个来源都要覆盖，它们是不同的意图强度：
        #     收藏夹    「我存了，可能看」   → do_sync（folder_id 为正）
        #     稍后再看  「我打算看，还没看」 → sync_toview（folder_id=-1）
        #     视频合集  「同一个 UP 的系列」 → sync_seasons（folder_id 为负的合集 id）
        #     专栏      「我读过的长文」     → sync_up_articles（folder_id=-2）
        #     私信视频  「别人发我的」       → inbox_cli.record_share（folder_id=-3）
        #
        #   后两个此前【没有任何调用方】：sync_seasons 在 bili_shelf.py:824、
        #   sync_up_articles 在 :687，而 build_context_index.py:158 那句
        #   「收藏夹 / 稍后再看 / 视频合集 / 专栏四种来源」里，后两种一直是空的。
        #
        #   ★ UP 名单从库里已有的 upper_mid 取，而不是另外维护一份：
        #     库里的视频是用户自己收的，出现次数即「关注度」，这比让用户再填一次
        #     名单更准。只取前 TOP_UPS 个 —— 全集可能上千个 UP，全跑一遍
        #     会把一次同步变成几十分钟的节流请求。
        TOP_UPS = 30
        with contextlib.redirect_stdout(_sys.stderr):
            bs.do_folders(cred)
            bs.do_sync(cred, None)
            _con = bs.connect()
            paused = ""
            # 合集对账缺口。sync_seasons 只有在 max_per_season=0 时才会比对
            # 「接口声明的 total」与「实际拿到的 got」，并把差异记进 stat["gaps"]；
            # 那些条目此前只 print 到 stderr，而 superagent 成功时丢弃 stderr。
            gaps = []
            try:
                _thr = bs.Throttle()
                bs.sync_toview(cred, _con, _thr)
                mids = [str(r[0]) for r in _con.execute(
                    "SELECT upper_mid, COUNT(*) n FROM video "
                    "WHERE upper_mid IS NOT NULL AND upper_mid > 0 "
                    "GROUP BY upper_mid ORDER BY -n LIMIT ?", (TOP_UPS,))]
                if mids:
                    bs.sync_up_articles(cred, _con, mids, _thr)
                    # ★ max_per_season 必须是 0（2026-11-28）。
                    #
                    #   它原本传 50，而 sync_seasons 里 if max_per_season and got >=
                    #   max_per_season: break —— 第一页（约 60 条）就触发截断。更糟的是
                    #   对账那行是 if total and not max_per_season and got < total，条件
                    #   互斥，所以「声明 885 实有 60」从来不会被报出来。
                    #
                    #   下一轮也不会补：sync_seasons 里 page, got = 1, 0 无断点续传，
                    #   每轮从第一页重来，INSERT OR REPLACE 写回同一批。实测 207 个合集
                    #   全部精确停在 60，私人收藏 885 条只进来 60（6.8%），古风蓮蓮 217
                    #   条一条没有。
                    #
                    #   慢的部分由 SyncPaused 兜底：已抓的都已 commit，风控暂停时本轮
                    #   到此为止，下一轮接着拉。
                    _seasons = bs.sync_seasons(cred, _con, mids, max_per_season=0, throttle=_thr)
                    gaps.extend((_seasons or {}).get("gaps") or [])
            except bs.SyncPaused as e:
                # ★ 风控暂停不是失败（2026-11-25）。已抓到的都已 commit，
                #   本轮到此为止，下一轮（intervalDays=1）继续。
                #   如果不区分，superagent 会把它当 error 报红，
                #   而实际只是「B站让我们歇会儿」。
                paused = str(e)
                print("  [paused] " + paused, file=_sys.stderr)
            finally:
                _con.close()

    con = bs.connect()
    try:
        known = _kb_ids(paths.HERE / "knowledge.db")
        # 屏蔽规则从 knowledge.db 读（shelf.db 里没有这张表）
        rules = None
        try:
            from bili_digest.schema.core_schema import load_blocklist
            _kb = sqlite3.connect(str(paths.HERE / "knowledge.db"))
            try:
                rules = load_blocklist(_kb)
            finally:
                _kb.close()
        except Exception:
            rules = None
        found = missing(con, known, args.limit, rules)
        total = con.execute("select count(*) from video").fetchone()[0]
    finally:
        con.close()
    out = {
        "shelf": total,
        "known": len(known),
        "missing": len(found),
        "items": found,
        "synced": bool(args.sync),
    }
    if args.sync:
        out["paused"] = paused
        # 前 5 个缺口足够说明问题，全量会让一次 JSON 输出变成几百行。
        out["gaps"] = [{"season": g[0], "page": g[1], "error": g[2]} for g in gaps[:5]]
    # --triage 才带分级（要另开 knowledge.db 查 lifecycle，默认不做无谓开销）
    if getattr(args, "triage", False):
        out["triage"] = _triage(paths.HERE / "knowledge.db")
    print(json.dumps(out, ensure_ascii=False))
    return 0


def main() -> int:
    _utf8()
    ap = argparse.ArgumentParser(description="Is the local library behind the Bilibili shelf?")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("new", help="shelf entries the local library does not have")
    p.add_argument("--sync", action="store_true", help="refresh shelf.db first (slow: throttled)")
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--triage", action="store_true",
                   help="附带分级结果（哪些该提炼、哪些可清）")
    p.set_defaults(func=cmd_new)
    a = ap.parse_args()
    return a.func(a) or 0


if __name__ == "__main__":
    sys.exit(main())
