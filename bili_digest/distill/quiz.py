# -*- coding: utf-8 -*-
"""
quiz —— 从库里出题：把「存了不看、看了就忘」变成主动回忆

依据（知乎《我把 229 个 B 站视频，做成了一个会反过来考我的知识库》）
    它把「收藏夹是知识坟场」拆成三重失败：
      存了不看 · 看了就忘 · 忘了找不到
    并引一句：「一条信息，如果你不能在需要的时候检索到它，它就从未被你拥有过。」
    本项目解决的是第三条（能找回），前两条它用「会反过来考我」解决。

    认知上这叫主动回忆（active recall）：先试着想起来，再看答案，
    比「再读一遍」有效得多 —— 因为「读」会带来已掌握的错觉，而「回忆」会暴露空洞。

怎么做（不调 LLM，零 token）
    每题 = 一个条目的【主题词】当题面 + 【摘要】当答案。
    流程：
      1. 给出主题词与标题（不给摘要）
      2. 自己想它在讲什么
      3. 揭晓摘要，自己比对

    为什么用主题词而不是生成问句：生成问句要一次 LLM 调用，而主题词本来就在
    derived.topics 里。这题的难度更低，但「能不能从几个词把内容想回来」
    恰恰是「看了就忘」的直接检验。

边界
    · 只有 597 条有 derived.topics，其余条目出不了题
    · 判对错靠人自己 —— 不做自动评分（自动评分需要另一次 LLM 调用，而且不准）
"""

import os as _os
import sys as _sys

ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
from bili_digest import paths  # noqa: E402,F401

import json as _json
import random as _random


def pool(con, min_topics: int = 2) -> list:
    """可出题的条目：有 topics 且主题词不少于 min_topics 个"""
    rows = con.execute(
        "SELECT d.item_uid, d.content, i.title FROM derived d "
        "JOIN item i ON i.uid = d.item_uid WHERE d.kind = 'topics'").fetchall()
    out = []
    for r in rows:
        try:
            ts = [str(t).strip() for t in _json.loads(str(r["content"])) if str(t).strip()]
        except Exception:
            continue
        if len(ts) >= min_topics:
            out.append({"uid": r["item_uid"], "topics": ts,
                        "title": str(r["title"] or "")})
    return out


def make_quiz(con, n: int = 5, seed: int | None = None,
              only_recent_days: int | None = None) -> list:
    """出 n 道题，每题带题面与待揭晓的答案"""
    import time as _t
    items = pool(con)
    if only_recent_days:
        cutoff = int(_t.time()) - only_recent_days * 86400
        kept = []
        for it in items:
            row = con.execute("SELECT published_at, saved_at FROM item WHERE uid = ?",
                              (it["uid"],)).fetchone()
            ts = 0
            if row:
                ts = int(row[0] or 0) or int(row[1] or 0)
            if ts >= cutoff:
                kept.append(it)
        items = kept
    if not items:
        return []
    rng = _random.Random(seed)
    rng.shuffle(items)

    out = []
    for it in items[:n]:
        d = con.execute(
            "SELECT content FROM derived WHERE item_uid = ? AND kind = 'summary'",
            (it["uid"],)).fetchone()
        summary = str(d["content"]) if d else ""
        if not summary:
            continue
        # 每题只给 2~3 个主题词，给太多就等于把答案说了
        give = it["topics"][:3]
        out.append({
            "uid": it["uid"],
            "question": "看到这些主题词，你能想起这条讲了什么吗？",
            "topics": give,
            "answer_summary": summary,
            "title": it["title"],
        })
    return out



