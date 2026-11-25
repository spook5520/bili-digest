"""把「确实没了」的抓取失败标成 skip —— 让它可以退出 WARN，而不是永远挂着。

为什么要有这个模块（2026-11-25）：

  health 的「抓取失败」判据是：7 天内的 fail，且该 scope 之后没有 ok/skip。
  像「62012 稿件不可见」这种条目永远不会成功 —— 若只认 ok，它会永远挂在
  WARN 里。所以 2026-11-02 就定下「status='skip' + detail 写清原因也算已处理」。

  **但那条规则一直只是规则**：库里 skip 只有 1 条，而 gone 类的 fail 一直
  挂在 WARN 里等人。因为这个标记从来没有自动执行者。

  这个模块就是那个执行者。它只处理 **gone 类**（条目本身不存在了）：
    62012 稿件不可见 / 已删除 / 参数里识别不出 BV 号
  这三类的共同点是「重试一万次也一样」，人也不该为它们花时间。

  ★ 不处理 env / auth：
      env（No module named）是代码或环境错，标 skip 会把真 bug 藏起来；
      auth（登录态失效）更是必须人去重新授权，机器标 skip 等于把停摆说成正常。

用法：
    python -m bili_digest.quality.mark_gone            # 干跑，只报告
    python -m bili_digest.quality.mark_gone --apply    # 真的写 skip
"""
from __future__ import annotations

import sqlite3
import sys

from bili_digest.paths import DB
from bili_digest.retrieve.temporal import now_sec
from bili_digest.schema.core_schema import (
    STATUS_REPAIRED, log_job, status_in,
)

# 「已修好」的状态子集，由 core_schema 统一维护 —— 不在各处写死。
_SA = status_in(STATUS_REPAIRED)

# 与 health._KINDS 的 gone 一族保持一致（短前缀，理由见 health 里那段注释：
# job_log 的 detail 会被截断，"no module named" 存进去可能只剩 "no module nam"）。
GONE_MARKS = ("62012", "稿件不可见", "已删除", "未能从参数", "识别 bv")

WINDOW_DAYS = 7


def find_gone(con: sqlite3.Connection, window_days: int = WINDOW_DAYS) -> list:
    """找出「7 天内失败、之后没成功过、且属于 gone 类」的 scope。"""
    rows = con.execute(f"""
        SELECT j.scope, j.detail, j.ts FROM job_log j
        WHERE j.status='fail' AND j.ts > ?
          AND NOT EXISTS(SELECT 1 FROM job_log k
                         WHERE k.scope=j.scope
                           AND k.status IN {_SA} AND k.ts > j.ts)
        ORDER BY j.ts DESC
        """, (now_sec() - window_days * 86400,)).fetchall()
    out = []
    for scope, detail, ts in rows:
        low = (detail or "").lower()
        if any(w in low for w in GONE_MARKS):
            out.append((scope, detail or "", ts))
    return out


def mark(con: sqlite3.Connection, apply: bool = False) -> dict:
    targets = find_gone(con)
    if apply:
        for scope, detail, _ts in targets:
            # actor 必须写：否则「今天系统自己做了什么」分不清是谁干的。
            log_job(con, scope, "mark_gone", "skip",
                    "条目已不存在，不再重试（原失败：%s）" % detail[:80],
                    actor="selfheal", reversible=True)
        con.commit()
    return {"gone": len(targets), "applied": bool(apply),
            "scopes": [s for s, _d, _t in targets]}


def main() -> int:
    # ★ 用 argparse 而不是 '"--apply" in sys.argv'（2026-11-25 改）。
    #
    #   原来是裸的字符串包含判断，于是：
    #     · --help 不被识别，直接执行干跑（实测就是这个行为）
    #     · 任何拼错的参数（--aply / --Apply）都被静默忽略，
    #       程序照常干跑并打印「待标记 N 条」，看起来像成功
    #
    #   这正是本项目反复出现的同一族病：**静默通过、看起来在工作**。
    #   selfheal 的动作表里它是 auto=True 的——一旦参数名漂移，
    #   自动循环会每 6 小时"成功"地什么都不做，而 WARN 一直挂着。
    import argparse
    ap = argparse.ArgumentParser(
        description="把「确实没了」的抓取失败标成 skip，让它可以退出 WARN")
    ap.add_argument("--apply", action="store_true",
                    help="真的写入 skip（默认干跑，只报告）")
    a = ap.parse_args()
    apply = a.apply
    con = sqlite3.connect(str(DB), timeout=30)
    try:
        res = mark(con, apply=apply)
    finally:
        con.close()
    verb = "已标记" if res["applied"] else "待标记（干跑）"
    print("%s %d 条 gone 类失败" % (verb, res["gone"]))
    for s in res["scopes"]:
        print("  ·", s)
    if res["gone"] and not res["applied"]:
        print("\n加 --apply 才会真的写入 skip")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
