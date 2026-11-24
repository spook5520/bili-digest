#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""kb gaps —— 检索失败信号"""

import sys

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

from bili_digest.cli.helpers import db_of


def cmd_gaps(a) -> None:
    """零结果 / 重复查询 / 低分 —— 只观测，不改检索算法

    退出码：发现真缺口（零结果里去掉噪音、并复查过当前索引后仍有）→ 3；否则 0。
    没有 FAIL 这一档：检索失败是「某些查询表达不匹配」，不是系统坏了 ——
    把它记成 FAIL 会让「库没坏但某句没搜到」触发报警。

    ★ 零结果按【当前索引】复查：query_log 的 n_hits 是写入那一刻的事实，
      索引修好后同一条查询往往已能召回。不复查就会把旧观测当现状上报。
    """
    from bili_digest.quality import retrieval_gaps as RG
    from bili_digest.cli import exit_codes as EC
    con = db_of(a)
    try:
        days = getattr(a, "days", 30)
        recheck = not getattr(a, "no_recheck", False)
        rep = RG.report(con, days, recheck=recheck)
        for ln in RG.render(con, days, recheck=recheck, rep=rep):
            print(ln)
        real = (rep.get("zero") or {}).get("real") or []
        return EC.WARN if real else EC.OK
    finally:
        con.close()
