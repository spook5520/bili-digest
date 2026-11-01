# -*- coding: utf-8 -*-
"""
weekly —— 每周简报：把「该看什么」主动送到眼前

为什么需要
    本项目所有输出都要用户提问才产生。能力都在（trends / rot / coverage），
    但没人主动跑 —— 缺的是触发方式。

    依据（知乎《收藏了200条再也没打开？》的 CODE-K 四步法）：它列的四项能力里，
    前三项（打标签 / 双链图谱 / 带引用检索）本项目都有，唯独「每周推荐主题」没有。
    原文把它列为「最有复利的一步」：「收藏不等于拥有，整理不等于掌握」。

★ 第一版做错了：我按「本周热点」的形态做，结果两个板块常年为空。
  实测数据：saved_at 覆盖 2021-07 ~ 2026-10，有 derived 的 597 条里
  近 7 天 0 条、7~30 天 7 条、30~90 天 21 条、**90 天以上 569 条**。
  这个库不是「持续流入的流」，是「几年攒下来的堆」——所以「本周新增/热点」
  几乎永远空，而「该复核」需要新资料涌入，也空。

  换成匹配数据形态的问题才成立：**这些收藏，多久没被碰过。**
  那正是「收藏夹是坟场」的实证 —— query_log 只有 83 条记录，
  而库里有 1269 条，意味着绝大多数条目从没出现在任何一次检索结果里。

三个板块（都由已有数据算出，不新增 LLM 调用）
    1. 从没被查过 —— 按收藏时长排序，越久越该处理
    2. 空壳       —— 收藏了但没内容的
    3. 提议       —— 从上面挑三条「这周可以做」

边界
    · 不生成文章、不写初稿（那要 LLM 调用，本项目不做生成）
    · 「碰过」的判据是 query_log.hits_json 里出现过，不是「被点开过」——后者没记录
"""

import os as _os
import sys as _sys

ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
from bili_digest import paths  # noqa: E402,F401

import json as _json
import time as _time


def touched_uids(con) -> set:
    """出现在任何一次检索结果里的条目 uid（从 hits_json 解析）"""
    out = set()
    for r in con.execute("SELECT hits_json FROM query_log WHERE hits_json IS NOT NULL"):
        try:
            for h in _json.loads(str(r[0])):
                u = h.get("uid")
                if u:
                    out.add(u)
        except Exception:
            continue
    return out


def never_touched(con, top: int = 8) -> dict:
    """从没被查过的条目，按收藏时长降序"""
    seen = touched_uids(con)
    rows = con.execute(
        "SELECT uid, title, saved_at, duration_sec FROM item "
        "WHERE saved_at > 0 ORDER BY saved_at ASC").fetchall()
    now = int(_time.time())
    cold = []
    for r in rows:
        if r[0] in seen:
            continue
        age = (now - int(r[2])) // 86400
        cold.append({"uid": r[0], "title": str(r[1] or ""),
                     "days": age, "duration_sec": r[3]})
    total = len(cold)
    cold.sort(key=lambda x: -x["days"])
    return {"total": total, "sample": cold[:top],
            "touched": len(seen), "items": len(rows)}


def shells(con, top: int = 5) -> dict:
    """收藏了但没内容"""
    rows = con.execute(
        "SELECT i.uid, i.title, i.duration_sec FROM item i "
        "WHERE NOT EXISTS (SELECT 1 FROM content_block b WHERE b.item_uid = i.uid) "
        "ORDER BY i.duration_sec DESC LIMIT ?", (top,)).fetchall()
    total = con.execute(
        "SELECT COUNT(*) FROM item i WHERE NOT EXISTS "
        "(SELECT 1 FROM content_block b WHERE b.item_uid = i.uid)").fetchone()[0]
    return {"total": total, "sample": [
        {"uid": r[0], "title": str(r[1] or ""), "duration_sec": r[2]} for r in rows]}


def _picked_uids(con) -> set:
    """被采纳过的条目（pick_log）

    这是比「被检索到」更强的信号：检索到只说明它出现在结果里，
    采纳才说明有人真的用了它。
    """
    try:
        return {r[0] for r in con.execute("SELECT item_uid FROM pick_log")}
    except Exception:
        return set()


