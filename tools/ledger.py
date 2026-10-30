# -*- coding: utf-8 -*-
"""
ledger —— 失败账本：试过、有数据、被否掉的方向

为什么要它（来自「一对着长期互相挑错、并且有记忆」这一机制的启发）
    他们的产出之所以少而精，是因为长期互相挑错 —— 而那种挑错【有记忆】。
    本项目缺的正是这个记忆：大量「试过、无效」的结论散落在注释与 docs-*.md 里，
    下次动手前查不到，于是会再撞一次。

    实测踩到的例子（都发生在同一轮工作里）：
      · 低命中兜底（多路并集）—— 实测 R@10 +0.0pt，并集不改排序
      · 朴素描述层（补编码）—— 实测 +0.0pt，相似度空间本身分不开
      · 白化（各向异性修正）—— 重排 40 条，R@10/MRR 完全不变
    这三条各自花了几十分钟到几小时，而它们的结论此前只写在文档里。

用法
    python tools/ledger.py --list              # 看全部（动手前先看这个）
    python tools/ledger.py --check 白化         # 查某个方向试过没有
    python tools/ledger.py --add ...            # 追加一条（一般由代码调用）

    from ledger import record
    record("方向名", verdict="无效", metric="R@10 +0.0pt", why="原因", evidence="脚本/文档")
"""

import os as _os
import sys as _sys
from pathlib import Path

_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)
import paths  # noqa: E402,F401

LEDGER = Path(_ROOT) / "failed_directions.md"

HEADER = """# 方向账本（失败 + 已验证）

试过的方向，连同数据与结论。**动手前先查这里。**

格式：方向 | 判决 | 读数 | 原因与证据

判决取值：
  · 无效 / 未显著    —— 被数据否掉，别再试
  · 有效（已验证）    —— 有显著读数，可考虑采纳

"""


def entries() -> list:
    """读全部条目（每条形如 - **方向** · 判决 · 读数 · 原因）"""
    if not LEDGER.exists():
        return []
    out = []
    for ln in LEDGER.read_text(encoding="utf-8").splitlines():
        if ln.startswith("- **"):
            out.append(ln)
    return out


def has(direction: str) -> list:
    """查某个方向是否试过"""
    key = direction.strip().lower()
    return [e for e in entries() if key in e.lower()]


def record(direction: str, verdict: str = "无效", metric: str = "",  # noqa: D401
           why: str = "", evidence: str = "") -> bool:
    """追加一条。返回是否真的写了。"""
    if not LEDGER.exists():
        LEDGER.write_text(HEADER, encoding="utf-8")
    line = "- **%s** · %s · %s · %s（依据：%s）" % (
        direction, verdict, metric or "无读数", why or "未说明",
        evidence or "无")
    # 去重：同方向的旧条目先删掉（免得同一个结论记两次）
    old = LEDGER.read_text(encoding="utf-8")
    kept = [l for l in old.splitlines()
            if not (l.startswith("- **") and direction.lower() in l.lower())]
    kept.append(line)
    LEDGER.write_text(chr(10).join(kept) + chr(10), encoding="utf-8")
    return True


def main():
    import argparse
    import paths as _p
    _p.enable_utf8_stdout()
    ap = argparse.ArgumentParser(description="失败账本：动手前先查")
    ap.add_argument("--list", action="store_true", help="列出全部")
    ap.add_argument("--check", help="查某个方向试过没有")
    ap.add_argument("--add", help="追加一条（方向名）")
    ap.add_argument("--metric", default="")
    ap.add_argument("--why", default="")
    ap.add_argument("--evidence", default="")
    a = ap.parse_args()

    if a.add:
        record(a.add, metric=a.metric, why=a.why, evidence=a.evidence)
        print("  已记入：%s" % a.add)
        return
    if a.check:
        hits = has(a.check)
        if hits:
            print("  这个方向试过：" + chr(10))
            for h in hits:
                print("  " + h)
        else:
            print("  账本里没有「%s」—— 可以试" % a.check)
        return
    es = entries()
    print("  失败账本 %d 条" % len(es))
    print()
    for e in es:
        print("  " + e)
    if not es:
        print("  （空）")


if __name__ == "__main__":
    main()