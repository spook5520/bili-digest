#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""kb gate —— 认识论晋升门（默认只读）

为什么 apply / revert 要两个开关：
  它们会改 knowledge 档里每条目的 epistemic 状态（实测：12 条回 raw、116 条降 provisional）。
  单个 --apply 太容易被 shell 历史、脚本、或「顺手补一个参数」触发；
  而 gate 的整个设计前提是「晋升必须过一次显式判定」。
  所以沿用 selfheal 的立场：默认只读，写库要 --apply --yes 两个都到。
  revert 同理 —— 它是恢复操作，但仍写库，且 batch id 拼错会静默无事发生。
"""

import sys

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

from bili_digest.cli.helpers import db_of


def cmd_gate(a) -> None:
    """认识论分层：只看 / 应用 / 撤销"""
    from bili_digest.quality import gate as G

    con = db_of(a)
    con.row_factory = __import__("sqlite3").Row
    try:
        if a.revert:
            if not a.yes:
                print("  将撤销批次 %s（写库）。确认请重跑：--revert %s --yes"
                      % (a.revert, a.revert))
                print("  先看这个批次动了什么：kb gate")
                # 退 1（命令没跑成），不是 2 —— 2 现在是「检查发现 FAIL」，
                # 两者混用会让脚本把「等你确认」当成「库坏了」
                raise SystemExit(1)
            print("  %s" % G.revert(con, a.revert))
            return

        r = G.plan(con, a.tier)
        print("  规则版本 %s · %s 档 %d 条" % (r["rule_version"], r["tier"], r["total"]))
        for k in ("validated", "provisional", "reject", "unverified", "manual"):
            if r["verdicts"].get(k):
                print("    %-12s %3d" % (k, r["verdicts"][k]))
        for tag, key in (("回 raw 的原因", "reject"), ("降 provisional 的原因", "provisional")):
            box = (r["reasons"] or {}).get(key) or {}
            if not box:
                continue
            print("  %s：" % tag)
            for k, v in sorted(box.items(), key=lambda x: -x[1]):
                print("    %-20s %3d" % (k, v))

        if not a.apply:
            print("\n  （只读。写库要 --apply --yes）")
            # 有需要回退的条目 → 3（存在、可不理）；没有 → 0
            return 3 if (r["verdicts"].get("reject") or 0) > 0 else 0

        if not a.yes:
            n = sum(v for k, v in r["verdicts"].items() if k in ("reject", "provisional"))
            print("\n  将改动 %d 条的 epistemic 状态（回 raw / 降 provisional）。" % n)
            print("  这是写库操作，且可撤销（会返回 batch id）。")
            print("  确认请重跑：kb gate --apply --yes")
            raise SystemExit(1)

        res = G.apply(con, a.tier, dry_run=False)
        print("\n  已执行 batch=%s：%s" % (res["batch"], res["counts"]))
        print("  撤销：kb gate --revert %s --yes" % res["batch"])
        print("  复测：kb gate（看分层是否变化）· kb status（看 P2 那条是否消失）")
        return 0
    finally:
        con.close()
