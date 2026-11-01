# -*- coding: utf-8 -*-
"""退出码语义：一套，所有「检查类」命令共用

为什么需要统一语义
    审计发现：所有指标命令都走 `a.fn(a)`，返回值被丢弃 —— 于是
    P0 也 exit 0，脚本与 CI 无从消费。给每个命令各发明一个 --strict
    只会制造 N 种口径；正确做法是先定一套语义，再让命令遵守。

四个码，含义固定
    0  OK      检查跑完，没有问题
    1  USAGE   命令本身没跑成：参数错、异常、缺少前置条件
    2  FAIL    检查跑完，发现有【需要人处理】的问题
    3  WARN    检查跑完，发现有【可以不管、但确实存在】的东西

为什么用 2/3 而不是 1
    1 在 shell 与 argparse 里已经是「命令本身出错」的惯例（argparse 的
    parser.error() 就 exit 2，本模块在入口把它改成了 1）。「成功执行并
    发现问题」与「没能执行」必须能分开 —— 否则脚本无法判断该重试还是该报警。
    用 2/3 把这两件事隔开：拿到 1 说明检查没做成，拿到 2/3 说明做成了并有结论。

为什么不是每个命令都有
    只有「检查类」命令（health / status / gaps / gate / harvest）返回语义码。
    查询类命令（search / ask / blocks）永远 0/1 —— 它们不「检查」什么，
    给它们加 2/3 会让「没搜到」和「库坏了」混成同一个信号。

一处刻意的偏离
    harvest 只产出建议、没有 FAIL，按语义应是 0/1，但 1 已被 USAGE 占用；
    所以「有建议」用 3（存在、可不理），与全表一致。
"""

OK = 0
USAGE = 1
FAIL = 2
WARN = 3

# 行级严重度 → 退出码（health 的每一行是 (状态, 值, 备注)）
_SEV = {"OK": OK, "WARN": WARN, "FAIL": FAIL}


def from_severity(status: str) -> int:
    return _SEV.get(status, WARN)


def from_rows(rows: dict) -> int:
    """health 的 9 项 → 一个退出码：FAIL 优先于 WARN"""
    worst = OK
    for v in (rows or {}).values():
        if not (isinstance(v, tuple) and v):
            continue
        code = _SEV.get(v[0], WARN)
        if code == FAIL:
            return FAIL
        if code == WARN:
            worst = WARN
    return worst


def from_levels(levels) -> int:
    """status 的优先级 → 退出码：P0 是 FAIL，P1/P2/P3 是 WARN"""
    lv = set(levels or [])
    if "P0" in lv:
        return FAIL
    if lv & {"P1", "P2", "P3"}:
        return WARN
    return OK
