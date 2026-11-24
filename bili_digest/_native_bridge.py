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

★ 其余五个不接，理由逐条实测过（2026-11-25 复测，不是当初的推测）：

  make_uid      python 0.181 us · native 0.250 us   native 慢 38%
  parse_uid     python 0.295 us · native 0.351 us   native 慢 19%
  bare_id       python 0.346 us · native 0.242 us   native 快 30%，但只有 1 个调用点
                （cli/commands/fetch.py:50，用户交互路径，每次抓一条）——
                0.1 us 的差摊到「抓一条」上等于零
  short_weight  python 0.37 ms / 2000 次（平均 548 字）
                native 1.75 ms / 2000 次            native 慢 4.7 倍
                原因不是跨语言开销，是【算法】：Rust 侧
                text.trim().chars().count() 要遍历整个串数字符（O(n)），
                而 Python 的 len(text.strip()) 里 len() 是 O(1)、strip 走 C。
                这个函数在 hybrid 里对每个候选调一次（热路径），
                所以它慢得更明显 —— 但结论仍是「别接」，不是「换个写法」：
                要判「有没有 12 个字符」根本不需要数完全部字符
                （Python 侧同样是 O(n)，只是那个 n 由 C 跑）。
  cliff         python 返回值里 ratio 已 round(r,3)，Rust 侧刻意不 round
                （避免重实现 Python 的银行家舍入，注释在 lib.rs:213）。
                零调用点 —— cli/commands/search.py:404 调的是 rc.cliff。

  所以 lib.rs 里这五个是【为 parity 而存在的对照实现】，不是备用路径：
  删了会让 test_native_parity.py 失去意义，留着也不该被接。
  真要接 bare_id，先确认存在高频调用点（现在只有一处）。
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
