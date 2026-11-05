#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""seg_summary —— 为长视频生成「段落导航摘要」

它解决什么
    一个 40 分钟的视频被切成 40~60 个字幕段，检索能定位到「哪一段」，
    但每一段是几百字的连续字幕 —— 用户看到的是一大坨文字，
    看不出这一段到底在讲什么。seg_summary 给每一段配一句话，
    于是「这个视频分几块、每块讲什么」一眼可见，也让「我不记得原话、
    只记得大意」这类查询多一个入口。

为什么之前只有 8 条
    它是试点：核心链路（切段 / 检索 / 提炼）都通了，但只跑了 8 个条目。
    而评测里最接近真实回忆的「改写查询」档，素材正是 seg_summary ——
    样本上限被这 8 条卡住（σ 太大，测不出参数差异）。
    这个脚本就是把它补齐。

用法
    python seg_summary.py --limit 20            # 看会生成什么（不写库）
    python seg_summary.py --limit 200 --write    # 实际生成
    python build_kb_index.py && python keywords.py --build   # 之后重建索引

成本
    每个条目一次 LLM 调用（约 6~10 秒）。条目多时建议后台跑。

关于「字幕串轨」
    B站偶尔返回与本视频无关的字幕轨道（实测遇到过：标题是内核编译教程，
    字幕却是英文歌词）。这类条目的段摘要会忠实反映错误素材 ——
    本脚本不试图判定它（词汇重合度之类的判据实测不可靠：
    标题党视频的重合度同样接近 0），只是把加工做干净。
"""
import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


import argparse
import json
import sys
import time
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent

from bili_digest.schema.core_schema import block_hash, connect, now_sec  # noqa: E402
from bili_digest.paths import DB  # noqa: E402

PROMPT = """下面是一个视频按内容分段后的文本，每段是连续的字幕。

给【每一段】写一句不超过 28 字的摘要，说明这一段实际在讲什么。

要求：
- 保留该段的具体信息（人名、术语、数字、结论），不要泛化成「介绍了某话题」
- 陈述句，不要「本段讲述」「作者认为」这类前缀
- 段号一一对应，不要合并或跳过

只输出 JSON：{"segments": ["1|摘要", "2|摘要", ...]}

