#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""kb gaps —— 检索失败信号"""

import sys

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

from bili_digest.cli.helpers import db_of


def cmd_gaps(a) -> None:
    """零结果 / 重复查询 / 低分 —— 只观测，不改检索算法"""
    from bili_digest.quality import retrieval_gaps as RG
    con = db_of(a)
    try:
        for ln in RG.render(con, getattr(a, "days", 30)):
            print(ln)
    finally:
        con.close()
