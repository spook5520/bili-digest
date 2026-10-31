#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""kb status —— 统一状态视图"""

import sys

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

from bili_digest.cli.helpers import db_of


def cmd_status(a) -> None:
    """整体状态 + 下一步该做哪一件"""
    from bili_digest.quality import status as S
    con = db_of(a)
    try:
        if a.json:
            import json as _j
            st = S.collect(con)
            print(_j.dumps({"priorities": S.priorities(st)}, ensure_ascii=False, indent=1))
        else:
            for ln in S.render(con):
                print(ln)
    finally:
        con.close()
