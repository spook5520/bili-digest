#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
temporal —— 时间感知检索辅助

参考 engraph 的 temporal lane：`"what happened last week"` 这类查询
应自动激活时间维度，而不是把所有内容一律平等对待。

本项目此前的问题：lifecycle 算了 freshness 并用于分级，但**检索层完全没用它**。
结果「我最近存了什么」「上个月看的」这类问题答不了。

两种用法：
  time_range(s)         把 "30d" / "2026-01-01" / "last_week" 解析成 (since, until)
  recency_weight(ts, ref, half_life)
                        按半衰期给时间戳打分（越新越高，但不过度惩罚旧内容）
"""

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


import re
import time
from datetime import datetime, timedelta, timezone


# ★ now_sec 已移到 schema/time.py（2026-11-04），本模块 re-export 保持兼容。
#
#   上一版把它从 core_schema 搬到这里，理由是「temporal 是时间概念的家」。
#   而 temporal 住在 retrieve/ 包里 —— 于是「时间的家」变成了检索层的私产，
#   而 schema（数据层）要用它就得 import retrieve，构成【依赖倒置】。
#   lint-imports 的「schema 不许依赖任何业务包」当场破掉，才看见这件事。
#
#   时间戳不属于任何业务层。它现在住在 schema/time.py —— 比 schema 与 retrieve
#   都低的位置，两边都能用，谁也不用依赖谁。
from bili_digest.schema.time import now_sec as now_sec  # noqa: E402,F401


# 相对时间：数字 + 单位
_REL = re.compile(r"^(\d+)\s*(m|min|h|d|w|mo|y)$", re.I)
_NAMED = {
    "today": 0, "yesterday": 1, "last_week": 7, "last_month": 30,
    "last_year": 365, "this_week": 7, "this_month": 30,
}
UNIT = {"m": 60, "min": 60, "h": 3600, "d": 86400,
        "w": 7 * 86400, "mo": 30 * 86400, "y": 365 * 86400}



def _named_start(name: str) -> int:
    """命名时间表达的【起点】—— 用日历边界，不是固定天数偏移

    为什么不能用 now - N*86400："上周"指的是【上一个完整周的周一】，
    而 7 天前是「上周的今天」。今天是周三时，两者差了两天。
    """
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    if name == "today":
        return int(today.timestamp())
    if name == "yesterday":
        return int((today - timedelta(days=1)).timestamp())
    if name == "last_week":
        monday = today - timedelta(days=today.weekday())
        return int((monday - timedelta(days=7)).timestamp())
    if name == "last_month":
        first = today.replace(day=1)
        prev_last = first - timedelta(days=1)
        return int(prev_last.replace(day=1).timestamp())
    if name == "last_year":
        return int(today.replace(month=1, day=1).replace(
            year=today.year - 1).timestamp())
    # 兜底：仍按天数（_NAMED 新增了没写分支的名字时不至于崩）
    return now_sec() - _NAMED.get(name, 1) * 86400

def parse_time(s) -> int | None:
    """把时间描述解析成 unix 秒

    支持：
      "30d" "7d" "12h" "2w" "3mo" "1y"   相对现在
      "today" "yesterday" "last_week" "last_month" "last_year"
      "2026-01-01" "2026-01-01 12:00"    绝对时间
    """
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return int(s)
    s = str(s).strip().lower()
    if not s:
        return None

    now = now_sec()
    if s in _NAMED:
        return _named_start(s)

    m = _REL.match(s)
    if m:
        n, u = int(m.group(1)), m.group(2).lower()
        return now - n * UNIT.get(u, 86400)

    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
                "%Y/%m/%d", "%Y%m%d"):
        try:
            # 不加 tzinfo：按【本地时区】解释。此前用 timezone.utc，
            # 于是 since="2026-01-01" 实际从本地 08:00 起算（差 8 小时），
            # 会漏掉当天 00:00~08:00 收藏的内容。
            dt = datetime.strptime(s, fmt)
            return int(dt.timestamp())
        except ValueError:
            continue
    return None


def time_range(since=None, until=None) -> tuple[int | None, int | None]:
    """解析成 (since_ts, until_ts)；until 省略时表示「到现在」"""
    return parse_time(since), parse_time(until)


def recency_weight(ts: int | None, ref: int | None = None,
                   half_life_days: float = 180.0) -> float:
    """按半衰期算时间权重 → (0, 1]

    半衰期默认 180 天：半年前的权重 0.5，一年前 0.25。
    用半衰期而非线性衰减，是因为知识的时效性通常呈指数退化，
    而不是「过了某条线就归零」——那样会误杀长青内容。
    """
    if not ts:
        return 0.5            # 无时间信息：给中性值，不奖不罚
    ref = ref or now_sec()
    age_days = max(0.0, (ref - ts) / 86400.0)
    return float(0.5 ** (age_days / max(half_life_days, 1.0)))


def describe(since=None, until=None) -> str:
    """人类可读的时间范围说明（放进结果里让调用方知道过滤生效了）"""
    s, u = time_range(since, until)
    if not s and not u:
        return "不限"
    def fmt(x):
        return datetime.fromtimestamp(x).strftime("%Y-%m-%d") if x else "…"
    return f"{fmt(s)} ~ {fmt(u) if u else '现在'}"


def filter_items(con, uids: list[str], since=None, until=None,
                 field: str = "saved_at") -> set[str]:
    """按时间过滤 item，返回命中的 uid 集合

    field: saved_at（收藏时间）或 published_at（发布时间）
    """
    s, u = time_range(since, until)
    if not s and not u:
        return set(uids)
    if not uids:
        return set()
    ph = ",".join("?" * len(uids))
    sql = f"SELECT uid FROM item WHERE uid IN ({ph})"
    args = list(uids)
    # ★ 必须显式排除 NULL，不能用 COALESCE(field,0)。
    #
    #   实测（2026-11-02）：kb_search("Frida", until="2022-01-01") 返回 5 条，
    #   而那 5 条的 saved_at 全是 NULL —— 因为 COALESCE(NULL,0)=0，
    #   0 当然 <= 2022 的时间戳，于是【没记录时间的条目被当成 1970 年的】。
    #
    #   而 rag_core:1425 的注释写着「缺值视为不命中（不能用 COALESCE(0)
    #   否则旧内容会漏）」—— 注释是对的，这个函数是反的。
    #
    #   until 尤其危险：它是「上限」，NULL 被当成 0 会被无条件命中；
    #   since 是「下限」，NULL 变 0 反而被排除（碰巧对）。所以这个 bug
    #   只在 until 上显形，一直没被发现。
    sql += f" AND {field} IS NOT NULL"
    if s:
        sql += f" AND {field} >= ?"
        args.append(s)
    if u:
        sql += f" AND {field} <= ?"
        args.append(u)
    return {r[0] for r in con.execute(sql, args)}


if __name__ == "__main__":
    import sys
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")
    print("  解析自检：")
    for s in ("30d", "7d", "12h", "2w", "3mo", "1y", "last_week",
              "today", "2026-01-01", None, "abc"):
        t = parse_time(s)
        d = datetime.fromtimestamp(t).strftime("%Y-%m-%d") if t else "None"
        print(f"    {str(s):<14} → {d}")
    now = now_sec()
    print("\n  半衰期权重（180 天）：")
    for days in (0, 30, 90, 180, 365, 730):
        print(f"    {days:>4} 天前 → {recency_weight(now - days*86400):.3f}")
