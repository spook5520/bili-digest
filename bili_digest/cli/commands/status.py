#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""kb status —— 统一状态视图"""

import sys

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

from bili_digest.cli.helpers import db_of


def cmd_status(a) -> int:
    """整体状态 + 下一步该做哪一件

    退出码：P0 → 2；P1/P2/P3 → 3；其余 0（语义见 cli/exit_codes.py）。
    --json 输出完整机器可读状态（六组指标 + 来源 + 各自 severity + priorities），
    不只是 priorities —— 消费者做判断要的是各组的值。
    """
    import json as _j
    from bili_digest.quality import status as S
    from bili_digest.cli import exit_codes as EC
    con = db_of(a)
    try:
        st = S.collect(con)
        payload = S.as_dict(st)
        code = EC.from_levels(payload.get("levels") or [])
        if a.json:
            payload["exit_code"] = code
            print(_j.dumps(payload, ensure_ascii=False, indent=1, default=str))
        else:
            for ln in S.render(con, st):
                print(ln)
        return code
    finally:
        con.close()
