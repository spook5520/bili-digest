#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""audit —— 全项目端到端审计（一次取全所有维度）

注意：本模块的检查逻辑全部在 main() 内，import 它不会有任何输出或副作用。
（曾经把检查写在模块级，导致 `import audit` 就打印一整份报告 ——
冒烟测试时会刷屏，也让「import 即执行」的行为不可预期。）
"""
import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


import json
import sqlite3
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).parent

from bili_digest.paths import DB, VEC  # noqa: E402


def main() -> int:
    R = {}
    con = sqlite3.connect(str(DB))
    con.row_factory = sqlite3.Row

    print("=" * 70)
    print("  1. 数据层")
    print("=" * 70)
    tabs = {}
    for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' "
                         "AND name NOT LIKE 'sqlite_%' ORDER BY name"):
        n = con.execute(f"SELECT COUNT(*) FROM {r[0]}").fetchone()[0]
        tabs[r[0]] = n
    R["tables"] = tabs
    for k, v in tabs.items():
        print(f"  {k:<22} {v:>7}")

    print()
    by_kind = {r[0]: r[1] for r in con.execute(
        "SELECT kind, COUNT(*) FROM content_block GROUP BY kind ORDER BY -COUNT(*)")}
    R["by_kind"] = by_kind
    print("  content_block 明细:")
    for k, v in by_kind.items():
        print(f"    {k:<18} {v:>6}")

    by_tier = {r[0]: r[1] for r in con.execute(
        "SELECT COALESCE(tier,'none'), COUNT(*) FROM lifecycle GROUP BY tier")}
    R["by_tier"] = by_tier
    print(f"\n  分级: {by_tier}")

    tot = tabs.get("item", 0)
    with_content = con.execute(
        "SELECT COUNT(DISTINCT item_uid) FROM content_block").fetchone()[0]
    with_derived = con.execute(
        "SELECT COUNT(DISTINCT item_uid) FROM derived WHERE kind='summary'").fetchone()[0]
    in_graph = con.execute(
        "SELECT COUNT(DISTINCT uid) FROM (SELECT src AS uid FROM edge "
        "UNION SELECT dst FROM edge)").fetchone()[0]
    R["coverage"] = {"items": tot, "with_content": with_content,
                     "with_derived": with_derived, "in_graph": in_graph}
    print(f"\n  覆盖率（共 {tot} 条）:")
    print(f"    有内容   {with_content:>4}  {with_content/tot*100:>5.1f}%")
    print(f"    有提炼   {with_derived:>4}  {with_derived/tot*100:>5.1f}%")
    print(f"    在图里   {in_graph:>4}  {in_graph/tot*100:>5.1f}%")

    print()
    print("=" * 70)
    print("  2. 检索索引")
    print("=" * 70)
    n_cb = tabs.get("content_block", 0)
    n_vec = tabs.get("vec_state", 0)
    try:
        n_fts = con.execute("SELECT COUNT(*) FROM block_fts").fetchone()[0]
    except Exception:
        n_fts = None
    R["index"] = {"content_block": n_cb, "vec_state": n_vec, "fts": n_fts}
    # ★ 口径：不能拿 content_block 全量去比 —— 索引【有意】排除无信息块
    #   （rag_core.index_chunks 里 info_len(text) < MIN_INFO_CHARS 的会被跳过，
    #    理由是短文本的向量落在空间中心附近，会挤掉真正相关的内容）。
    #   本检查原先直接比全量，于是长期报「✗ 不一致」，而实际缺口是 0 ——
    #   实测 77499 块里 2627 块是无信息块，索引 74872 恰好等于可索引数。
    #   一个总是报错的检查等于没有检查，所以这里先把口径对齐。
    try:
        from bili_digest.retrieve import rag_core as _rc
        _rows = con.execute("SELECT text FROM content_block").fetchall()
        n_indexable = sum(1 for r in _rows
                          if _rc.info_len(r["text"]) >= _rc.MIN_INFO_CHARS)
    except Exception:
        n_indexable = n_cb
    print(f"  content_block {n_cb}   其中可索引 {n_indexable}   向量 {n_vec}   FTS {n_fts}")
    ok = (n_indexable == n_vec == n_fts)
    print(f"  {'✓ 三者一致' if ok else '✗ 不一致'}")
    if not ok and n_indexable != n_cb:
        print(f"  （差额 {n_cb - n_indexable} 是无信息块，按设计不入索引）")
    if VEC.exists():
        print(f"  索引文件 {VEC.stat().st_size/1024/1024:.1f}MB")

    print()
    print("=" * 70)
    print("  3. 代码层")
    print("=" * 70)
    mods = sorted(p.name[:-3] for p in HERE.glob("*.py") if not p.name.startswith("_"))
    specials = {"bench2", "bench3", "calibrate", "calibrate_rerank", "test_core",
                "partitioned_search", "check_index", "seg_boundary",
                "batch_refine", "audit"}
    R["modules"] = mods
    lines = sum(len(p.read_text(encoding="utf-8", errors="replace").splitlines())
                for p in HERE.glob("*.py") if not p.name.startswith("_"))
    print(f"  模块 {len(mods)} 个，共 {lines} 行")
    print(f"  其中工具类: {sorted(m for m in mods if m in specials)}")

    print()
    print("=" * 70)
    print("  4. 功能可用性（端到端）")
    print("=" * 70)
    probes = [
        ("混合检索", [sys.executable, "-m", "bili_digest", "search", "Frida", "--top-k", "2"]),
        ("分区检索", [sys.executable, "-m", "bili_digest", "search", "Frida",
                      "--partitioned", "--top-k", "2"]),
        ("统计", [sys.executable, "-m", "bili_digest", "stats"]),
        ("图谱", [sys.executable, "-m", "bili_digest", "graph", "--stats"]),
        ("一致性", [sys.executable, "-m", "bili_digest.quality.check_index"]),
    ]
    R["probes"] = {}
    for name, cmd in probes:
        try:
            p = subprocess.run(cmd, cwd=str(paths.HERE), capture_output=True, timeout=120)
            out = (p.stdout or b"").decode("utf-8", "replace")
            good = p.returncode == 0 and "Traceback" not in out
            R["probes"][name] = "ok" if good else "fail"
            print(f"  [{'✓' if good else '✗'}] {name}")
            if not good:
                print(f"      {(p.stderr or b'').decode('utf-8','replace')[:120]}")
        except subprocess.TimeoutExpired:
            R["probes"][name] = "timeout"
            print(f"  [T] {name} 超时")

    con.close()
    print()
    print("=" * 70)
    print("  5. 依赖与配置")
    print("=" * 70)
    for d in ("usearch", "fastembed", "jieba", "numpy", "yaml"):
        try:
            m = __import__(d)
            print(f"  ✓ {d:<12} {getattr(m, '__version__', '?')}")
        except ImportError:
            print(f"  ✗ {d:<12} 缺失")
    try:
        import mcp  # noqa: F401
        print(f"  ✓ mcp          {getattr(mcp, '__version__', '?')}")
    except ImportError:
        print(f"  ✗ mcp          缺失（MCP server 不可用）")

    # 提示词片段的目标文件（各宿主不同，见 KB_CONTEXT_TARGET）
    import os
    # ★ 路径修正（2026-11-04）：与 build_context_index.py 的默认对齐。
    #
    #   踩到的形态：build 写到 paths.HERE（项目根），而 audit 查
    #   quality/kb-context.md —— 于是它一直报「未生成（kb-context.md）」，
    #   连「文件在不在」都没真正检查过。而根目录那个文件是 10-14 生成的，
    #   里面写「条目 355 · 块 77496」（实际 1294 / 298916）。
    #
    #   **同一件事两处各写一个路径，和这一夜七次「同事实两处表示」是同一个形状。**
    target = Path(os.environ.get("KB_CONTEXT_TARGET")
                  or (paths.HERE / "kb-context.md")).expanduser()
    if target.exists():
        t = target.read_text(encoding="utf-8", errors="replace")
        has = "bili-kb-index" in t
        # ★ 比对内容里的数字与库的实际值（2026-11-04 加）。
        #
        #   踩到的形态：文件在、audit 通过、docstring 说得清楚，
        #   而内容写着「条目 355 · 块 77496 · 关联边 1280」——
        #   实际是 1294 / 298916 / 23995（低估 3.6x / 3.9x / 18.8x）。
        #   **任何读到它的 agent 都会低估规模 4 倍，而没有任何报警。**
        #
        #   这比「没接」（query_expand / faithfulness 那种）更糟：
        #   没接是无害的，接了一半是【有害且不报错】的。
        #
        #   为什么这条比「重新生成」重要：重新生成只解决这一次，
        #   加比对才解决下一次 —— 而这一夜七条误判里至少三条都是
        #   「数据过时但没有报警」造成的。
        _stale = []
        try:
            import re as _re
            import sqlite3 as _s
            _c = _s.connect(str(paths.DB))
            _real = {
                "条目": _c.execute("SELECT COUNT(*) FROM item").fetchone()[0],
                "块": _c.execute("SELECT COUNT(*) FROM content_block").fetchone()[0],
            }
            _c.close()
            for _k, _v in _real.items():
                _m = _re.search(_k + r"\s*(\d+)", t)
                if _m:
                    _got = int(_m.group(1))
                    if _v and abs(_got - _v) / _v > 0.2:
                        _stale.append("%s 文件写 %d，实际 %d" % (_k, _got, _v))
        except Exception:
            pass
        if _stale:
            print(f"  ✗ 提示词片段 {target.name}"
                  f"（{len(t.encode('utf-8'))} 字节，索引段{'在' if has else '不在'}）")
            for _x in _stale:
                print(f"      过时：{_x} —— 需重新 --apply")
        else:
            print(f"  {'✓' if has else '✗'} 提示词片段 {target.name}"
                  f"（{len(t.encode('utf-8'))} 字节，索引段{'在' if has else '不在'}）")
    else:
        print(f"  - 提示词片段 未生成（{target.name}）")

    (paths.HERE / "audit_result.json").write_text(
        json.dumps(R, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n  结果存 audit_result.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
