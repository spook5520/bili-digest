#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""对单个视频走完整流程：抓取 → 入库 → 判定 → 提炼 → 展示

用法：
  python digest_one.py BVxxxxxxxxxx
  python digest_one.py BVxxxxxxxxxx meta,sub          # 指定源（省请求降风控）
  python digest_one.py BVxxxxxxxxxx meta,sub,dm,reply --no-force

注意：本模块**不在 import 时执行任何动作**（早期版本有这个问题 ——
`import digest_one` 会跑完整流程并花掉一次 LLM 调用）。
"""

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


import sys
import time
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent

DEFAULT_SOURCES = "meta,sub,dm,reply"


def digest_one(bv: str, sources: str = DEFAULT_SOURCES,
               force: bool = True, do_fetch: bool = True) -> dict:
    """抓取并总结一个视频，返回展示用的结构化结果

    force=True 时重跑提炼（用于素材更新后）。已有提炼且 force=False 则跳过。
    """
    from bili_digest.ingest import refine
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB

    con = connect(DB)
    t0 = time.time()
    try:
        # ── 1. 抓取 ──
        print(f"[1/4] 抓取 {bv}（源 {sources}）…")
        ok, msg = refine.step_fetch(bv, sources=sources, force=False)
        print(f"      {msg}")
        if not ok:
            raise RuntimeError(f"抓取失败: {msg}")

        # ── 2. 入库 ──
        print("[2/4] 入库 …")
        r2 = refine.step_import(con, bv)
        if r2.get("error") or r2.get("skipped"):
            raise RuntimeError(f"入库失败: {r2}")
        blocks = {k: v for k, v in (r2.get("blocks") or {}).items() if v}
        print(f"      {blocks}")
        uid = r2["uid"]

        # ── 3. 判定（类型 / 素材够不够 / 保留）──
        # 先标记「用户手动关注」：用户直接给 BV 号要求总结，这比收藏更强的
        # 意图信号。不记录的话该条目会按「不在收藏夹的普通视频」评分，
        # 可能被判 discarded（实测 BVxxxxxxxxxx 得 0.1483 < 阈值 0.18）。
        from bili_digest.schema.core_schema import mark_manual
        marked = mark_manual(con, uid, note="用户指定")
        if marked:
            print("[3/4] 已标记为用户手动关注（参与评分，marked 维度 +0.20）")

        from bili_digest.distill import evidence
        ev = evidence.gather(con, uid)
        v = refine.step_judge(con, uid, verbose=False)
        con.commit()
        print("[3/4] 判定")
        print(f"      标题 {ev['title']}")
        print(f"      类型 {'+'.join(v.content_kinds)} · {v}")
        print(f"      素材 字幕 {ev['n_subtitle']}行/{ev['sub_chars']}字 · "
              f"弹幕 {ev['n_danmaku']} · 评论 {ev['n_comment']}")
        print(f"      依据 {v.evidence_used}")

        if v.extractable is False:
            print("      素材不足，不提炼（但内容已入库，可检索）")
            return {"uid": uid, "skipped": True, "verdict": v, "evidence": ev}

        # ── 4. 提炼 ──
        print("[4/4] 提炼 …")
        from bili_digest.distill import extract
        refine.step_extract(con, uid, verbose=True, force=force)
        con.commit()
        d = extract.get_derived(con, uid)
        if not d or not d.get("summary"):
            raise RuntimeError("提炼失败")

        n_new = con.execute(
            "SELECT COUNT(*) FROM content_block cb WHERE NOT EXISTS "
            "(SELECT 1 FROM vec_state v WHERE v.block_id=cb.id)").fetchone()[0]

        return {"uid": uid, "derived": d, "verdict": v, "evidence": ev,
                "blocks": blocks, "seconds": round(time.time() - t0, 1),
                "unindexed": n_new}
    finally:
        con.close()


def render(result: dict) -> None:
    """把结果打印成人可读形式"""
    from bili_digest.distill import extract
    if result.get("skipped"):
        return
    d = result["derived"]
    ev = result["evidence"]

    print()
    print("=" * 74)
    print(f"  {ev['title']}")
    print("=" * 74)
    print(f"\n【摘要】\n  {d.get('summary')}")

    for key, label in (("key_points", "要点"), ("audience", "观众视角")):
        items = d.get(key) or []
        if items:
            print(f"\n【{label}】{len(items)} 条")
            for i, p in enumerate(items, 1):
                print(f"  {i}. {p}")

    tp = d.get("topics") or []
    if tp:
        print(f"\n【主题词】{', '.join(map(str, tp))}")

    ins = d.get("insights") or []
    if ins:
        print(f"\n【洞察】{len(ins)} 条（引用块可回查原文）")
        for i, it in enumerate(ins, 1):
            if isinstance(it, dict):
                print(f"  {i}. {it.get('claim')}")
                if it.get("cites"):
                    print(f"     ↳ 引用块 {it['cites']}")
            else:
                print(f"  {i}. {it}")

    sc = d.get("scores") or {}
    print("\n【评分】")
    for k in extract.SCORE_KEYS:
        print(f"  {k:<16} {sc.get(k)}")
    if sc.get("mean") is not None:
        # 只给人看，**不要拿这个数排序或筛选**（见 extract.py 里 total/mean 那段说明）
        print(f"  {'mean':<16} {sc['mean']}  （仅供人读，五维正交，平均无排序意义）")
    if sc.get("reason"):
        print(f"  依据: {sc['reason']}")

    print(f"\n  用时 {result['seconds']}s")
    if result.get("unindexed"):
        print(f"  [!] 有 {result['unindexed']} 块尚未进索引 "
              f"→ 跑 python build_kb_index.py 后即可检索")


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="抓取并总结单个视频")
    ap.add_argument("bvid")
    ap.add_argument("sources", nargs="?", default=DEFAULT_SOURCES,
                    help=f"抓取源，默认 {DEFAULT_SOURCES}")
    ap.add_argument("--no-force", action="store_true",
                    help="已有提炼则跳过（默认重跑）")
    a = ap.parse_args()

    r = digest_one(a.bvid, a.sources, force=not a.no_force)
    render(r)


if __name__ == "__main__":
    main()
