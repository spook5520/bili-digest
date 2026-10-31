# -*- coding: utf-8 -*-
"""
refresh —— 结构新鲜度：内容变了，依赖它的结构该重建

为什么需要这个模块
    上轮追下来的根因就是这个缺口。实测的链条：
      内容一直在进（两天抓了 800+ 条）
      → 但 edge / community 建于 53 小时前
      → shared_topic 只有 192 条（理论上可连 34857）
      → 社区质量差、59% 的节点在图上孤立

    也就是说：**数据进来了，而依赖它的结构没人重建**。
    这不是某个算法的问题，是缺一条回路。

判据（两个都要满足才重建）
    ① 有新内容：派生物块的最大创建时间 > edge 的最大更新时间
    ② 够多：派生块数 >= MIN_NEW（默认 20）
    为什么要有②：抓一条就重建一次太浪费。小增量对社区划分的影响可以忽略。

接在哪：ingest/refine.py 的 step_index 收尾。
    那条链已经是「抓完 → 提炼完 → 补索引」，结构重建属于同一类收尾动作。
"""

import os as _os
import subprocess
import sys
import time
from pathlib import Path

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
from bili_digest import paths  # noqa: E402,F401

_ROOT = str(paths.HERE)      # 项目根：子进程 cwd 与脚本路径都以它为基准

from bili_digest.schema.core_schema import connect
from bili_digest.paths import DB


MIN_NEW = 20        # 派生块数达到这个量级才值得重建结构
DERIVED_KINDS = ("summary", "key_points", "insights", "topics")


def staleness(con) -> dict:
    """结构有多旧：{edge_age_h, n_derived, stale}"""
    row = con.execute("SELECT COALESCE(MAX(updated_at),0) FROM edge").fetchone()
    edge_t = row[0] if row else 0
    ph = ",".join("?" * len(DERIVED_KINDS))
    row = con.execute(
        "SELECT COALESCE(MAX(created_at),0), COUNT(*) FROM content_block "
        "WHERE kind IN (%s)" % ph, DERIVED_KINDS).fetchone()
    content_t, n_derived = (row[0], row[1]) if row else (0, 0)
    return {
        "edge_t": edge_t,
        "edge_age_h": round((time.time() - edge_t) / 3600, 1) if edge_t else 0.0,
        "n_derived": n_derived,
        "stale": bool(content_t > edge_t and n_derived >= MIN_NEW),
    }


# keyword 二部图的覆盖 —— 另一条独立的新鲜度
#
# 为什么单列：它喂给两个检索组件（query_terms 算查询词 IDF、expand 做共现扩展），
# 而【没有任何代码调用 keywords.build】—— 只能手动建，建过一次就再不更新。
# 实测发现它停在 136073 块时期，与当前同口径块数差 50357（38% 未覆盖），
# 也就是说查询词权重与扩展都建立在过期数据上。
#
# 它与「边/社区」的陈旧原因不同（那两个靠 derived 触发），
# 所以不能用同一个判据，也不该被对方的 fresh 短路掉。
KW_KINDS = ("subtitle", "subtitle_seg", "danmaku", "comment", "meta")
KW_MIN_NEW = 50     # 差这么多块才值得重建（建一次要几十秒）


def keyword_staleness(con) -> dict:
    """keyword 二部图有多旧：{kw_stored, kw_expect, kw_missing, kw_stale}"""
    # ★ 原来读 `SELECT MIN(n_blocks) FROM keyword`，把「最小词的覆盖块数」当成
    #   「已收录的块数」。那个判断能工作，纯粹因为 n_blocks 曾写错成「扫描的总块数」
    #   （所有词都一样）—— 于是 MIN 恰好等于总块数、missing 恒为 0。
    #
    #   一旦把 n_blocks 修正成真实 df（见 retrieve/keywords.py），MIN(n_blocks) 变成 2，
    #   missing 变成 14 万 → 永远判定 stale。实测踩到：连续两次 refresh 都白跑 42 秒
    #   重建 keyword，而返回值 rebuilt=False。
    #
    #   现在用真实计数：参与建图的块数 vs 应有的块数。
    try:
        stored = con.execute(
            "SELECT COUNT(DISTINCT block_id) FROM keyword_block").fetchone()[0]
    except Exception:
        stored = None
    ph = ",".join("?" * len(KW_KINDS))
    expect = con.execute(
        "SELECT COUNT(*) FROM content_block WHERE kind IN (%s)" % ph,
        KW_KINDS).fetchone()[0]
    # ★ missing 不能用「应有块数 - 参与建图块数」：分词后无有效词的块（「666」「好耶」
    #   这类）本来就不进二部图，实测 144953 里有 11626 个这样的块。拿 11626 跟 0 比，
    #   等于永远判 stale、每次 refresh 白跑 42 秒。所以要跟「上次建图时的块数」比增量。
    try:
        _prev = con.execute(
            "SELECT v FROM meta_kv WHERE k='kw_block_total'").fetchone()
        prev = int(_prev[0]) if _prev and _prev[0] else None
    except Exception:
        prev = None
    # 没记过基线时判为新鲜（下次建图会写基线），避免第一次就触发全量重建。
    missing = (expect - prev) if prev is not None else 0
    # kw_stored 报「建图时收录了多少块」。边改成按需物化之后 keyword_block 可能是空的
    # （默认就不建），此时 COUNT(DISTINCT block_id) 是 0，会被误读成「图空了」。
    # 真值记在 meta_kv 的基线里，优先用它。
    return {
        "kw_stored": prev if prev is not None else stored,
        "kw_expect": expect,
        "kw_missing": missing,
        "kw_stale": bool(prev is None and stored is None) or missing >= KW_MIN_NEW,
    }


