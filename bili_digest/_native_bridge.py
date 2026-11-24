#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Rust 加速内核的可选加载层。

kb_native 是编译产物（.pyd），并非所有环境都有：
  · 源码发布 / 其它 Python 版本 / 未编译 —— 都会缺失。
所以这里统一 try-import，导出 NATIVE（成功时是模块，失败为 None）。
各调用点自行判断：有则用 Rust，无则走同文件内的纯 Python 原实现，
两条路径逐字节一致（由 test_native_parity.py 保证）。

用 KB_NATIVE=0 可强制关闭加速，便于 A/B 与故障排查。

只有基准测出正收益的函数才接入（2026-11-18 实测）：
  · info_len   正则 → 字符遍历，约 25x
  · norm_text  两遍正则 → 单遍手写，约 3.6x
  · block_hash 少一次 Python 字符串拼接，约 1.5x
make_uid / parse_uid / bare_id / short_weight / cliff 因跨语言调用开销
抵消收益或调用频率低，保留纯 Python。
"""
import os as _os

NATIVE = None
try:
    if _os.environ.get("KB_NATIVE", "1") != "0":
        from bili_digest import kb_native as _MOD
        NATIVE = _MOD
except (ImportError, OSError):
    # OSError 覆盖 Windows 上 ABI 不匹配导致的 "DLL load failed"。
    NATIVE = None


def enabled() -> bool:
    """当前是否真正启用了 Rust 内核（供 status / 诊断用）"""
    return NATIVE is not None
