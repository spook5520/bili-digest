#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""向量索引的【模型换代判废】——只判废索引，不判废 LLM 文本产物

为什么只管这一层：

  `derived.summary / key_points / insights` 是中文文本。换 LLM 之后旧摘要照样
  可读、可检索，两种模型写的东西也不会互相污染 —— 那是**质量差异**，不是失效。
  判废等于把 783 篇已经付过费的结果扔掉重跑。`derived.model` 与 frontmatter 的
  `gen_model` 是溯源字段，不是开关；`extract_item(force=False)` 默认「已存在，
  跳过」正是这个口径，不该动。

  向量不一样：换 embedding 模型（或维度）后，同一段文本的坐标落在另一个空间，
  新旧向量混进同一份 usearch 文件，检索会静默给错结果。
  `paths.py:84` 那行「换模型务必改 KB_EMBED_DIM 并重建索引」此前只是给人看的
  注释，没有任何机器拦截 —— 增量索引照跑不误。这里补上拦截。

判据不看「版本标签」，看 (模型名, 维度) 这一对，基线存在 `meta_kv`。
三种情况区别对待（照 `graph/refresh.py:103` 的哲学：别让第一次运行就触发全量重建）：

  fresh    基线 = 当前          → 放行
  baseline 无基线 + 索引里 0 条 → 全新库，补记基线后放行
  unknown  无基线 + 索引里已有向量 → 不猜。索引可能是旧模型建的，
                                     要求人显式 --rebuild 或 --adopt-baseline
  stale    基线 != 当前         → 拦住增量写入；--rebuild 成功后写回新基线

刻意不做 bz 那种「不符即整库重建」：这里不擅自删 20 万条向量，只把增量写入
挡住，再给人两条明路。
"""

from bili_digest.paths import EMBED_DIM, EMBED_MODEL

KEY = "embed_fingerprint"


def fingerprint(model: str | None = None, dim: int | None = None) -> str:
    """当前索引空间的身份。维度必须与模型一起记 —— 只换维度同样会让旧索引失效。"""
    return "%s|%s" % (model or EMBED_MODEL,
                      dim if dim is not None else EMBED_DIM)


def _ensure(con) -> None:
    con.execute("CREATE TABLE IF NOT EXISTS meta_kv (k TEXT PRIMARY KEY, v TEXT)")


def baseline(con) -> str | None:
    _ensure(con)
    row = con.execute("SELECT v FROM meta_kv WHERE k=?", (KEY,)).fetchone()
    return row[0] if row else None


def mark(con, value: str | None = None) -> str:
    """在【索引确实用当前模型建好之后】写基线。不要在开工前调用。"""
    _ensure(con)
    v = value or fingerprint()
    con.execute("INSERT OR REPLACE INTO meta_kv(k,v) VALUES(?,?)", (KEY, v))
    con.commit()
    return v


def check(con) -> dict:
    """对账，不改任何东西。返回 {status, baseline, current, indexed_blocks}"""
    _ensure(con)
    cur = fingerprint()
    base = baseline(con)
    try:
        n = con.execute("SELECT COUNT(*) FROM vec_state").fetchone()[0]
    except Exception:
        n = 0
    info = {"status": "", "baseline": base, "current": cur, "indexed_blocks": n}
    if base == cur:
        info["status"] = "fresh"
    elif base is None:
        info["status"] = "baseline" if n == 0 else "unknown"
    else:
        info["status"] = "stale"
    return info


def describe(st: dict) -> str:
    """给人看的拦截理由，不抛异常、不替人做决定。"""
    cur, base, n = st["current"], st["baseline"], st["indexed_blocks"]
    if st["status"] == "stale":
        return ("embedding 换代：索引基线 %s → 当前 %s。\n"
                "  增量索引会把两个向量空间的坐标混进同一份文件，检索会静默给错结果。\n"
                "  请跑 `kb index --rebuild`（全量重编码，约 5~7 分钟）；\n"
                "  若确认磁盘索引其实已是当前模型，用 `kb index --adopt-baseline` 补记基线。"
                % (base, cur))
    if st["status"] == "unknown":
        return ("索引里已有 %d 条向量，但没记过 embedding 基线。\n"
                "  不猜它的模型：请跑 `kb index --rebuild`，\n"
                "  或确认无误后用 `kb index --adopt-baseline` 补记 %s。"
                % (n, cur))
    return ""


def guard(con, *, rebuild: bool = False) -> dict:
    """CLI 入口用：rebuild 放行，其余对 unknown/stale 一律拦下。"""
    st = check(con)
    if st["status"] == "baseline":
        mark(con)                       # 全新库，索引与当前模型天然一致
        st["status"] = "fresh"
    if not rebuild and st["status"] in ("unknown", "stale"):
        raise SystemExit(describe(st))
    return st