# ── 间隔重复（可选，需 pip install fsrs）──
#
# 为什么默认关：`fsrs` 不在基础依赖里，而 quiz 的设计前提是「零 LLM 零 token」。
# 开 --rate 才有记录与排程，且未装 fsrs 时静默降级（不报错、不影响出题）。
#
# 依据：open-spaced-repetition 的 py-fsrs（MIT）。四档评分 → stability/difficulty
# → dueAt。实测按计划复习的间隔增长：2 → 14 → 50 → 188 → 548 天。
#
# ★ review_datetime 必须显式传。不传时 fsrs 用「现在」，连续调用 elapsed≈0，
#   FSRS 会认为刚复习过又复习，stability 原地不动（实测卡在 2.31）——
#   而这不会报错，只会让排程静默失真。
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS quiz_card (",
    "  item_uid TEXT PRIMARY KEY,",
    "  state_json TEXT NOT NULL,",
    "  due TEXT NOT NULL,",
    "  updated_at TEXT NOT NULL",
    ")",
)
_LOG = (
    "CREATE TABLE IF NOT EXISTS quiz_log (",
    "  item_uid TEXT NOT NULL,",
    "  rating INTEGER NOT NULL,",
    "  reviewed_at TEXT NOT NULL,",
    "  due_after TEXT NOT NULL",
    ")",
)


def _ensure_tables(con):
    # _SCHEMA / _LOG 是「多行字符串的 tuple」（为了可读），必须 join 成一条 SQL。
    # 此前写成 stmt[0]，只执行了 CREATE TABLE 的第一行，表建不出来。
    for stmt in (_SCHEMA, _LOG):
        con.execute("".join(stmt) if isinstance(stmt, tuple) else stmt)
    con.commit()


def rate(con, item_uid: str, stars: int, now=None):
    """记录一次复习评分。stars: 1=忘记 2=困难 3=记得 4=轻松

    返回新的 due（ISO 串）；fsrs 不可用时返回 None 且不写库。
    """
    try:
        from fsrs import Scheduler, Card, Rating
    except ImportError:
        return None
    import json as _j
    from datetime import datetime, timezone
    _ensure_tables(con)
    now = now or datetime.now(timezone.utc)
    rating = {1: Rating.Again, 2: Rating.Hard, 3: Rating.Good, 4: Rating.Easy}[max(1, min(4, stars))]
    row = con.execute("SELECT state_json FROM quiz_card WHERE item_uid = ?",
                      (item_uid,)).fetchone()
    if row:
        c = Card.from_dict(_j.loads(row[0]))
    else:
        c = Card()
    # ★ learning_steps 改成 1 天，不用 fsrs 默认的 1 分钟/10 分钟。
    #
    # 默认值是给「连续刷同一批卡」的 Anki 式界面设计的：首次评「记得」后
    # 10 分钟就该再问一次。而这个项目是 CLI —— 你下次跑 quiz 至少是一天后，
    # 那两级 1 分钟/10 分钟永远执行不到，等于白设（而且会让首次 due 停在
    # 10 分钟后，--due 立刻显示到期，你当场又答一遍，反而把 stability 压住）。
    #
    # 实测对照（新卡首次评「记得」）：
    #   learning_steps=1m/10m  -> 下次 10 分钟
    #   learning_steps=1 天     -> 下次 2.0 天
    # 而「隔 2 天再答」两种配置都算 11.0 天 —— 差异只在首次这一步。
    #
    # 连续 6 次按到期复习（1 天配置）：2 → 11 → 46 → 163 → 497 → 1346 天。
    #
    # ★ 代价要说清：「忘记」这个评分也跟着变成 1 天后重来（默认是 1 分钟）。
    #   语义上「忘记」该尽快重来，但 CLI 用户不可能 1 分钟后再跑一次 quiz，
    #   那个 1 分钟永远执行不到。1 天后重来虽不理想，但它是【真的会发生】的
    #   最短间隔 —— 而一个执行不到的理想间隔，实际效果等于没有。
    #   实测四档首个间隔：忘记 1.0 天 / 困难 1.5 天 / 记得 2.0 天 / 轻松 11.0 天。
    from datetime import timedelta as _td
    _sched = Scheduler(desired_retention=0.90,
                       learning_steps=(_td(days=1),))
    c2, _log = _sched.review_card(c, rating, review_datetime=now)
    due = c2.due.isoformat()
    con.execute("INSERT OR REPLACE INTO quiz_card VALUES (?,?,?,?)",
                (item_uid, _j.dumps(c2.to_dict()), due, now.isoformat()))
    con.execute("INSERT INTO quiz_log VALUES (?,?,?,?)",
                (item_uid, stars, now.isoformat(), due))
    con.commit()
    return due


