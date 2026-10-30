#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
graph_health —— 图谱的失效检查与清理

背景（自反馈得到）
    用 一个讲 GraphRAG 的视频当实验对象，它和它的评论
    提出的工程痛点里，第一条是：
      「图谱不会随文档更新同步删除，导致回答错误，希望加上来源追踪与失效机制」

    拿这条检验本项目，实测：
      · 悬空边 0（会悬空的情况我手工重建过）
      · 但 **28/840 条边的一侧「无内容」** —— 条目存在、边存在、
        可这一侧根本没抓到过内容。这类边是「空壳关联」：
        图谱看起来连上了，实际上没有可依据的内容。

    它与此前发现的「孤儿向量」是同一个模式：
      孤儿向量  vec_state 指向已删除的块
      空壳边    edge 关联了没有内容的条目
    共同点：**派生物缺乏「基于内容的有效性检查」**。

    项目里其实已有正确做法的先例 —— 增量提炼用 material_state 指纹
    判断「素材是否变化」。所以修法是把「按内容判定有效性」用到图谱上，
    而不是发明新机制。

两类无效边
    悬空边   src/dst 不在 item 表（删条目造成）
    空壳边   两侧有一侧没有 content_block（抓取失败或未导入）

用法
    python graph_health.py            只检查
    python graph_health.py --purge    删除无效边
    python graph_health.py --strict   把「一侧内容过少（<min_blocks）」也算无效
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
import sys
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent


def check(con, min_blocks: int = 1, verbose: bool = True) -> dict:
    """检查两类无效边

    min_blocks=1 时空壳边的定义是「完全没有内容」；
    strict 模式下可以调高（如 3），把「内容极少」也视为不足以支撑关联。
    """
    dangling = con.execute("""
        SELECT COUNT(*) n FROM edge
        WHERE src NOT IN (SELECT uid FROM item)
           OR dst NOT IN (SELECT uid FROM item)""").fetchone()["n"]

    hollow = con.execute("""
        SELECT COUNT(*) n FROM edge e
        WHERE (SELECT COUNT(*) FROM content_block cb WHERE cb.item_uid=e.src) < ?
           OR (SELECT COUNT(*) FROM content_block cb WHERE cb.item_uid=e.dst) < ?""",
        (min_blocks, min_blocks)).fetchone()["n"]

    total = con.execute("SELECT COUNT(*) n FROM edge").fetchone()["n"]

    if verbose:
        print(f"  边总数 {total}")
        print(f"  悬空边（src/dst 不在 item 表）  {dangling}"
              f"  {'✓' if dangling == 0 else '✗'}")
        print(f"  空壳边（一侧内容 < {min_blocks} 块）    {hollow}"
              f"  {'✓' if hollow == 0 else '✗'}")
        if hollow:
            rows = con.execute("""
                SELECT e.kind, e.src, e.dst, e.note,
                       (SELECT COUNT(*) FROM content_block cb WHERE cb.item_uid=e.src) a,
                       (SELECT COUNT(*) FROM content_block cb WHERE cb.item_uid=e.dst) b
                FROM edge e
                WHERE (SELECT COUNT(*) FROM content_block cb WHERE cb.item_uid=e.src) < ?
                   OR (SELECT COUNT(*) FROM content_block cb WHERE cb.item_uid=e.dst) < ?
                LIMIT 5""", (min_blocks, min_blocks)).fetchall()
            print(f"    样例:")
            for r in rows:
                print(f"      [{r['kind']}] {r['src'].split(':')[-1]}({r['a']}块) ↔ "
                      f"{r['dst'].split(':')[-1]}({r['b']}块)")
    return {"total": total, "dangling": dangling, "hollow": hollow,
            "min_blocks": min_blocks}


def purge(con, min_blocks: int = 1, verbose: bool = True) -> dict:
    """删除无效边

    为什么是「删」而不是「保留但标记」：
      无效边在遍历时只是噪声（graph.neighbors / expand 会返回它们，
      但没有内容可看）。项目里没有「边的历史价值」这种需求 ——
      内容抓回来时重建图谱会自动补上。
    """
    n_d = con.execute("""
        DELETE FROM edge
        WHERE src NOT IN (SELECT uid FROM item)
           OR dst NOT IN (SELECT uid FROM item)""").rowcount
    n_h = con.execute("""
        DELETE FROM edge e
        WHERE (SELECT COUNT(*) FROM content_block cb WHERE cb.item_uid=e.src) < ?
           OR (SELECT COUNT(*) FROM content_block cb WHERE cb.item_uid=e.dst) < ?""",
        (min_blocks, min_blocks)).rowcount
    con.commit()
    if verbose:
        print(f"  删除悬空边 {n_d} · 空壳边 {n_h}")
    return {"purged_dangling": n_d, "purged_hollow": n_h}


def main():
    ap = argparse.ArgumentParser(description="图谱失效检查与清理")
    ap.add_argument("--purge", action="store_true")
    ap.add_argument("--strict", action="store_true",
                    help="一侧内容 <3 块也算无效")
    ap.add_argument("--min-blocks", type=int, default=None)
    a = ap.parse_args()

    from core_schema import connect
    from paths import DB
    con = connect(DB)
    con.row_factory = __import__("sqlite3").Row

    mb = a.min_blocks if a.min_blocks is not None else (3 if a.strict else 1)
    print(f"═══ 图谱失效检查（min_blocks={mb}）═══")
    check(con, mb)
    if a.purge:
        print(f"\n═══ 清理 ═══")
        purge(con, mb)
        print(f"\n═══ 清理后 ═══")
        check(con, mb)
    con.close()


if __name__ == "__main__":
    main()
