#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
obs —— 检索的可观测性

为什么这个模块先于「反馈回路」存在
    控制论的经典命题：**不可观测的量无法被控制**。

    上一轮我说这个系统「缺第三条回路（检索质量反馈）」。但更靠前的缺口是：
    检索质量根本【没有被观测】——
        · 不知道哪些查询返回了空
        · 不知道哪条结果被用到
        · 不知道哪类查询耗时异常

    没有观测，就没有反馈的输入；任何参数调整都是开环盲调
    （只能靠离线评测集，而评测集是合成的 —— 天生偏向字面匹配）。
    所以先解决「看得见」，再谈「闭环」。

记录什么（最小集，避免为观测而付出过多代价）
    ts          时间
    question    查询原话
    mode        检索模式（hybrid / partitioned）
    granularity 粒度（block / item / topic）
    n_hits      命中数（0 说明「查不到」—— 这是最有价值的信号）
    top_uid     最高分结果（便于后续做「这条被用到了吗」的关联）
    ms          耗时
    filt        时间过滤等参数（JSON）

怎么用（现在能做的分析）
    · 空结果率      哪些查询查不到 → 内容缺口 or 查询改写问题
    · 高频查询      反复问同一件事 → 该做成主题页
    · 慢查询        耗时分布尾部 → 索引/参数问题

    python obs.py --report
    python obs.py --empty           只看返回空的查询
