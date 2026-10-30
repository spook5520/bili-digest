#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
backfill_meta —— 从 raw.sqlite 补回 item.extras 的缺失字段（tags / tname 等）

为什么需要：
  抓取时 raw.sqlite 的 meta 表里有 tags（如「科技猎手,学习,frida教程」）与
  tname（分区），但入库到 knowledge.db 时没带过去 ——
  adapters 那处按 B站 API 的 [{tag_name}] 结构处理逗号串，抛 AttributeError
  （实测：全库 0/314 有 tags）。

  tags 是 classify.py 判断「值不值得提炼」的主要依据（区分音乐/教程），
  缺失会导致只能靠标题猜，判定质量下降。

做法：
  · 只补【缺失】的键，不覆盖已有值（现有数据可能经过人工修正）
  · 幂等：可反复跑
  · raw.sqlite 是 key-value 结构（meta 表：k/v 两列）

用法：
  python backfill_meta.py --check    只看能补多少
  python backfill_meta.py --apply    执行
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


import json
import sqlite3
import sys
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent
from classify import norm_tags  # noqa: E402
from paths import DIGEST_DIR  # noqa: E402

# raw.sqlite 的 meta 键 → item.extras 的键
# 只搬「判定与统计需要」的字段，不搬正文
WANT = {
    "tags": "tags",
    "tname": "tname",
    "desc": "desc",
    "view": "view",
    "danmaku": "danmaku_count",
    "reply": "reply_count",
    "like": "like",
}


def _read_raw(bvid: str) -> dict:
    """读 raw.sqlite 的 meta（key-value 结构）"""
    p = DIGEST_DIR / bvid / "raw.sqlite"
    if not p.exists():
        return {}
    con = sqlite3.connect(str(p))
    try:
        kv = {r[0]: r[1] for r in con.execute("SELECT k, v FROM meta")}
    except sqlite3.OperationalError:
        kv = {}
    finally:
        con.close()
    return kv


def collect(db: str, verbose: bool = True) -> dict:
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row

    rows = con.execute(
        "SELECT uid, item_id, extras FROM item WHERE platform='bilibili'"
    ).fetchall()

    plan = []      # (uid, {key: value}, 来源)
    no_raw = 0
    for r in rows:
        try:
            cur = json.loads(r["extras"] or "{}") or {}
        except (ValueError, TypeError):
            cur = {}
        if cur.get("tags"):
            continue                       # 已有 tags，跳过
        kv = _read_raw(r["item_id"])
        if not kv:
            no_raw += 1
            continue
        add = {}
        for raw_k, ex_k in WANT.items():
            v = kv.get(raw_k)
            if v in (None, "", []):
                continue
            if isinstance(v, str) and not v.strip():
                continue
            if ex_k in cur and cur[ex_k] not in (None, ""):
                continue                   # 不覆盖已有
            add[ex_k] = norm_tags(v) if ex_k == "tags" else v
        if add:
            plan.append((r["uid"], r["item_id"], cur, add))

    if verbose:
        print(f"  扫描 {len(rows)} 条（B站）")
        print(f"  有 raw.sqlite 且可补: {len(plan)} 条")
        print(f"  无 raw.sqlite（尚未抓取）: {no_raw} 条")
        for uid, bv, cur, add in plan[:8]:
            keys = ", ".join(add)
            tg = add.get("tags")
            extra = f"  tags={tg[:3]}" if tg else ""
            print(f"    {bv:<14} +{keys}{extra}")
        if len(plan) > 8:
            print(f"    … 另 {len(plan)-8} 条")
    con.close()
    return {"plan": plan, "n_scan": len(rows), "no_raw": no_raw}


def apply(db: str, verbose: bool = True) -> dict:
    c = collect(db, verbose=verbose)
    plan = c["plan"]
    if not plan:
        if verbose:
            print("  无需补写")
        return {"updated": 0}

    con = sqlite3.connect(db)
    n = 0
    for uid, bv, cur, add in plan:
        cur.update(add)
        con.execute("UPDATE item SET extras=?, updated_at=strftime('%s','now') "
                    "WHERE uid=?", (json.dumps(cur, ensure_ascii=False), uid))
        n += 1
    con.commit()

    # 补 tag 表（标签检索用）
    tagged = 0
    for uid, bv, cur, add in plan:
        for t in (add.get("tags") or []):
            try:
                con.execute(
                    "INSERT OR IGNORE INTO tag(item_uid,name,kind,source) "
                    "VALUES(?,?,?,?)", (uid, t, "system", "bilibili"))
                tagged += 1
            except sqlite3.OperationalError:
                pass
    con.commit()
    con.close()
    if verbose:
        print(f"\n  ✓ 补写 {n} 条 item.extras，新增 {tagged} 条 tag 记录")
        print("  [!] 标签变了 → classify 判定会变，建议重跑："
              "python kb.py retier")
    return {"updated": n, "tags_added": tagged}


def main():
    import argparse
    ap = argparse.ArgumentParser(description="从 raw.sqlite 补回 item.extras 字段")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--db", default=None)
    a = ap.parse_args()

    from paths import DB
    db = a.db or str(DB)
    if a.apply:
        apply(db)
    else:
        collect(db)


if __name__ == "__main__":
    main()