分段内容：
{body}"""

# 每段喂给模型的字符上限：控制总长度（成本与上下文）
SEG_CHARS = 220
# 结果短于这个长度就认为没生成出东西（多见于只有 1~2 段的条目）
MIN_RESULT = 40


def segments_of(con, uid) -> list:
    rows = con.execute("""
        SELECT seq, text FROM content_block
        WHERE item_uid=? AND kind='subtitle_seg'
        ORDER BY COALESCE(seq, 0), id
    """, (uid,)).fetchall()
    return [(r["seq"], (r["text"] or "").strip())
            for r in rows if (r["text"] or "").strip()]


def render(items) -> str:
    """["1|说明", …] → "第1段：说明  第2段：说明"

    与 migrate_unify_content 的渲染口径一致：这个形态是要进向量与 FTS 的，
    直接 dumps JSON 会让键名、括号、引号都变成检索噪声。
    """
    parts = []
    for ln in items:
        ln = str(ln).strip()
        if not ln:
            continue
        if "|" in ln:
            idx, desc = ln.split("|", 1)
            parts.append("第%s段：%s" % (idx.strip(), desc.strip()))
        else:
            parts.append(ln)
    return "  ".join(parts)


def generate_one(con, uid: str, timeout: int = 180) -> tuple:
    """返回 (文本, 错误说明)"""
    from bili_digest.distill.extract import call_llm
    segs = segments_of(con, uid)
    if not segs:
        return None, "无 subtitle_seg"
    body = "\n".join("第%d段：%s" % (i, t[:SEG_CHARS])
                     for i, (_s, t) in enumerate(segs, 1))
    # 用 replace 而不是 format：提示词里的 JSON 示例 {"segments": […]} 会被
    # str.format 当成占位符，报 KeyError: '"segments"'。
    try:
        raw = call_llm(PROMPT.replace("{body}", body), timeout=timeout)
        items = (json.loads(raw) or {}).get("segments") or []
    except Exception as e:
        return None, "%s: %s" % (type(e).__name__, str(e)[:60])
    if not items:
        return None, "模型没返回 segments"
    text = render(items)
    if len(text) < MIN_RESULT:
        return None, "结果过短（该条目分段太少，配不出导航价值）"
    return text, ""


def pending(con, limit: int) -> list:
    """待生成：有字幕段、但还没有段摘要的条目（段数多的优先）"""
    # ⚠ 2026-11-06 TAOCP 审计：原查询 35.88 ms，等价改写 0.05 ms —— 718×。
    #
    #   原写法 `NOT IN (SELECT ...)` + `DISTINCT` + 相关子查询 COUNT：
    #   EXPLAIN 显示 SEARCH cb USING COVERING INDEX (ANY(item_uid) AND kind=?)
    #   —— **对每个 uid 各跑一次 COUNT**，随 seg 块数线性增长（现 9,419 块）。
    #
    #   改写三处：
    #     ① NOT IN → NOT EXISTS（SQLite 对前者不做 anti-join 优化）
    #     ② 相关子查询 COUNT → LEFT JOIN + GROUP BY（一次扫描出所有计数）
    #     ③ DISTINCT 去掉 —— GROUP BY item_uid 已经去重
    return con.execute("""
        SELECT cb.item_uid AS uid, i.title AS title, COUNT(*) AS n_seg
        FROM content_block cb
        JOIN item i ON i.uid = cb.item_uid
        WHERE cb.kind='subtitle_seg'
          AND NOT EXISTS (SELECT 1 FROM content_block d
                          WHERE d.item_uid = cb.item_uid AND d.kind='seg_summary')
        GROUP BY cb.item_uid
        ORDER BY n_seg DESC
        LIMIT ?
    """, (limit,)).fetchall()


def run(limit: int = 20, write: bool = False) -> dict:
    con = connect(DB)
    con.row_factory = __import__("sqlite3").Row
    todo = pending(con, limit)
    total = con.execute("SELECT COUNT(DISTINCT item_uid) FROM content_block "
                        "WHERE kind='subtitle_seg'").fetchone()[0]
    done = con.execute("SELECT COUNT(DISTINCT item_uid) FROM content_block "
                       "WHERE kind='seg_summary'").fetchone()[0]
    print("  已有 %d / %d 条（有字幕段的条目）· 本次处理 %d 条\n"
          % (done, total, len(todo)))

    ok = fail = 0
    for r in todo:
        uid, title, n = r["uid"], r["title"], r["n_seg"]
        print("  %-14s %s  (%d 段)" % (uid.split(":")[-1], (title or "")[:36], n))
        t0 = time.time()
        text, err = generate_one(con, uid)
        if not text:
            print("      ✗ %s" % err)
            fail += 1
            continue
        print("      %.0fs · %d 字" % (time.time() - t0, len(text)))
        if write:
            con.execute(
                "INSERT INTO content_block(item_uid,kind,text,hash,origin,"
                "producer,created_at,info_len) VALUES(?,?,?,?,?,?,?,?)",
                (uid, "seg_summary", text, block_hash("seg_summary", text),
                 "derived", "seg_summary", now_sec(),
                 __import__("bili_digest.schema.core_schema", fromlist=["x"]).info_len(text)))
            con.commit()
        ok += 1

    print("\n  完成 %d · 跳过 %d%s"
          % (ok, fail, "" if write else "（演练：未写库，加 --write 落库）"))
    if write and ok:
        print("  接着跑：python build_kb_index.py && python keywords.py --build")
    con.close()
    return {"ok": ok, "skip": fail}


def main() -> int:
    ap = argparse.ArgumentParser(description="为长视频生成段落导航摘要")
    ap.add_argument("--limit", type=int, default=20, help="本批处理多少条（默认 20）")
    ap.add_argument("--write", action="store_true", help="写库（默认只演练）")
    a = ap.parse_args()
    r = run(a.limit, a.write)
    return 0 if r["ok"] or not a.write else 1


if __name__ == "__main__":
    raise SystemExit(main())