"""

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


import argparse
import json

from bili_digest.schema.core_schema import now_sec
import sys
import time
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent


def ensure_table(con) -> None:
    con.execute("""
    CREATE TABLE IF NOT EXISTS query_log (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        ts         INTEGER NOT NULL,
        question   TEXT NOT NULL,
        mode       TEXT,
        granularity TEXT,
        n_hits     INTEGER,
        top_uid    TEXT,
        ms         REAL,
        filt       TEXT
    )""")
    con.execute("CREATE INDEX IF NOT EXISTS idx_ql_ts ON query_log(ts)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_ql_hits ON query_log(n_hits)")


def _verdict_snapshot(con, question: str, hits) -> tuple:
    """现场算一次「库里够不够」，给 query_log 落库用

    失败返回 (None, None) —— 观测不得成为检索的失败点。
    """
    try:
        from bili_digest.retrieve.coverage import has_content, intent as _it
        from bili_digest.retrieve.gap import analyse
        if not hits:
            return ("no", None)
        hc = has_content(con, question or "", list(hits))
        gaps = analyse(con, question or "", list(hits), _it(question or ""))["gaps"]
        return (hc.get("verdict"),
                ",".join(g["type"] for g in gaps) if gaps else None)
    except Exception:
        return (None, None)


def log_query(con, question: str, *, mode: str = None, granularity: str = None,
              n_hits: int = 0, top_uid: str = None, ms: float = 0.0,
              filt: dict = None, hits: list = None, commit: bool = True,
              actor: str = 'unknown'):
    """`actor` 是【谁调用的】—— CLI 传 `human`，MCP 传 `agent`。

    为什么直到 2026-11-05 才加（而列一直在三年前就有）：

      `query_log.actor` 是这张表建的时候就有的列，而**代码里从来没写过它** ——
      于是 108 条 `hybrid` 记录的 actor 全是表的默认值 `unknown`，
      而「unknown」和「没人传」看起来一样。

      后果很具体：曾据「hybrid 246 次 vs ask 47 次」推断「实际用途是引用」，
      而那条推断要成立，必须先分清那 246 次里多少是人敲的。
      **没有 actor，那条推断只能停在「调用次数」，不能升格成「用途」。**
    """
    """记一次检索

    失败不抛异常 —— 观测不该成为主流程的失败点（这是观测的常见反模式：
    为了记日志把功能搞挂）。所以这里吞掉异常，只保证「尽力记录」。

    hits 会连同【命中的具体条目】一起存下来。为什么必须存：
      `kb.py pick N` 要回答「用户看到的第 N 条是哪条」。
      最初设计成「pick 时重跑那次查询」—— 错的：重跑的 top_k / granularity
      未必与用户当时看的一致，于是第 N 条可能是别的。
      实测踩到：search 显示第 2 条是某条讲 FRIDA hook 的字幕，
      但 pick 2 记成了另一个条目，而且 pick 2 与 pick 4 指向同一条。
      存下来就没有这个歧义 —— 采纳记录指向的是【用户当时确实看到的那一条】。
    """
    try:
        ensure_table(con)
        cols = [r[1] for r in con.execute("PRAGMA table_info(query_log)")]
        if "hits_json" not in cols:
            con.execute("ALTER TABLE query_log ADD COLUMN hits_json TEXT")
        # ★ 记「够不够」—— 这是「你在找什么 vs 给没给到」的唯一数据源。
        #
        #   此前 query_log 只记「问了什么、命中几条」，没记「够不够」。
        #   于是「62 次搜同一个主题，其中多少次库里根本没有」答不了 ——
        #   而它恰恰是本项目与同类工具唯一的差异化：
        #   **别人知道你收藏了什么，只有我们同时知道你在找什么、给没给到。**
        if "has_content" not in cols:
            con.execute("ALTER TABLE query_log ADD COLUMN has_content TEXT")
        if "gap_types" not in cols:
            con.execute("ALTER TABLE query_log ADD COLUMN gap_types TEXT")
        # `actor`（谁调的）—— 2026-11-06 加。
        #
        #   ⚠ 这一条漏过一次：当时只改了 INSERT 的列，没加这条 ALTER。
        #   主库因为手工补过列所以没露，而**新库（测试建的临时库）INSERT 直接失败** ——
        #   失败被下面的 `except Exception: return None` 吞掉，表现为「log_query 返回 None」，
        #   两个测试因此红。**而这正是不该吞异常的那种场合：它掩盖了 schema 不同步。**
        if "actor" not in cols:
            con.execute("ALTER TABLE query_log ADD COLUMN actor TEXT")
        compact = None
        if hits:
            compact = json.dumps([
                {"rank": i + 1, "uid": h.get("item_uid") or h.get("uid"),
                 "block_id": h.get("block_id"), "kind": h.get("kind"),
                 # score 必须一起存：只记「命中了什么」回答不了
                 # 「命中得多相关」—— 于是分不清真命中与最近邻。
                 # 实测：查「Obsidian 双链怎么用」返回的是拉链视频的评论，
                 # n_hits=2 看起来正常，其实是语义最近邻的产物。
                 "score": round(float(h.get("score") or 0.0), 4),
                 "title": (h.get("title") or "")[:80],
                 "text": (h.get("text") or "")[:160]}
                for i, h in enumerate(hits)
            ], ensure_ascii=False)
        # 现场算一次「够不够」并落库 —— 调用方不用每次都传，避免漏传。
        _hc, _gap = _verdict_snapshot(con, question, hits)
        con.execute(
            "INSERT INTO query_log(ts,question,mode,granularity,n_hits,top_uid,ms,filt,"
            "hits_json,has_content,gap_types,actor) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (now_sec(), question, mode, granularity, n_hits, top_uid,
             round(ms, 1), json.dumps(filt, ensure_ascii=False) if filt else None,
             compact, _hc, _gap, actor))
        qid = con.execute("SELECT last_insert_rowid()").fetchone()[0]
        if commit:
            con.commit()
        # 返回 id：让「同一条命令里顺手 pick / note」挂到【本次】查询上，
        # 而不是靠 last_query 猜 —— 后者在「搜两次再 pick」时会记到错的那次。
        return qid
    except Exception:
        return None


def ensure_pick_table(con) -> None:
    """采纳记录表 —— 「检索后哪条真的有用」是唯一能把主观判断变可验证的信号

    为什么必须有它（控制论审视里查出的第一个可观测性缺口）：
      此前只记了「问了什么、命中几条」（query_log），
      但【没记「哪条被用了」】。于是在这个项目里：
        · 「评分好不好」只能靠抽样看标题来判断（主观）
        · 「检索排得对不对」只能靠看 top1 眼熟不眼熟（主观）
        · assess.py 那次想做「检索质量自评估」失败，根因也在这 ——
          没有标签，任何判据都只能是猜。
      而「用户采纳了第 3 条」是【真实反馈】：它同时说明
        「这条确实对」与「它排在 3 位而不是 1 位（排序有改进空间）」。

    为什么不塞进 query_log：一次查询可能采纳多条（先看 2 再看 5），
    而且采纳有自己的时间点（查询后多久才决定），粒度也不同。
    """
    con.execute("""CREATE TABLE IF NOT EXISTS pick_log (
        id        INTEGER PRIMARY KEY AUTOINCREMENT,
        ts        INTEGER NOT NULL,
        query_id  INTEGER,
        question  TEXT,
        rank      INTEGER,
        item_uid  TEXT,
        block_id  INTEGER,
        note      TEXT
    )""")
    con.execute("CREATE INDEX IF NOT EXISTS idx_pick_uid ON pick_log(item_uid)")
    con.commit()


def log_pick(con, rank: int, item_uid: str, *, query_id: int = None,
             question: str = None, block_id: int = None, note: str = None) -> bool:
    """记一次采纳（第 rank 条被用了）。与 log_query 一样：失败不影响主流程。"""
    try:
        ensure_pick_table(con)
        con.execute(
            "INSERT INTO pick_log(ts,query_id,question,rank,item_uid,block_id,note) "
            "VALUES(?,?,?,?,?,?,?)",
            (now_sec(), query_id, question, rank, item_uid, block_id, note))
        con.commit()
        return True
    except Exception:
        return False


def last_query(con) -> dict | None:
    """最近一次查询（供 `kb.py pick N` 引用）"""
    ensure_table(con)
    r = con.execute("SELECT * FROM query_log ORDER BY id DESC LIMIT 1").fetchone()
    return dict(r) if r else None


# ── 采纳报告的判定阈值：出处（2026-11-27 常数审计）──
# 旧代码里 top1>=0.5 与 |Δscore|>0.05 是两个裸写的数，直接打印
# 「排序可信 / 正相关」。0.5 是「多数采纳落在首位」的零假设（不是实测标定）；
# 0.05 = 0~1 评分量表的 5%，是项目自定的实质差异门槛（不是文献常数）。
# 两者都必须配合样本区间：n=1 时 top1=100% 不该宣布「排序可信」。
TOP1_BASELINE = 0.5
PRACTICAL_SCORE_DELTA = 0.05


def pick_report(con, verbose: bool = True) -> dict:
    """采纳记录能回答什么 —— 这是本项目唯一的「真标签」来源

    三个问题，此前都只能靠主观判断：

    ① 排序准不准
       被采纳的是第几名？如果 top1 占比高，说明排序可信；
       如果大量采纳落在第 3~5 名，说明【召回没问题但排序有问题】——
       该去调融合权重（LITERAL_BOOST / RRF_K / 来源分层），而不是加召回。

    ② 评分准不准
       被采纳的条目，五维评分是什么水平？
       如果它们普遍是高分段 → 评分与「实际有用」正相关，评分可信；
       如果被打散的（有高有低）→ 评分与「有没有用」无关，那时它就更该
       只做「提示」（这正是此前那条判断的实证依据）。

    ③ 哪些条目真的被用过
       被反复采纳的条目是「核心资产」；一次都没被采纳的值得回头看
       （是我存错了，还是它只是没遇到对的问题）。
    """
    import math
    import statistics
    from bili_digest.tools import stats_test as st

    ensure_pick_table(con)
    picks = con.execute("SELECT * FROM pick_log").fetchall()
    out = {"n": len(picks), "rank_dist": {}, "top1_ratio": None,
           "score_of_picked": [], "top_picked": []}
    if not picks:
        if verbose:
            print("  还没有采纳记录 —— 先 kb.py search 再看结果，然后 kb.py pick <第几条>")
        return out

    for r in picks:
        if r["rank"] is not None:
            out["rank_dist"][r["rank"]] = out["rank_dist"].get(r["rank"], 0) + 1
    tot_ranked = sum(out["rank_dist"].values())
    if tot_ranked:
        k1 = out["rank_dist"].get(1, 0)
        out["top1_ratio"] = k1 / tot_ranked
        out["top1_ci"] = st.proportion_ci(k1, tot_ranked)   # Wilson，小 n 不退化

    # ② 评分对照：被采纳条目的分数 vs 全库
    for r in picks:
        row = con.execute("SELECT score FROM lifecycle WHERE item_uid=?",
                          (r["item_uid"],)).fetchone()
        if row and row["score"] is not None:
            out["score_of_picked"].append(row["score"])
    all_scores = [x[0] for x in con.execute(
        "SELECT score FROM lifecycle WHERE score IS NOT NULL")]
    out["score_all_mean"] = (sum(all_scores) / len(all_scores)) if all_scores else None
    out["score_picked_mean"] = (sum(out["score_of_picked"]) / len(out["score_of_picked"])
                                if out["score_of_picked"] else None)
    if out["score_picked_mean"] is not None and out["score_all_mean"] is not None:
        n_p, n_a = len(out["score_of_picked"]), len(all_scores)
        sd_a = statistics.pstdev(all_scores) if n_a > 1 else 0.0
        # 被采纳条目是全库的子集，两组正相关；按独立两组算 SE 偏大（保守）。
        se = sd_a * math.sqrt(1.0 / max(n_p, 1) + 1.0 / max(n_a, 1))
        d = out["score_picked_mean"] - out["score_all_mean"]
        out["score_delta"] = {
            "d": d, "se": se, "lo": d - st.Z_ALPHA_05 * se,
            "hi": d + st.Z_ALPHA_05 * se, "n_picked": n_p, "n_all": n_a,
        }

    # ③ 被反复采纳的
    for r in con.execute("""SELECT item_uid, COUNT(*) n FROM pick_log
                            GROUP BY item_uid ORDER BY -n LIMIT 10"""):
        it = con.execute("SELECT item_id,title FROM item WHERE uid=?",
                         (r["item_uid"],)).fetchone()
        out["top_picked"].append((it["item_id"] if it else r["item_uid"], r["n"],
                                  (it["title"] if it else "")))

    if verbose:
        print(f"  采纳记录 {out['n']} 条")
        if out["rank_dist"]:
            print(f"    排名分布: " +
                  " · ".join(f"{k}位×{v}" for k, v in sorted(out["rank_dist"].items())))
            ci = out["top1_ci"]
            if ci["lo"] > TOP1_BASELINE:
                verdict = "排序可信（95%%CI 下界 %.2f > %.2f）" % (ci["lo"], TOP1_BASELINE)
            elif ci["hi"] < TOP1_BASELINE:
                verdict = "首位采纳率显著低于 0.5，排序有改进空间"
            else:
                verdict = ("样本不足：95%%CI [%.2f, %.2f] 含 %.2f，不下排序结论"
                           % (ci["lo"], ci["hi"], TOP1_BASELINE))
            print(f"    top1 占比 {out['top1_ratio']*100:.0f}%  → {verdict}")
        if "score_delta" in out:
            sd = out["score_delta"]
            print(f"    评分对照: 被采纳均值 {out['score_picked_mean']:.3f} · "
                  f"全库均值 {out['score_all_mean']:.3f} （{sd['d']:+.3f}）"
                  f"  95%CI [{sd['lo']:+.3f},{sd['hi']:+.3f}]")
            if sd["lo"] > PRACTICAL_SCORE_DELTA:
                print(f"      → 正相关：CI 下界超过实质门槛 {PRACTICAL_SCORE_DELTA}")
            elif sd["hi"] < -PRACTICAL_SCORE_DELTA:
                print(f"      → 负相关：CI 上界低于 −{PRACTICAL_SCORE_DELTA}，该复核维度权重")
            else:
                print(f"      → 无差别/测不出：CI 跨过 ±{PRACTICAL_SCORE_DELTA} —— "
                      f"评分只该做提示、不该做门槛（本样本不足以证伪）")
        if out["top_picked"]:
            print(f"    被反复采纳的:")
            for bv, n, t in out["top_picked"][:5]:
                print(f"      {n} 次  {bv:<14} {str(t)[:40]}")
    return out


# 重复查询的建议门槛：低于这个次数不下结论（与 pick 的「满 5 条才够用」同量级）
MIN_REPEAT = 5


def report(con, only_empty: bool = False, limit: int = 25, picks: bool = True):
    ensure_table(con)
    tot = con.execute("SELECT COUNT(*) n FROM query_log").fetchone()[0]
    if not tot:
        print("  还没有查询记录（跑几次 kb.py search 就有了）")
        return
    empty = con.execute("SELECT COUNT(*) n FROM query_log WHERE n_hits=0").fetchone()[0]
    avg_ms = con.execute("SELECT AVG(ms) a FROM query_log").fetchone()[0] or 0
    slow = con.execute("""SELECT question, ms FROM query_log
                          ORDER BY ms DESC LIMIT 5""").fetchall()

    print(f"═══ 检索观测 ═══")
    print(f"  总查询 {tot} · 空结果 {empty} ({empty/tot*100:.1f}%) · 平均 {avg_ms:.0f}ms")
    print(f"\n  空结果率是这里最有价值的信号 —— 它同时指向两种问题：")
    print(f"    ① 内容缺口（库里确实没有）")
    print(f"    ② 查询改写缺失（有内容但说法不匹配）")
    print(f"  区分两者需要人工看几条，然后决定加内容还是加改写。")

    # ── 有结果但不该信的那些 ──
    #
    # 与「返回空」互补：n_hits>0 不代表找到了东西。检索是语义最近邻，
    # 永远有结果 —— 实测查「Obsidian 双链怎么用」返回的是拉链视频的评论。
    # 这里【不设阈值】（实测相关与无关查询的分数重叠，定不出可靠判据），
    # 只把分数最低的几条摆出来给人看 —— 可疑与否由人判断。
    print()
    print("  ── 分数最低的命中（有结果 ≠ 有答案，仅供人工判断）──")
    _rows = con.execute(
        "SELECT question, hits_json, ts FROM query_log "
        "WHERE hits_json IS NOT NULL AND hits_json != '[]' "
        "ORDER BY ts DESC LIMIT 300").fetchall()
    _flat = []
    for _q, _hj, _ts in _rows:
        try:
            for _h in json.loads(_hj):
                if "score" in _h and _h.get("title"):
                    _flat.append((float(_h["score"]), _q, _h))
        except Exception:
            continue
    _flat.sort(key=lambda x: x[0])
    if not _flat:
        print("    （无带分数的记录 —— 旧日志没有 score 字段，跑几次检索即可）")
    for _s, _q, _h in _flat[:6]:
        print("    %.4f  「%s」" % (_s, str(_q)[:26]))
        print("            → 《%s》 %s" % (str(_h.get("title"))[:34],
                                       str(_h.get("kind") or "")))
    if _flat:
        print("    读法：分数越低越可疑，但不能按阈值一刀切 ——"
              " 相关与无关查询的分数是重叠的。")
    if only_empty or empty:
        print(f"\n  ── 返回空的查询（{'全部' if not only_empty else '只列这些'}）──")
        for r in con.execute("""SELECT question, granularity, ts FROM query_log
                                WHERE n_hits=0 ORDER BY ts DESC LIMIT ?""", (limit,)):
            t = time.strftime("%m-%d %H:%M", time.localtime(r["ts"]))
            print(f"    [{t}] ({r['granularity'] or '-'}) {r['question'][:50]}")

    if not only_empty:
        print(f"\n  ── 最慢的查询 ──")
        for r in slow:
            print(f"    {r['ms']:>7.0f}ms  {r['question'][:48]}")

        # ★ 门槛与跨度：原先 HAVING n>=2 太敏感 —— 实测 58 次查询里「逆向」
        #   11 次、「荒野大镖客2 的水文系统」4 次全挤在一小时内，那都是我自己
        #   测试跑出来的。真实重复应当【分散在多天】（同一个问题反复想起来才查）。
        #   所以：次数要够，并把跨度报出来让人自己判断。
        print(f"\n  ── 重复查询（问过多次 → 该考虑做成主题页）──")
        _rep = con.execute(
            "SELECT question, COUNT(*) n, MIN(ts) t0, MAX(ts) t1 "
            "FROM query_log GROUP BY question HAVING n >= ? "
            "ORDER BY n DESC LIMIT 10", (MIN_REPEAT,)).fetchall()
        if not _rep:
            print(f"    （没有达到门槛的重复 —— 门槛 {MIN_REPEAT} 次）")
        for r in _rep:
            _span_h = (r["t1"] - r["t0"]) / 3600.0
            _tag = ""
            if _span_h < 2:
                _tag = "  ← 集中在 %.0f 分钟里，多半是测试/调试" % (_span_h * 60)
            print(f"    {r['n']:>3}×  {r['question'][:44]}{_tag}")
        if _rep:
            print("    读法：重复多【且分散在多天】才说明该做成主题页；"
                  "集中在一小段时间的多半是测试。")


def main() -> int:
    ap = argparse.ArgumentParser(description="检索的可观测性")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--empty", action="store_true", help="只看返回空的查询")
    ap.add_argument("--clear", action="store_true", help="清空日志")
    a = ap.parse_args()

    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB
    con = connect(DB)
    con.row_factory = __import__("sqlite3").Row

    if a.clear:
        ensure_table(con)
        con.execute("DELETE FROM query_log")
        con.commit()
        print("  已清空查询日志")
    else:
        report(con, only_empty=a.empty)
        print()
        pick_report(con)
    con.close()


if __name__ == "__main__":
    main()