def due_now(con, limit: int = 20, now=None):
    """到期该复习的条目（按 due 升序）；没记录过的条目不算到期

    now 可选：不传就用真实时间。**加这个参数是因为测试与实现曾经不一致** ——
    `rate(..., now=X)` 用测试给的假时间算 due，而 `due_now()` 一直拿真实时间比较，
    于是「刚评完不该到期」这条断言在假时间早于真实时间时必然失败。
    可测性要求时间源可以从外面注入，这也是项目里其他地方（now_sec）已有的做法。
    """
    try:
        _ensure_tables(con)
        from datetime import datetime, timezone
        if now is None:
            now = datetime.now(timezone.utc)
        elif hasattr(now, "isoformat") is False:
            now = datetime.fromtimestamp(float(now), timezone.utc)
        if getattr(now, "tzinfo", None) is None:
            now = now.replace(tzinfo=timezone.utc)
        return [r[0] for r in con.execute(
            "SELECT item_uid FROM quiz_card WHERE due <= ? ORDER BY due LIMIT ?",
            (now.isoformat(), limit))]
    except Exception:
        return []

def main(argv=None) -> int:
    """唯一的出题实现。CLI 的 cmd_quiz 也走这里 —— 不再另写一份输出。

    argv=None 时按脚本参数跑（python -m bili_digest.distill.quiz --due）；
    cmd_quiz 传自己的 argv（含 --db），共用同一套参数与输出。
    """
    import argparse
    from bili_digest import paths as _p
    _p.enable_utf8_stdout()
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB
    ap = argparse.ArgumentParser(description="从库里出题（主动回忆）")
    ap.add_argument("--db", default=str(DB), help="库路径（默认 paths.DB）")
    ap.add_argument("--n", type=int, default=5)
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--recent", type=int, default=None,
                    help="只从近 N 天的条目里出题")
    ap.add_argument("--rate", action="store_true",
                    help="揭晓后给四档评分（1忘记/2困难/3记得/4轻松），"
                         "写入 quiz_card/quiz_log 并算下次到期（需 pip install fsrs）")
    ap.add_argument("--due", action="store_true",
                    help="只出到期的题（按 FSRS due 升序；没有记录的条目不会出现）")
    ap.add_argument("--no-wait", action="store_true",
                    help="不逐题停顿，一次全打出来")
    a = ap.parse_args(argv)

    con = connect(a.db)
    con.row_factory = __import__("sqlite3").Row
    try:
        if getattr(a, "due", False):
            du = due_now(con, a.n)
            if not du:
                print("  没有到期的条目。先跑一次 --rate 建立复习记录，"
                      "或直接出题（会从全部 597 条里抽）")
                return
            qs = [q for q in make_quiz(con, 10 ** 6, a.seed, a.recent)
                  if q["uid"] in set(du)][:a.n]
            if not qs:
                print("  到期的条目里没有可出题的（需要 derived.topics）")
                return
        else:
            qs = make_quiz(con, a.n, a.seed, a.recent)
        if not qs:
            print("  没有可出题的条目（需要 derived.topics）")
            return
        print("  共 %d 题。先自己想，再揭晓。" % len(qs))
        print()
        for i, q in enumerate(qs, 1):
            print("  ── 第 %d 题 ─────────────────────────────" % i)
            print("  主题词: %s" % " / ".join(q["topics"]))
            print("  想好了吗？")
            if not a.no_wait:
                try:
                    input("  按回车揭晓…")
                except EOFError:
                    pass
            print()
            print("  摘要: %s" % q["answer_summary"][:300])
            print("  出处: %s《%s》" % (q["uid"].split(":")[-1], q["title"][:40]))
            if getattr(a, "rate", False):
                try:
                    s = input("  评分 1忘记 2困难 3记得 4轻松（回车跳过）: ").strip()
                except EOFError:
                    s = ""
                if s in ("1", "2", "3", "4"):
                    nd = rate(con, q["uid"], int(s))
                    if nd:
                        print("  下次到期: %s" % nd[:19])
                    else:
                        print("  （未装 fsrs，跳过记录：pip install fsrs）")
            print()
    finally:
        con.close()


if __name__ == "__main__":
    main()
