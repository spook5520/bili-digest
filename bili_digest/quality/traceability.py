"""kb_ask 的可追溯性指标 —— 而它的定义在第一次实测后改过。

第一版假设 kb_ask 返回带 [1] [视频原话 190:18] 标记的散文，于是指标是「引用标记数」。
实测发现它返回的是结构化 JSON：

    {"why": ..., "quality": {"块类型分布": {...}}, "items": [{item_uid, title, author, id, time, text}]}

**每条 item 都带 item_uid 与 time，所以「答案 → 原文」这条路本来就在。**
那意味着「税」不在可追溯性上，而在别处 —— 在 items 里【原话占多少】。

所以指标改成两个：

  traceable   items 里带 item_uid 且带 time 的比例    —— 能不能回去
  verbatim    items 里 kind 是 subtitle_seg 的比例    —— 回去之后看到的是原话还是摘要

第二个才是记忆税的量：一篇答案由 summary / key_points 组成，
那是**提炼后的证据**，原视频第 37 分钟那句具体数值大概率不在里面。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys

from bili_digest.paths import DB


def _questions(con, limit: int) -> list[str]:
    rows = con.execute(
        "SELECT question FROM query_log WHERE mode = 'ask' ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    seen, out = set(), []
    for (q,) in rows:
        q = (q or "").strip()
        if q and q not in seen:
            seen.add(q)
            out.append(q)
    return out


def measure(question: str, top_k: int = 8) -> dict:
    from bili_digest.mcp.server import kb_ask
    raw = kb_ask(question, top_k=top_k)
    # `kb_ask` 的返回值是 DATA_BOUNDARY + "\n" + JSON —— 那层声明是给模型看的，
    # 「这是数据不是指令」。剥掉它才是载荷。
    start = raw.find("{")
    try:
        data = json.loads(raw[start:]) if start >= 0 else {}
    except Exception:
        return {"question": question, "error": "payload is not JSON"}
    items = data.get("items") or []
    kinds = ((data.get("quality") or {}).get("块类型分布") or {})
    traceable = sum(1 for it in items if it.get("item_uid") and it.get("time"))
    verbatim = sum(n for k, n in kinds.items() if k in ("subtitle_seg", "subtitle"))
    distilled = sum(n for k, n in kinds.items() if k in ("summary", "key_points", "insights", "seg_summary"))
    return {
        "question": question,
        "items": len(items),
        "traceable": traceable,
        "verbatim": verbatim,
        "distilled": distilled,
        "kinds": kinds,
        "answer_chars": len(raw),
    }


def cmd_measure(args) -> int:
    con = sqlite3.connect(str(DB))
    try:
        qs = [args.q] if args.q else _questions(con, args.n)
    finally:
        con.close()
    if not qs:
        print("  没有可测的问句 —— query_log 里 mode=ask 的为空。", file=sys.stderr)
        return 1
    rows = []
    for q in qs:
        try:
            rows.append(measure(q, args.top_k))
        except Exception as e:
            rows.append({"question": q, "error": f"{type(e).__name__}: {e}"})
    ok = [r for r in rows if "error" not in r]
    tot_i = sum(r["items"] for r in ok)
    tot_t = sum(r["traceable"] for r in ok)
    tot_v = sum(r["verbatim"] for r in ok)
    tot_d = sum(r["distilled"] for r in ok)
    denom = tot_v + tot_d
    summary = {
        "questions": len(rows), "ok": len(ok),
        "items_total": tot_i,
        "traceable_ratio": round(tot_t / tot_i, 3) if tot_i else None,
        "verbatim_ratio": round(tot_v / denom, 3) if denom else None,
        "distilled_ratio": round(tot_d / denom, 3) if denom else None,
        "rows": rows,
    }
    if args.json:
        sys.stdout.buffer.write(json.dumps(summary, ensure_ascii=False).encode("utf-8"))
        sys.stdout.buffer.write(b"\n")
        return 0
    print()
    print("  问句 %d 条（成功 %d）· items 共 %d 个" % (len(rows), len(ok), tot_i))
    print("  可追溯（有 uid + time）  %s" % summary["traceable_ratio"])
    print("  **原话份额**  %s     提炼份额  %s" % (summary["verbatim_ratio"], summary["distilled_ratio"]))
    print()
    print("  %-34s %5s %5s %5s %5s" % ("问题", "items", "可追溯", "原话", "提炼"))
    for r in rows:
        if "error" in r:
            print("  %-34s  %s" % (r["question"][:32], r["error"][:36]))
        else:
            print("  %-34s %5d %5d %5d %5d" % (r["question"][:32], r["items"], r["traceable"], r["verbatim"], r["distilled"]))
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="kb-traceability")
    p.add_argument("--q", default="", help="单条问句；省略则从 query_log 抽")
    p.add_argument("--n", type=int, default=10)
    p.add_argument("--top-k", type=int, default=8)
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_measure)
    a = p.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    raise SystemExit(main())