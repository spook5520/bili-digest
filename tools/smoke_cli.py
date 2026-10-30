#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""smoke_cli —— 对 kb.py 的每个子命令做最小冒烟，带「输出特征」断言

为什么需要（两条判据依据）：

  1. '--help' 全过不代表命令能用。kb.py fetch bilibili:BVxxx 的选项一直存在，
     但带前缀的 id 进了 URL 会 -400 —— 选项集合差检查抓不到这个。
  2. 退出码 0 不代表功能在工作。kb.py expand <id> 长期 exit 0、只打标题与
     一句附注、一行上下文都没有。它不报错、不崩、测试全绿，属于静默失效，
     而它是「粗索引 → 细证据」的唯一入口。

所以判据分两层：
  · 全命令 --help 必须 exit 0
  · 只读命令跑一次最小调用，且输出必须匹配该命令的特征正则

不查联网与写库的命令（init / fetch / import / refine / derive / synth /
discover / index / lateon / note / pick / mark / annotate / retier /
block add 这类会改库或要凭据）。

用法：
    python tools/smoke_cli.py              # 全部
    python tools/smoke_cli.py -k expand    # 只跑名字含 expand 的
"""

import argparse
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import paths  # noqa: E402,F401  挂子目录上 sys.path
paths.enable_utf8_stdout()

KB = str(ROOT / "kb.py")


def _sample_ids():
    """从库里取一个真实 uid 与 block_id —— 冒烟要用存在的数据，不能造假 id"""
    from core_schema import connect
    from paths import DB
    con = connect(DB)
    try:
        uid = con.execute(
            "SELECT item_uid FROM content_block WHERE kind='danmaku' "
            "GROUP BY item_uid ORDER BY COUNT(*) DESC LIMIT 1").fetchone()
        blk = con.execute(
            "SELECT id FROM content_block WHERE kind='subtitle_seg' "
            "ORDER BY id DESC LIMIT 1").fetchone()
        return (uid[0] if uid else ""), (blk[0] if blk else 0)
    finally:
        con.close()


# (子命令, 参数, 输出必须匹配的正则, 超时秒)
# 正则要选「只有真干活才会出现」的特征，而不是任何输出都有的东西。
READONLY = [
    ("stats",        [],                         r"items\s+\d+",       120),
    ("graph",        [],                         r'"edges"',          120),
    ("adapter",      [],                         r"bilibili",         120),
    ("trends",       ["--hot", "30"],            r"天|话题",          180),
    ("weekly",       [],                         r"条|简报",          180),
    ("rot",          [],                         r"复核|没有",        180),
    ("quiz",         ["--no-wait", "--n", "1"],  r"题|摘要|主题",     180),
    ("popularity",   ["--top", "3"],             r"播放=\d",          120),
    ("browse",       ["--topic", "检索"],        r"条|主题",          180),
    ("blocksuggest", [],                         r".",                180),
    ("question",     [],                         r".",                120),
    ("highlights",   ["{uid}"],                  r"弹幕",             180),
    ("expand",       ["{block}"],                r"\[\d\d:\d\d\]|▶",  180),
    ("search",       ["检索", "--fast"],          r"命中\s+\d+",       180),
]

# 只验 --help：需要凭据 / 会写库 / 会改状态
HELP_ONLY = [
    "init", "fetch", "import", "block", "discover", "refine", "derive", "synth",
    "weights", "annotate", "retier", "note", "index", "lateon", "pick", "mark",
]


def _has_library() -> bool:
    """库里有没有内容 —— 空库时只读命令没有可断言的输出，跳过而不是报假失败"""
    try:
        from core_schema import connect
        from paths import DB
        con = connect(DB)
        try:
            return con.execute(
                "SELECT COUNT(*) FROM content_block").fetchone()[0] > 0
        finally:
            con.close()
    except Exception:
        return False


def run(args, timeout):
    t0 = time.time()
    try:
        p = subprocess.run([sys.executable, KB] + args,
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout, cwd=str(ROOT))
        return p.returncode, (p.stdout or "") + (p.stderr or ""), time.time() - t0
    except subprocess.TimeoutExpired:
        return -9, "(超时)", time.time() - t0


def main():
    ap = argparse.ArgumentParser(description="kb.py 子命令冒烟")
    ap.add_argument("-k", "--filter", default="", help="只跑名字含该串的")
    a = ap.parse_args()

    uid, blk = _sample_ids()
    print("  样本: uid=%s  block_id=%s\n" % (uid or "(无)", blk or "(无)"))

    fails = []
    rows = []

    if not _has_library():
        print("  库里没有内容（空库）：只验 --help，跳过只读命令的输出断言\n")
        READONLY.clear()

    for name, args, pat, tmo in READONLY:
        if a.filter and a.filter not in name:
            continue
        # 空库（刚 clone、还没抓过内容）时跳过依赖样本的检查，而不是报假失败
        if any("{uid}" in x for x in args) and not uid:
            print("  [SKIP] %-16s 库里没有可用于样本的条目" % name)
            continue
        if any("{block}" in x for x in args) and not blk:
            print("  [SKIP] %-16s 库里没有 subtitle_seg" % name)
            continue
        real = [x.replace("{uid}", uid).replace("{block}", str(blk)) for x in args]
        rc, out, el = run([name] + real, tmo)
        ok = bool(rc == 0 and re.search(pat, out))
        rows.append((name, ok, el, rc, out, pat))
        if not ok:
            fails.append(name)

    for name in HELP_ONLY:
        if a.filter and a.filter not in name:
            continue
        rc, out, el = run([name, "--help"], 60)
        ok = bool(rc == 0 and "usage:" in out)
        rows.append((name, ok, el, rc, out, "usage:"))
        if not ok:
            fails.append(name)

    for name, ok, el, rc, out, pat in rows:
        flag = "OK " if ok else "FAIL"
        print("  [%s] %-16s %5.1fs  exit=%s" % (flag, name, el, rc))
        if not ok:
            print("        期望匹配: %s" % pat)
            snippet = "\n".join(out.strip().splitlines()[:4])
            print("        实际输出: %s" % (snippet or "(空)"))

    print("\n  %d/%d 通过%s"
          % (len(rows) - len(fails), len(rows),
             ("  · 失败: " + ", ".join(fails)) if fails else ""))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
