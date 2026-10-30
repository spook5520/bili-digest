#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""重提炼：只对「字幕可信」的已提炼条目重跑

为什么需要区分：
  上一轮把字幕抽样改成按字符预算自适应（短句字幕 12 → 37 条），
  实测能让 depth +1、摘要更具体。但它只对【字幕可信】的条目有效。
  另一类条目得分低是应该的（B站 AI 字幕串轨，字幕内容与视频无关）——
  对它们重跑是浪费 LLM 调用。

判据（A/B 分类）：
  A 抽样受益  有字幕且 subtitle_suspect 为假 → 重跑
  B 字幕问题  有字幕但可疑，或无字幕     → 跳过并标注

用法：
  python retry_distill.py --check     只看分类
  python retry_distill.py --apply     重跑 A 类
"""

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)
import paths  # noqa: E402,F401


import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent
from paths import DB  # noqa: E402


def classify_items(con) -> dict:
    import classify
    import extract
    out = {"A": [], "B": [], "skip": []}
    rows = con.execute("""
        SELECT d.item_uid, i.item_id, i.title, i.duration_sec, i.extras,
               (SELECT content FROM derived d2 WHERE d2.item_uid=d.item_uid
                AND d2.kind='scores') sc,
               (SELECT content FROM derived d2 WHERE d2.item_uid=d.item_uid
                AND d2.kind='summary') sm,
               (SELECT COUNT(*) FROM content_block cb
                WHERE cb.item_uid=d.item_uid AND cb.kind='subtitle') nsub
        FROM derived d JOIN item i ON i.uid=d.item_uid WHERE d.kind='summary'
    """).fetchall()
    for r in rows:
        try:
            sc = json.loads(r["sc"]) if r["sc"] else {}
        except (ValueError, TypeError):
            sc = {}
        depth = sc.get("depth")
        mean = sc.get("mean")
        nsub = r["nsub"] or 0
        entry = {"uid": r["item_uid"], "item_id": r["item_id"],
                 "title": r["title"], "depth": depth, "mean": mean, "nsub": nsub}

        # 判据一：没有字幕 → 抽样优化对它无效
        if nsub < 10:
            entry["why"] = f"无字幕（{nsub} 条）—— 抽样优化无效"
            out["skip"].append(entry)
            continue

        # 判据二：classify 判「素材不足」→ 重跑必然早退
        # （实测 4 条白跑：字幕只有 115~169 字，低于 MIN_CHARS_FOR_DIGEST=200。
        #  它们本来有提炼结果，是早先阈值不同时产的 —— 属于历史遗留，
        #  重跑只会在 classify 那里早退，不会有新结果。）
        try:
            v = classify.classify_item(con, r["item_uid"])
            if v.extractable is False:
                entry["why"] = f"classify 判素材不足（{v.reason[:28]}）→ 重跑必早退"
                out["skip"].append(entry)
                continue
        except Exception as e:
            entry["why"] = f"classify 失败：{type(e).__name__}"
            out["skip"].append(entry)
            continue

        # 判据三：字幕可疑（B站串轨）→ 重跑只会基于错素材
        sus = extract.subtitle_suspect(con, r["item_uid"], r)
        if sus["suspect"]:
            entry["why"] = f"字幕可疑：{sus['reason']}"
            out["B"].append(entry)
            continue

        # 判据四：质量已达标 → 重跑是浪费
        #   用 depth 与 mean 双条件：实测 BVxxxxxxxxxx 的 depth 只有 2 但 mean 4.0
        #   （19 分钟视频被合理概括成一段流程说明），只看 depth 会误判它需重跑。
        if (depth is not None and depth >= 3) or (mean is not None and mean >= 3.5):
            entry["why"] = f"已达标（depth {depth} / mean {mean}）"
            out["skip"].append(entry)
            continue

        entry["why"] = f"depth {depth} / mean {mean}、字幕 {nsub} 条 → 抽样优化受益"
        out["A"].append(entry)
    return out


def main():
    ap = argparse.ArgumentParser(description="重提炼字幕可信的条目")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()

    con = sqlite3.connect(str(DB))
    con.row_factory = sqlite3.Row
    c = classify_items(con)

    if a.check or not a.apply:
        print(f"  A 类「抽样受益」{len(c['A'])} 条（建议重跑）:")
        for x in sorted(c["A"], key=lambda y: (y["depth"] or 9)):
            print(f"    depth {x['depth']}  字幕 {x['nsub']:>4} 条  "
                  f"{x['item_id']:<14} {str(x['title'])[:30]}")
        print(f"\n  B 类「字幕串轨」{len(c['B'])} 条（重跑无用，应等字幕修复）:")
        for x in c["B"]:
            print(f"    {x['item_id']:<14} {str(x['title'])[:30]:<32} {x['why'][:36]}")
        print(f"\n  跳过 {len(c['skip'])} 条:")
        for x in c["skip"][:6]:
            print(f"    {x['item_id']:<14} {str(x['title'])[:28]:<30} {x['why'][:34]}")
        con.close()
        return

    # 重跑 A 类
    import extract
    print(f"  重跑 {len(c['A'])} 条…")
    t0 = time.time()
    ok = fail = 0
    for i, x in enumerate(sorted(c["A"], key=lambda y: (y["depth"] or 9)), 1):
        it = con.execute("SELECT title,duration_sec,extras FROM item WHERE uid=?",
                         (x["uid"],)).fetchone()
        print(f"\n  [{i}/{len(c['A'])}] {x['item_id']}  {str(x['title'])[:34]}")
        before = x["depth"]
        try:
            r = extract.extract_item(con, x["uid"], force=True, verbose=False)
            if not r:
                print("       提炼未产出（素材不足？）")
                fail += 1
                continue
            sc = con.execute("SELECT content FROM derived WHERE item_uid=? "
                             "AND kind='scores'", (x["uid"],)).fetchone()
            after = (json.loads(sc["content"]).get("depth") if sc else None)
            arrow = "↑" if (after or 0) > (before or 0) else \
                    ("=" if after == before else "↓")
            print(f"       depth {before} → {after} {arrow}")
            ok += 1
        except Exception as e:
            print(f"       失败 {type(e).__name__}: {str(e)[:56]}")
            fail += 1
        time.sleep(1)

    print(f"\n  ✓ 重跑 {ok} 条成功，{fail} 条失败，用时 {(time.time()-t0)/60:.1f} 分钟")
    if ok:
        print("  [!] 提炼结果变了 → 建议重建索引（partialed_search 用 subtitle_seg，"
              "提炼不影响索引；但笔记/合成分可能引用旧摘要）")
    con.close()


if __name__ == "__main__":
    main()
