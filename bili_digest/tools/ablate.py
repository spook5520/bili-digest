# -*- coding: utf-8 -*-
"""
ablate —— 消融实验：逐个摘掉检索组件，看它到底有没有用

为什么需要（论文级的最低要求）
    此前只有「当前配置」的读数，没有「去掉某个组件会怎样」。
    于是双路融合、RRF、字面加权、短块降权全都没有对照 ——
    它们【是不是有用】只是注释里的说法。

    本项目吃过一次这个亏：SHORT_PENALTY 后来实测对 R@10 毫无影响，
    而注释里写的是「实测 0.55 比 0.3/1.0 好」——那个「好」从来没被验证过。

★ 查询类型必须分组（这是第一次跑完才发现的）
    用改写档（口语查询）跑，得到：no_vector → R@10 0%，no_fts → 零差。
    看起来「全文路完全无用」。但改写档是【口语】——
    「那个谁把酒喝得特别猛」这种词在库里根本不存在，FTS 是字面匹配，
    它当然是 0%。**这不代表 FTS 无用，只代表在这组查询上无用。**

    所以本模块跑两组：
      colloquial  改写档（口语、跨语体）—— 考的是语义能力
      literal     库内术语（模块名/技术名）—— 考的是字面匹配能力
    两组结论会不同，分开报才诚实。
"""

import os as _os
import statistics
import sys as _sys

ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
from bili_digest import paths  # noqa: E402,F401


VARIANTS = [
    ("full",       {},                        "当前配置"),
    ("no_rrf",     {"no_rrf": True},           "两路都取但不融合"),
    ("no_vector",  {"no_vector": True},        "只用全文（BM25）"),
    ("no_fts",     {"no_fts": True},           "只用向量"),
    ("no_literal", {"_patch": {"LITERAL_BOOST": 1.0}}, "关掉字面加权"),
    ("no_short",   {"_patch": {"SHORT_PENALTY": 1.0}}, "关掉短块降权"),
    # adaptive 是按消融结论做的改进：术语查询降向量权重。
    # 它该在 literal 组上升、在 colloquial 组上不降 —— 否则就是拿一头换一头。
    ("adaptive",   {"adaptive": True},        "按字面支持度调权（候选改进）"),
]


def dead_topic_terms(con, terms: list) -> list:
    """全库没有一个块包含这个词 —— 这种主题词不可能是「可检索」的查询

    实测背景（术语档三层归因）：40 条查询里 10 条的词在全库出现 0 次，
    它们是 LLM 给条目打的类目填充（例如给一期计算机网络课打上「B站弹幕文化」）。
    这类词当查询用，测的不是检索能力，是打分器的想象力。
    """
    # ★ 必须去掉空白再比：subtitle_seg 的 text 是【空格分隔的字幕词】，
    #   所以「半导体制造」在库里写作「半导体 制造」。直接 LIKE 会把它判成死词
    #   —— 实测：不加 REPLACE 会多滤掉 3 条其实有内容的主题词。
    dead = []
    for t in terms:
        key = "".join((t or "").split())
        n = con.execute(
            "SELECT COUNT(*) FROM content_block WHERE REPLACE(text,' ','') LIKE ?",
            ("%" + key + "%",)).fetchone()[0]
        if n == 0:
            dead.append(t)
    return dead


def literal_queries(con, n: int = 40, drop_dead: bool = False) -> list:
    """术语型查询：从库里取真实技术名词，目标是它所属的条目

    为什么要另造一组：口语改写档考的是「跨语体语义」，
    而 FTS（字面匹配）在这种查询上天然无效 —— 用它判定「FTS 无用」是错的。
    术语查询才是 FTS 的主场，也是它该被证明有用的地方。

    drop_dead=True 时滤掉「全库 0 命中」的主题词，并把滤掉哪些写到
    .cache/literal_dropped.json —— 过滤要可撤销：记下来才能恢复，
    也能回答「这次评估用的是哪一版查询集」。
    """
    import json as _json
    rows = con.execute(
        "SELECT i.uid, d.content FROM item i JOIN derived d ON d.item_uid = i.uid "
        "WHERE d.kind = ? ORDER BY i.published_at DESC LIMIT 800",
        ("topics",)).fetchall()
    out = []
    seen = set()
    for uid, content in rows:
        if uid in seen:
            continue
        try:
            ts = _json.loads(str(content or "[]"))
        except Exception:
            continue
        for t in ts:
            # 只要「像术语的」：含拉丁字母或较长，排除泛词
            s = str(t).strip()
            if len(s) >= 4 and (any(c.isascii() and c.isalpha() for c in s) or len(s) >= 5):
                out.append((uid, s, s))
                seen.add(uid)
                break
        if len(out) >= n:
            break
    if drop_dead:
        dead = set(dead_topic_terms(con, [q for _u, q, _s in out]))
        if dead:
            kept = [x for x in out if x[1] not in dead]
            try:
                from pathlib import Path as _P
                from bili_digest.paths import DATA_DIR as _D
                import json as _j
                p = _P(_D) / ".cache" / "literal_dropped.json"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(_j.dumps({"dropped": sorted(dead),
                                       "kept": [q for _u, q, _s in kept]},
                                      ensure_ascii=False, indent=1), encoding="utf-8")
            except Exception:
                pass
            return kept
    return out


