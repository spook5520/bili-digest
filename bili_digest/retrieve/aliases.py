# -*- coding: utf-8 -*-
"""aliases —— 从语料里挖「术语 → 它在文中实际怎么被写」的别名，用于查询侧扩展

为什么需要（诊断结论）
    术语档 R@10 只有 42.5%（本项目自测 50%），三层归因的结论是：
    排序层只占 5%，剩下的失败几乎全在召回；而召回的根因之一是
    **查询词与条目的实际用词不重合** ——
      「检索增强生成」这个查询，命中的那期视频通篇写的是 RAG；
      「赛博朋克2077」的那期写的是 NCPD / CDPR。

    这与 termify 是**同族但反方向**：
      termify  口语 → 术语   （用户说得生活化，语料是术语）
      aliases  术语 → 别名   （用户说全称，语料写缩写）

别名从哪来：只从语料挖，不手写词表
    对每个「中文主题词 t」与每个「拉丁词 a」，统计
        P(a|t) = 含 t 的条目里也含 a 的比例
        lift   = P(a|t) / P(a)             （a 在全库的普遍程度）
    收 t→a 当且仅当：共现条目 >= 2、P(a|t) >= 0.30、lift >= 1.5。
    假名的形态（RAG/LLM/GPT）不需要规则 —— 是统计把它挑出来的。

    实测（733 条目 · 1248 个中文主题词 · 7654 个拉丁候选）：
        检索增强生成 → rag (P=0.63, lift=33)      ← 正确
        大语言模型   → llama (P=0.57, lift=52)    ← 可用
        赛博朋克2077 → ncpd  (P=0.44, lift=81)    ← 正确
        半导体制造   → euv   (P=1.00, lift=244)   ← 正确
        通过阈值的词 109 个

    ★ 但挖掘一定有噪声：同一条规则也给「B站弹幕文化 → mygo」（一个乐队名）。
      所以本模块【不自动全量启用】，只在显式开关下用，且只取 top-1/2。

扩展放在哪一层：查询侧
    索引侧要把别名写进块文本，必须重建 FTS + 向量（11~20 分钟），
    而且之后所有查询都受影响、不可按次撤销。
    查询侧只多几次检索（毫秒级），开关即回滚，且能复用 retrieve 里
    已经验证过的「多变体 RRF 融合」那条路（termify 就是走它拿的 +23.3pt）。
    所以选查询侧。

用法
    python -m bili_digest.retrieve.aliases --build     # 重建别名表（写 .cache）
    python -m bili_digest.retrieve.aliases --show      # 看表
    KB_ALIAS=1 kb search "检索增强生成"                # 开启扩展
"""
import json
import os
import re

from bili_digest import paths  # noqa: E402,F401

MIN_CO = 2          # 至少共同出现于 2 个条目
MIN_P = 0.30        # P(别名|术语)
MIN_LIFT = 1.5      # 相对全库的富集倍数
MAX_ALIAS = 2       # 每个词最多扩展几个

LAT = re.compile(r"[A-Za-z][A-Za-z0-9\-]{1,11}")
STOP = {"http", "https", "com", "www", "bilibili", "app", "up", "the", "and",
        "for", "api", "pro", "plus", "max", "mini", "beta"}


def cache_path():
    from bili_digest.paths import DATA_DIR
    return DATA_DIR / ".cache" / "aliases.json"


def mine(con, min_co: int = MIN_CO, min_p: float = MIN_P,
         min_lift: float = MIN_LIFT) -> dict:
    """从语料挖别名表：{中文术语: [拉丁别名, ...]}"""
    items = {}
    for uid, text in con.execute("SELECT item_uid, text FROM content_block"):
        d = items.setdefault(uid, {"zh": set(), "lat": set()})
        for m in LAT.finditer(text or ""):
            d["lat"].add(m.group(0).lower())
    for uid, content in con.execute(
            "SELECT item_uid, content FROM derived WHERE kind='topics'"):
        d = items.setdefault(uid, {"zh": set(), "lat": set()})
        try:
            ts = json.loads(content or "[]")
        except Exception:
            continue
        for t in ts:
            s = str(t).strip()
            if 2 <= len(s) <= 14 and any("\u4e00" <= c <= "\u9fff" for c in s):
                d["zh"].add(s)
    n_items = len(items) or 1
    from collections import Counter
    df_a = Counter(a for d in items.values() for a in d["lat"])
    df_t = Counter(t for d in items.values() for t in d["zh"])
    pair = Counter((t, a) for d in items.values()
                   for t in d["zh"] for a in d["lat"])
    out = {}
    for (t, a), n in pair.items():
        if n < min_co or len(a) < 2 or a in STOP or df_a[a] < 2:
            continue
        p_at = n / df_t[t]
        lift = p_at / max(df_a[a] / n_items, 1e-9)
        if p_at >= min_p and lift >= min_lift:
            out.setdefault(t, []).append((lift, a))
    return {t: [a for _l, a in sorted(v, reverse=True)[:MAX_ALIAS]] for t, v in out.items()}


def load(table=None) -> dict:
    if table is not None:
        return table
    p = cache_path()
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def expand(query: str, limit: int = MAX_ALIAS, table=None) -> list:
    """查询侧扩展：整串精确命中才扩（不做子串替换 —— 那会引入不可控的改写）"""
    q = (query or "").strip()
    if not q or re.search(r"^[A-Za-z0-9 \-]+$", q):
        return []           # 纯拉丁查询不需要别名扩展
    # 去掉与查询本身相同的别名：否则会多出一条和原句一样的召回路，
    # 在 RRF 里给同一个结果重复加分（等于偷偷改了权重）
    return [a for a in load(table).get(q, []) if a and a != q][:limit]


def build(con=None, verbose: bool = True) -> dict:
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB
    con = con or connect(DB)
    t = mine(con)
    p = cache_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(t, ensure_ascii=False), encoding="utf-8")
    if verbose:
        print("  别名表 %d 个词 → %s" % (len(t), p))
    return t


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="语料内别名挖掘")
    ap.add_argument("--build", action="store_true")
    ap.add_argument("--show", action="store_true")
    a = ap.parse_args()
    if a.build:
        build()
    if a.show or not a.build:
        t = load()
        print("  表内 %d 个词" % len(t))
        for k in list(t)[:20]:
            print("   %-14s → %s" % (k, t[k]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