def themes(con, min_members: int = 3, top: int = 6) -> dict:
    """哪些主题从收藏那天起就没被翻过 —— 两个口径都算

    ★ 口径 A：出现在检索结果里（query_log.hits_json）
      口径 B：被采纳过（pick_log）
      实测（2026-11-02）：A = 86 条 / B = 2 条。
      主题维度：101 个主题（成员>=3）里，A 口径 **51 个从未被检索**（50%），
      B 口径 100 个从未被采纳（99%）。

    ★ weekly 该用哪个：**用 A**。
      理由不是「A 更宽松」，而是 **B 的分母太小以至于它对行动没有指导性** ——
      「99% 的主题没被采纳」这句话，无论你做什么都不会变，
      因为采纳本来就不是这类工具的常规动作（Excite 研究：显式反馈只占 5%）。
      而 A 的 50% 是**可以动**的：搜一次某个主题的词，它就不再是 0。

    ★ 分母用「有任意内容块的条目」（908 条），不是「有 subtitle_seg」（463）——
      触达的定义是「它的内容出现在检索结果里」，而评论/弹幕块也会被检索到。
    """
    A = touched_uids(con)
    B = _picked_uids(con)
    universe = {r[0] for r in con.execute(
        "SELECT DISTINCT item_uid FROM content_block")}
    topics = con.execute(
        "SELECT topic, COUNT(*) n FROM topic_member GROUP BY topic "
        "HAVING n >= ? ORDER BY n DESC", (min_members,)).fetchall()

    cold_a, cold_b = 0, 0
    rows = []
    for t in topics:
        members = [r[0] for r in con.execute(
            "SELECT item_uid FROM topic_member WHERE topic=?", (t[0],))]
        ha = sum(1 for m in members if m in A)
        hb = sum(1 for m in members if m in B)
        if ha == 0:
            cold_a += 1
        if hb == 0:
            cold_b += 1
        last = con.execute(
            "SELECT MAX(saved_at) FROM item WHERE uid IN (%s)"
            % ",".join("?" * len(members)), members).fetchone()[0] or 0
        rows.append({"topic": t[0], "n": t[1], "hit": ha, "pick": hb,
                     "age": int((_time.time() - last) // 86400) if last else -1})
    rows.sort(key=lambda x: -x["age"])
    total_a = len(topics)
    return {
        "n_topics": total_a,
        "cold_a": cold_a, "cold_b": cold_b,
        "cold_a_pct": 100.0 * cold_a / max(total_a, 1),
        "cold_b_pct": 100.0 * cold_b / max(total_a, 1),
        "sample": [r for r in rows if r["hit"] == 0][:top],
        "touched": len(A & universe), "universe": len(universe),
        "touched_pct": 100.0 * len(A & universe) / max(len(universe), 1),
        "history": _touched_history(con),
    }


def _touched_history(con, keep: int = 8) -> list:
    """每次跑 weekly 记一次触达率（存 meta_kv），用于判「连续 4 次不变」

    为什么要有这个：这一行如果不能让人行动，它就该被删掉。
    「连续 4 周触达率一模一样」就是它没人理的证据 —— 与其留着占屏幕，
    不如让它自己声明作废。
    """
    import json as _j
    try:
        row = con.execute("SELECT v FROM meta_kv WHERE k='weekly:touched'").fetchone()
        hist = _j.loads(row[0]) if row else []
    except Exception:
        hist = []
    return hist[-keep:]


def _record_touched(con, a: dict) -> None:
    """记一次触达率（同一天只记一次）

    ★ 同日去重不是洁癖：判据是「连续 4 次不变就删」，而人可能一天里跑五次
      weekly 看效果 —— 那会瞬间把历史刷满同一个值，让判据误判成「四周没动」。
      所以按【日期】去重，一天一条。
    """
    import json as _j
    hist = _touched_history(con, keep=8)
    today = int(_time.time()) // 86400
    if hist and int(hist[-1].get("ts", 0)) // 86400 == today:
        hist[-1] = {"ts": int(_time.time()), "hit": a["touched"],
                    "all": a["universe"]}
    else:
        hist.append({"ts": int(_time.time()), "hit": a["touched"],
                     "all": a["universe"]})
    try:
        con.execute("INSERT INTO meta_kv(k,v) VALUES('weekly:touched',?) "
                    "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                    (_j.dumps(hist[-8:]),))
        con.commit()
    except Exception:
        pass


def build(con) -> dict:
    return {"cold": never_touched(con), "shells": shells(con),
            "themes": themes(con)}


def proposals(data: dict) -> list:
    """挑三条「这周可以做」—— 只挑，不生成"""
    out = []
    c = data["cold"]
    if c["sample"]:
        b = c["sample"][0]
        out.append("回看：%s（%s，%d 天前收的，从没被查过）" % (
            b["title"][:28], b["uid"].split(":")[-1], b["days"]))
    s = data["shells"]
    if s["sample"]:
        b = s["sample"][0]
        out.append("补抓：%s（%s，%d 分钟）—— 收藏了但没内容" % (
            b["title"][:28], b["uid"].split(":")[-1], (b["duration_sec"] or 0) // 60))
    if len(c["sample"]) > 3:
        b = c["sample"][3]
        out.append("回看：%s（%s，%d 天前）" % (
            b["title"][:28], b["uid"].split(":")[-1], b["days"]))
    return out[:3]


def render(con, top: int = 8) -> list:
    """把简报渲染成行列表 —— main() 与 CLI 的 cmd_weekly 共用

    ★ 为什么必须抽（2026-11-02）：cmd_weekly 此前自己复制了一遍打印逻辑，
      于是给它加「主题维度」这一行时，CLI 上完全不生效 ——
      与 selfheal 那次是同一个形状（同一功能两份实现，改进只落在其中一份）。
    """
    d = build(con)
    c, sh = d["cold"], d["shells"]
    L = ["  ── 本周简报 ─────────────────────────────", "",
         "  从没被查过   %d / %d 条" % (c["total"], c["items"]),
         "  （有检索记录的只有 %d 条）" % c["touched"]]
    for b in c["sample"][:top]:
        L.append("    %4d 天  %-14s %s" % (b["days"], b["uid"].split(":")[-1],
                                          b["title"][:44]))
    L += ["", "  空  壳       %d 条（收藏了但没内容）" % sh["total"]]
    for b in sh["sample"][:3]:
        L.append("    %4d 分  %-14s %s" % ((b["duration_sec"] or 0) // 60,
                                          b["uid"].split(":")[-1], b["title"][:44]))

    th = d["themes"]
    hist = th["history"]
    prev = hist[-1] if hist else None
    L += ["", "  没被翻过的主题（按最后一次收藏时间倒序）"]
    for x in th["sample"]:
        L.append("    · %-12s %2d 条 · 最近收藏 %3d 天前 · 检索 0 次"
                 % (x["topic"][:12], x["n"], x["age"]))
    L.append("      共 %d / %d 个主题（成员>=3）从未被检索过（%.0f%%）"
             % (th["cold_a"], th["n_topics"], th["cold_a_pct"]))
    L.append("      另：从未被【采纳】的是 %d / %d（%.0f%%）—— 不用它做判据"
             % (th["cold_b"], th["n_topics"], th["cold_b_pct"]))
    L.append("      （采纳率对行动没有指导性：做什么它都不会变；检索触达搜一次就动）")
    trend = ""
    if prev and prev.get("all"):
        d_pct = th["touched_pct"] - 100.0 * prev["hit"] / prev["all"]
        trend = "（上次 %.1f%% → 本次 %.1f%%，%s）" % (
            100.0 * prev["hit"] / prev["all"], th["touched_pct"],
            "涨了" if d_pct > 0.05 else ("没动" if abs(d_pct) <= 0.05 else "退了"))
    L.append("      触达率 %d/%d = %.1f%%%s"
             % (th["touched"], th["universe"], th["touched_pct"], trend))

    if len(hist) >= 4:
        last4 = hist[-4:]
        if len({(h["hit"], h["all"]) for h in last4}) == 1:
            L += ["", "      ⚠ 这一行连续 4 次触达率完全相同（%d/%d）——"
                  % (last4[-1]["hit"], last4[-1]["all"]),
                  "        它没有让任何人行动，按判据该删掉。"]
    _record_touched(con, th)

    ps = proposals(d)
    if ps:
        L += ["", "  这周可以做"]
        for i2, p in enumerate(ps, 1):
            L.append("    %d. %s" % (i2, p))
    return L


def main() -> int:
    import argparse
    from bili_digest import paths as _p
    _p.enable_utf8_stdout()
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB
    ap = argparse.ArgumentParser(description="每周简报：把「该看什么」主动送到眼前")
    ap.add_argument("--top", type=int, default=8, help="每节列几条（默认 8）")
    a = ap.parse_args()
    con = connect(DB)
    con.row_factory = __import__("sqlite3").Row
    try:
        for ln in render(con, getattr(a, 'top', 8)):
            print(ln)
    finally:
        con.close()


if __name__ == "__main__":
    main()