#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键编译 kb_native 加速内核到当前 Python 的包目录。

用法：py -3.12 build_native.py
依赖：Rust 工具链（rustc/cargo）+ crates.io 网络（首次拉 pyo3）。

关键：用 sys.executable 显式指定 PYO3_PYTHON。
cargo 默认探测 PATH 里的 python，若与运行解释器不同（例如 WorkBuddy
自带 3.13 而项目跑 3.12），编出的扩展会 ABI 不匹配、import 报
"DLL load failed"。这里从根源上消除该错配。
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CRATE = HERE / "bili_digest" / "_native"
PKG = HERE / "bili_digest"


def main() -> int:
    if not shutil.which("cargo"):
        print("未找到 cargo：请先安装 Rust 工具链（https://rustup.rs）")
        return 1

    env = dict(os.environ)
    env["PYO3_PYTHON"] = sys.executable
    print(f"编译目标 Python: {sys.executable}")
    print(f"crate 目录: {CRATE}")

    r = subprocess.run(
        ["cargo", "build", "--release"],
        cwd=str(CRATE), env=env,
    )
    if r.returncode != 0:
        print("cargo build 失败")
        return r.returncode

    dll = CRATE / "target" / "release" / "kb_native.dll"
    if not dll.exists():
        dll = CRATE / "target" / "release" / "libkb_native.so"
    if not dll.exists():
        print("未找到编译产物")
        return 1

    suffix = ".pyd" if sys.platform == "win32" else ".so"
    dest = PKG / f"kb_native{suffix}"
    shutil.copy2(dll, dest)
    print(f"已生成: {dest}")
    print("验证：py -3.12 -c 'from bili_digest import kb_native; print(kb_native.__version__)'")
    return 0


if __name__ == "__main__":
    sys.exit(main())