def _run(cmd: list, timeout: int = 600) -> int:
    kw = {}
    if sys.platform == "win32":
        kw["encoding"] = "utf-8"
        kw["errors"] = "replace"
    r = subprocess.run(cmd, cwd=str(_ROOT), capture_output=True,
                       text=True, timeout=timeout, **kw)
    return r.returncode


def refresh(con=None, verbose: bool = True, force: bool = False) -> dict:
    """需要时重建边与社区。返回 {rebuilt, reason, ...}"""
    own = con is None
    if own:
        con = connect(DB)
    try:
        st = staleness(con)
        kst = keyword_staleness(con)

        # keyword 与「边/社区」是两条独立的陈旧线，都要查 ——
        # 结构 fresh 不代表 keyword 新（它们的触发源不同）。
        kw_rebuilt = False
        if force or kst["kw_stale"]:
            missing_before = kst["kw_missing"]       # 先存一份，重建后会被刷新掉
            root0 = Path(_ROOT)
            rc_kw = _run([sys.executable, "-m", "bili_digest.retrieve.keywords",
                          "--build"], timeout=900)
            kw_rebuilt = rc_kw == 0
            kst = keyword_staleness(con)
            if verbose:
                print("  keyword 表重建：%s（差 %d 块 → 现差 %d，rc=%d）"
                      % ("成功" if kw_rebuilt else "失败",
                         missing_before, kst["kw_missing"], rc_kw))

        if not (force or st["stale"]):
            if verbose:
                print("  结构新鲜，跳过（边 %.1f 小时前 · 派生块 %d）"
                      % (st["edge_age_h"], st["n_derived"]))
            return {"rebuilt": False, "reason": "fresh", "keyword_rebuilt": kw_rebuilt,
                    **st, **kst}
        t0 = time.time()
        # 顺序不能反：社区划分依赖边。走 CLI 而不是直接调函数 ——
        # 那两个入口的 CLI 已经在用，参数验证过。
        root = Path(_ROOT)      # _ROOT 是 str，拼接要用 Path
        rc1 = _run([sys.executable, "-m", "bili_digest.graph.graph", "--build"])
        rc2 = _run([sys.executable, "-m", "bili_digest.retrieve.community", "--run"])
        n_edge = con.execute("SELECT COUNT(*) FROM edge").fetchone()[0]
        n_comm = con.execute("SELECT COUNT(DISTINCT comm_id) FROM community").fetchone()[0]
        out = {
            "rebuilt": True,
            "reason": "force" if force else "stale",
            "edges": n_edge,
            "communities": n_comm,
            "rc": [rc1, rc2],
            "keyword_rebuilt": kw_rebuilt,
            "seconds": round(time.time() - t0, 1),
            **kst,
        }
        if verbose:
            print("  重建结构：边 %d 条 · 社区 %d 个 · %.1fs（rc=%s）"
                  % (n_edge, n_comm, out["seconds"], out["rc"]))
        return out
    finally:
        if own:
            con.close()


def main() -> int:
    import argparse
    from bili_digest import paths as _p
    _p.enable_utf8_stdout()
    ap = argparse.ArgumentParser(description="结构新鲜度：需要时重建边与社区")
    ap.add_argument("--status", action="store_true", help="只看现状")
    ap.add_argument("--run", action="store_true", help="需要就重建")
    ap.add_argument("--force", action="store_true", help="无条件重建")
    a = ap.parse_args()
    con = connect(DB)
    try:
        if a.force:
            refresh(con, verbose=True, force=True)
            return
        st = staleness(con)
        if a.run:
            refresh(con, verbose=True)
            return
        kst = keyword_staleness(con)
        print("  边最后重建:  %.1f 小时前" % st["edge_age_h"])
        print("  派生内容块:  %d（阈值 %d）" % (st["n_derived"], MIN_NEW))
        print("  结构需重建:  %s" % ("是" if st["stale"] else "否"))
        print("  keyword 覆盖: 记录 %s / 当前 %d（差 %d，阈值 %d）"
              % (kst["kw_stored"], kst["kw_expect"], kst["kw_missing"], KW_MIN_NEW))
        print("  keyword 需重建: %s" % ("是" if kst["kw_stale"] else "否"))
    finally:
        con.close()


if __name__ == "__main__":
    main()