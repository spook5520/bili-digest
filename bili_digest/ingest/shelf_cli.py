#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""收藏夹对齐检查 —— 回答「收藏夹里有什么是本地库还没有的」

分工：
  · 联网同步收藏夹到 shelf.db 由 bili_shelf.do_folders / do_sync 负责
  · 订阅合集由 subscriptions 负责（只记更新状态，不抓整季视频）
  · 本模块做**比对与提醒**：shelf.db 里允许进库的来源（见 source_policy）
    中、knowledge.db 没有的条目；以及订阅合集有没有更新。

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
    """允许进库的来源（收藏夹 / 稍后再看 / 专栏 / 私信）里、本地库没有的条目。

    ★ 合集不参与（2026-11-28）：合集只保留「我订阅的」那几行，
      不写成员关系、不整季提炼。所以这里只认 source_policy.is_ingest_source
      为真的来源；没有 membership 的孤儿、只在合集里的条目都不报。

    ★ 必须过滤 blocklist（2026-11-25 实测）：
      `purge --up` 只删本地，不取消 B站收藏。删完之后收藏夹里还在，
      于是这里判定「本地没有」→ 每一轮都当新增报出来 —— 删过的东西会一直回来。
      blocklist 是唯一能表达「这条我知道，但我不要」的地方。
      实测：删掉某个 UP 的 7 条后，shelf-watch 一轮报了 7 条「收藏夹新增」。

    用 is_blocked 而不是自己比字符串：它已经处理了 video / up / partition /
    keyword / tag 五类规则，自己写一遍只会漏掉其中几类。
    """
    from bili_digest.ingest import source_policy as sp

    mems: dict[str, list] = {}
    for bvid, fid in con.execute("select bvid, folder_id from membership"):
        mems.setdefault(bvid, []).append(fid)
    ingest_bvids = {b for b, fs in mems.items()
                    if any(sp.is_ingest_source(f) for f in fs)}
    rows = con.execute(
        "select bvid, title, upper, pubtime, duration, fav_time, upper_mid from video"
        " order by fav_time desc"
    ).fetchall()
    out = []
    for b, t, u, p, d, f, mid in rows:
        if b in known:
            continue
        if b not in ingest_bvids:
            continue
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


def _sync_all(cred, sync_stat: dict) -> str:
    """收藏夹 / 稍后再看 / 专栏 / 订阅合集。返回风控暂停说明（空串表示没暂停）。

    stdout 是 JSON 通道，所有进度打印都改走 stderr —— do_folders 等函数会
    直接 print，不重定向会让调用方解析失败。
    """
    import contextlib
    from bili_digest.ingest import bili_shelf as bs
    from bili_digest.ingest import subscriptions as subs

    # 自动同步覆盖的来源：
    #   收藏夹    「我存了，可能看」   → do_sync（folder_id 为正）
    #   稍后再看  「我打算看，还没看」 → sync_toview（folder_id=-1）
    #   专栏      「我读过的长文」     → sync_up_articles（folder_id=-2）
    #   私信视频  「别人发我的」       → inbox_cli.record_share（folder_id=-3）
    #   订阅合集  「我订阅的整季包」   → sync_subscribed_seasons（只记更新）
    #
    # 合集不再是「按库里出现最多的 30 个 UP 拉他们全部合集」：
    # 那是 UP 的整季包，不是用户的选择（实测一次同步拉进 244 个合集 /
    # 7703 条关系，其中用户真收藏的只有 3 条）。现在只取用户订阅的那批，
    # 且只写 folder 一行（作者 / 类型 / 条数 / 最后更新时间）。
    #
    # 专栏仍按库里前 TOP_UPS 个 UP 取：全集可能上千个 UP，全跑一遍会把一次
    # 同步变成几十分钟的节流请求。
    TOP_UPS = 30
    paused = ""
    with contextlib.redirect_stdout(sys.stderr):
        bs.do_folders(cred)
        bs.do_sync(cred, None)
        con = bs.connect()
        try:
            th = bs.Throttle()
            try:
                bs.sync_toview(cred, con, th)
                mids = [str(r[0]) for r in con.execute(
                    "SELECT upper_mid, COUNT(*) n FROM video "
                    "WHERE upper_mid IS NOT NULL AND upper_mid > 0 "
                    "GROUP BY upper_mid ORDER BY -n LIMIT ?", (TOP_UPS,))]
                if mids:
                    bs.sync_up_articles(cred, con, mids, th)
                # 订阅合集属于用户自己的账号：机器人账号的收藏/订阅不算。
                # KB_BILI_SUB_ENV 可指向用户账号的 env 文件（多个用 ; 分隔）。
                sync_stat.update(subs.sync_subscribed_accounts(con, th))
            except bs.SyncPaused as e:
                # 风控暂停不是失败：已抓到的都已 commit，本轮到此为止，
                # 下一轮继续。若不区分，superagent 会当 error 报红。
                paused = str(e)
                print("  [paused] " + paused, file=sys.stderr)
        finally:
            con.close()
    return paused


def cmd_new(args) -> int:
    from bili_digest.ingest import bili_shelf as bs
    from bili_digest.ingest import subscriptions as subs
    from bili_digest import paths

    sync_stat: dict = {}
    paused = ""
    if args.sync:
        paused = _sync_all(bs.load_credential(), sync_stat)

    con = bs.connect()
    try:
        known = _kb_ids(paths.DB)
        # 屏蔽规则从 knowledge.db 读（shelf.db 里没有这张表）
        rules = None
        try:
            from bili_digest.schema.core_schema import load_blocklist
            _kb = sqlite3.connect(str(paths.DB))
            try:
                rules = load_blocklist(_kb)
            finally:
                _kb.close()
        except Exception:
            rules = None
        found = missing(con, known, args.limit, rules)
        total = con.execute("select count(*) from video").fetchone()[0]
        info = subs.summary(con)
        updates = subs.pending_updates(con)
        out = {
            "shelf": total,
            "known": len(known),
            "missing": len(found),
            "items": found,
            "synced": bool(args.sync),
            # 订阅合集只做更新提醒：不改「哪些条目该提炼」的判定。
            "subscribed": info["subscribed"],
            "collection_kinds": info["kinds"],
            "collection_accounts": info["accounts"],
            "collection_updates": updates,
        }
        if args.sync:
            out["paused"] = paused
            # 合集已不再整季同步，gaps 现只为旧消费者保留空列表。
            out["gaps"] = []
            if sync_stat:
                out["subscription_sync"] = {
                    k: sync_stat.get(k) for k in
                    ("accounts", "subscribed", "new", "removed", "dead",
                     "members_cleared")}
        # --triage 才带分级（要另开 knowledge.db 查 lifecycle，默认不做无谓开销）
        if getattr(args, "triage", False):
            out["triage"] = _triage(paths.DB)
        print(json.dumps(out, ensure_ascii=False))
        # 打印成功之后才清标记：报告没送出去时，下一轮还会带着这批更新。
        if updates:
            n = subs.clear_updates(con, [u["season_id"] for u in updates])
            print(f"  [collection] 已报告 {n} 条订阅合集更新", file=sys.stderr)
    finally:
        con.close()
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