def _run(con, vi, qs, kwargs, patch=None, top_k=10):
    from bili_digest.retrieve import rag_core as rc
    from bili_digest.retrieve import retrieve as rv
    saved = {}
    if patch:
        for k, v in patch.items():
            if hasattr(rc, k):
                saved[k] = getattr(rc, k)
                setattr(rc, k, v)
    try:
        rr = []
        for uid, q, _src in qs:
            hits = rv.retrieve(con, vi, q, granularity="item", top_k=top_k,
                               mode="hybrid", **kwargs)
            uids = [h.get("item_uid") for h in hits]
            rr.append(1.0 / (uids.index(uid) + 1) if uid in uids else 0.0)
        return rr
    finally:
        for k, v in saved.items():
            setattr(rc, k, v)


def run(qs, label: str, top_k: int = 10, verbose: bool = True) -> dict:
    from bili_digest.retrieve import rag_core as rc
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB, VEC

    con = connect(DB)
    con.row_factory = __import__("sqlite3").Row
    vi = rc.VectorIndex(str(VEC))
    if verbose:
        print("── %s：%d 条查询 · top_k=%d" % (label, len(qs), top_k))

    rows = []
    base = None
    for name, kw0, note in VARIANTS:
        # ★ 必须拷贝：VARIANTS 是模块级 list，直接 pop 会把 _patch 永久删掉，
        # 于是第二组（literal）跑的时候 no_literal/no_short 的开关就失效了 ——
        # 结果会静默变成「和 full 一样」，看起来像「这个组件确实没用」。
        kw = dict(kw0)
        patch = kw.pop("_patch", None)
        rr = _run(con, vi, qs, kw, patch, top_k)
        r10 = sum(1 for x in rr if x > 0) * 100.0 / max(len(rr), 1)
        mrr = statistics.mean(rr) if rr else 0.0
        rows.append({"name": name, "note": note, "r10": r10, "mrr": mrr, "rr": rr})
        if name == "full":
            base = rr
        if verbose:
            print("  %-11s R@%d %5.1f%%   MRR %.4f   %s" % (
                name, top_k, r10, mrr, note))
    con.close()

    import numpy as np
    try:
        from bili_digest.tools import stats_test as st
    except Exception:
        st = None
    for r in rows[1:]:
        d = np.asarray(r["rr"]) - np.asarray(base)
        r["delta_mrr"] = float(d.mean())
        if st and base:
            try:
                rep = st.report_many([(r["name"], d.tolist(), float(np.std(d, ddof=1)))])
                row = (rep.get("rows") or [{}])[0]
                r["p"] = row.get("wilcoxon", {}).get("p")
                r["reject"] = row.get("reject")
            except Exception:
                pass
    if verbose:
        print()
        print("  与 full 配对比较：")
        for r in rows[1:]:
            print("    %-11s ΔMRR %+.4f  p=%.4f  显著=%s" % (
                r["name"], r["delta_mrr"], r.get("p") or -1, r.get("reject")))
        print()
    return {"rows": rows, "n": len(qs), "label": label}


def main() -> int:
    import argparse
    from bili_digest import paths as _p
    _p.enable_utf8_stdout()
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB
    ap = argparse.ArgumentParser(description="消融实验：逐个摘掉检索组件")
    ap.add_argument("--queries", type=int, default=40)
    ap.add_argument("--top-k", type=int, default=10)
    ap.add_argument("--both", action="store_true",
                    help="两组都跑：口语改写档 + 术语查询（推荐）")
    a = ap.parse_args()

    from bili_digest.tools import rewrite_eval as rwe
    con = connect(DB)
    con.row_factory = __import__("sqlite3").Row
    try:
        if a.both:
            r1 = run(rwe.make(a.queries), "colloquial（口语改写档）", a.top_k)
            print()
            r2 = run(literal_queries(con, a.queries), "literal（库内术语）", a.top_k)
            print()
            print("  ★ 两组结论若不同，说明能力【依赖查询类型】—— 这才是要写进文档的事实")
        else:
            run(rwe.make(a.queries), "colloquial（口语改写档）", a.top_k)
    finally:
        con.close()


if __name__ == "__main__":
    main()