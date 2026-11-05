"""把「问完之后立刻展开哪个块」这条链接起来 —— 两头的表都在，缺的只是 join。

为什么这条最接近「这条边被走过」（2026-11-05）：

  四条隐式反馈里，粒度最粗的是「块被返回」：`kb_ask` 一次返回 5 个，全记 ——
  而用户可能只读了第一条，其余四条连展开都没有。**那是 0.0004 的噪声级信号。**

  而「问完之后 N 秒内 expand 了哪个块」不一样：

    被返回      候选   噪声级    记入热度，不进正确性
    被 expand   采纳   强信号    进正确性，权重中等
    被 pick     真值   最强      进正确性，权重高一个数量级
    被追问同题  复用   中等      可能上次没答对

  **而这最后一条不需要前端、不需要用户动作，两头的数据已经在了：**

    query_log.question + ts + hits_json   谁问了什么、返回了哪些块
    usage_log.block_id + kind + at        哪个块被展开过

  缺的只是 `usage_log.at` 落在 `query_log.ts` 之后 WINDOW 秒内这个 join。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys

from bili_digest.paths import DB

WINDOW_SEC = 600        # 十分钟内算「这次问答之后的动作」


def link(con, window: int = WINDOW_SEC, limit: int = 40) -> list[dict]:
    """每次 kb_ask 之后窗口内被展开的块 —— 以及它是这次返回的第几个。"""
    exists = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='usage_log'").fetchone()
    if not exists:
        return [{"error": "usage_log 表不存在 —— 还没跑过任何 expand"}];
    queries = con.execute(
        "SELECT id, ts, question, hits_json FROM query_log "
        "WHERE mode = 'ask' ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
    out = []
    for qid, ts, question, hits_json in queries:
        try:
            hits = json.loads(hits_json) if hits_json else []
        except Exception:
            hits = []
        ids = [h.get("block_id") or h.get("id") for h in hits if isinstance(h, dict)]
        # 这次问答之后 window 秒内被展开的块
        rows = con.execute(
            "SELECT block_id, MIN(at) FROM usage_log "
            "WHERE kind = 'expand' AND at > ? AND at <= ? GROUP BY block_id",
            (ts, ts + window)).fetchall()
        for bid, at in rows:
            rank = (ids.index(bid) + 1) if bid in ids else None
            out.append({"question": question, "block_id": bid,
                        "rank_in_answer": rank, "seconds_after": at - ts,
                        "was_returned": rank is not None})
    return out


def cmd_link(args) -> int:
    con = sqlite3.connect(str(DB))
    try:
        rows = link(con, args.window, args.n)
    finally:
        con.close()
    if rows and "error" in rows[0]:
        print(f"  [!] {rows[0]['error']}")
        return 1
    if args.json:
        sys.stdout.buffer.write(json.dumps(rows, ensure_ascii=False).encode("utf-8"))
        sys.stdout.buffer.write(b"\n")
        return 0
    adopted = [r for r in rows if r["was_returned"]]
    outside = [r for r in rows if not r["was_returned"]]
    print()
    print(f"  窗口 {args.window}s 内被展开的块：{len(rows)} 次")
    print(f"    其中「这次答案里返回过的」  {len(adopted)}   <- 采纳信号")
    print(f"    其中「没在这次答案里」      {len(outside)}   <- 用户自己找的，另一回事")
    print()
    for r in rows[:20]:
        rank = r["rank_in_answer"]
        mark = f"第 {rank} 条" if rank else "不在答案里"
        print(f"  {r['seconds_after']:>5}s  #{r['block_id']}  {mark}   {(r['question'] or '')[:30]}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="kb-usage")
    p.add_argument("--window", type=int, default=WINDOW_SEC)
    p.add_argument("--n", type=int, default=40)
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_link)
    a = p.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    raise SystemExit(main())