"""给检索加「形式线索」过滤（时长 / 块数）—— 补上那个明确的功能缺口

缺口从哪来
    按「检索策略决定内容构建」（INTERACT 2025 的 Obsidian 案例研究）逐条核对
    「用户会怎么问」与「库里存了什么」，发现十类线索里六类全通、三类半通：

        内容 / 时间 / 来源 / 动作 / 主题 / 情境   ✓ 全通
        感受（annotation 能存能搜，但没入口提示）  ~ 半通
        形式（duration_sec / 块数都有，但没查询入口）~ 半通
        规律性（无对应结构）                      ✗ 断的

    这里补「形式」这一类。它是最明确的一个：
    数据早就在 item.duration_sec 里（每个条目都有），
    而用户确实会这么想：「那个很长的教程」「那个弹幕特别多的视频」。

    「规律性」那类不碰 —— 那是跨场景推论（论文研究研究者记笔记，
    本项目是收藏视频），而且我用来做代理的「主题词碎片度」不可靠
    （93% 的主题词只覆盖 1 个条目，这既可能说明内容确实独特，
     也可能说明主题提取太碎）。不凭不可靠的代理加结构。

实现：与时间过滤同构
    时间过滤的做法是先算出 keep_uids 再筛（不是逐条查库），
    这里沿用同一形状：form_filter(con, uids, ...) → 命中的 uid 集合，
    在 hybrid 的主循环里与 keep_uids 合并判断。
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


import sqlite3
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")


def form_filter(con, uids, min_duration=None, max_duration=None,
                min_blocks=None, max_blocks=None) -> set:
    """按「形式」筛条目 —— 返回命中的 uid 集合

    min_duration / max_duration  时长（秒）
    min_blocks  / max_blocks     内容块数（字幕行+弹幕+评论等的总数）

    块数用子查询一次算完（不逐条目查）—— 与时间过滤同一考虑：
    候选集可能上百条，逐条查库会把单次检索从毫秒拖到十几毫秒。

    缺值处理：duration_sec 为 NULL 的条目【不命中】任何时长条件。
    理由与时间过滤一致（不能用 COALESCE(0) 把缺值当成 0 ——
    那会让「所有未知时长的条目」涌进「短于 5 分钟」的结果里）。
    """
    if not uids:
        return set()
    if not any(v is not None for v in (min_duration, max_duration,
                                       min_blocks, max_blocks)):
        return set(uids)
    ph = ",".join("?" * len(uids))
    where, args = [], list(uids)
    if min_duration is not None:
        where.append("duration_sec IS NOT NULL AND duration_sec >= ?")
        args.append(min_duration)
    if max_duration is not None:
        where.append("duration_sec IS NOT NULL AND duration_sec <= ?")
        args.append(max_duration)
    if min_blocks is not None:
        where.append("(SELECT COUNT(*) FROM content_block cb WHERE cb.item_uid=item.uid) >= ?")
        args.append(min_blocks)
    if max_blocks is not None:
        where.append("(SELECT COUNT(*) FROM content_block cb WHERE cb.item_uid=item.uid) <= ?")
        args.append(max_blocks)
    sql = (f"SELECT uid FROM item WHERE uid IN ({ph}) AND " + " AND ".join(where))
    return {r[0] for r in con.execute(sql, args)}


if __name__ == "__main__":
    from core_schema import connect
    from paths import DB
    con = connect(DB)
    con.row_factory = sqlite3.Row
    allu = [r["uid"] for r in con.execute("SELECT uid FROM item")]
    print(f"  条目 {len(allu)}\n")
    print("  形式过滤的实测:")
    for label, kw in (
        ("时长 > 10 分钟",    dict(min_duration=600)),
        ("时长 < 5 分钟",     dict(max_duration=300)),
        ("块数 > 1000",       dict(min_blocks=1000)),
        ("块数 < 10",         dict(max_blocks=10)),
        ("时长 5~15 分钟",     dict(min_duration=300, max_duration=900)),
        ("无任何条件",         dict()),
    ):
        got = form_filter(con, allu, **kw)
        print(f"    {label:<16} → {len(got):>4} 条"
              f"（{len(got)/len(allu)*100:.0f}%）")
    # 缺值检查
    n_null = con.execute("SELECT COUNT(*) FROM item WHERE duration_sec IS NULL").fetchone()[0]
    print(f"\n  duration_sec 为 NULL 的条目: {n_null}")
    print(f"    它们不出现在「时长 < 5 分钟」里: "
          f"{format(form_filter(con, allu, max_duration=300) .__len__())} 条命中")
    con.close()
