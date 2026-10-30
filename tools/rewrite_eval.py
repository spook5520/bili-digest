"""造「改写查询」评估档 —— 用它验掉上一轮的段摘要试点

背景（两条独立的线索在这里汇合）
    ① 上一轮：段摘要试点质量过关，但「用摘要原文查自己」饱和（MRR 1.000），
       测不出价值。段摘要的真实价值在「用户不记得原话、只记得大意」，
       那需要【改写的查询】这一档。
    ② 这一轮读 Not All Queries Need Rewriting (ICLR 2026)：
       生产端的查询改写【不该加】—— 领域依赖、门控 AUC 仅 0.593、
       oracle 上限只 +3pp。但那说的是【改用户的查询】，与这里要造的
       【评估用评估档】是两件事：前者改输入，后者只生成测试集，不动生产链路。

这一档为什么非有不可
    它是「检索能力」唯一能测到真实难度的档：
      标题档   R@1 100%（饱和）
      主题词档 派生词，与原文有语义鸿沟
      片段档   原文片段（仍是原文措辞）
      改写档   ★ 用 LLM 把内容改写成「用户会怎么问」—— 措辞、粒度、
               省略习惯都与原文不同，这才接近真实回忆
    造法：拿已有的 seg_summary（它本身就是内容的浓缩）→ 改写成口语问题。

    ★ 关键是「改写」的方向要对：不是把查询写得更全（那是扩展，已被证伪），
      而是写得更【像人说话】—— 省略、口语、用不同的词、可能记错细节。
      所以提示词明确要求这几件事，并要求【不要】照抄摘要里的词。
"""
import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)
import paths  # noqa: E402,F401


import json
import sys
import hashlib
import time
from pathlib import Path


CACHE = Path(__file__).parent / ".cache" / "rewrite_cache.json"

PROMPT = """下面是一段视频内容要点。请把它改写成【一个用户在回忆时可能问出的检索语句】。

要求：
- 像人平时说话那样：可以省略、口语化、语序随意
- 【不要】照抄要点里的词，换成同义或更笼统的说法
- 可以只记得大概（比如只说得出用途、场景，说不得具体名词）
- 长度像一句自然的问话（15~40 字）
- 只输出这一句，不要解释

要点：{text}

输出 JSON：{{"query": "..."}}"""


def _load() -> dict:
    try:
        return json.loads(CACHE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save(d: dict) -> None:
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    CACHE.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")


def make(limit: int = 20, use_seg_summary: bool = True, src_kind: str | None = None,
         with_block_id: bool = False):
    from extract import call_llm
    from core_schema import connect
    from paths import DB
    con = connect(DB)
    con.row_factory = __import__("sqlite3").Row
    cache = _load()

    # 素材：优先用 seg_summary（它本身就是浓缩过的内容），
    # 没有的话退回 subtitle_seg 的一段。
    #
    # ★ src_kind 显式指定时优先。加它的原因：
    #   seg_summary 只有 196 条，生成 192 条查询后区间仍然宽 12.5pt；
    #   而 summary 有 597 条 —— 整条摘要，一段话，比 seg_summary 更适合当「一期讲了什么」的来源。
    #   13.4 说要把不一致对数提到 15~20 对，约需 400~550 条查询，这是能拿到的最便宜扩展。
    if src_kind is None:
        src_kind = "seg_summary" if use_seg_summary else "subtitle_seg"
    # with_block_id=True 时多取 id —— 用来做【块级 gold】（查询源自哪一条块）。
    # 缓存键是 md5(uid|text)，不含 id，所以加它不会让已有缓存失效。
    _cols = "id, item_uid, text" if with_block_id else "item_uid, text"
    rows = con.execute(f"""SELECT {_cols} FROM content_block
                          WHERE kind=? GROUP BY item_uid LIMIT ?""",
                       (src_kind, limit * 2)).fetchall()
    print(f"  素材 kind={src_kind}，候选 {len(rows)} 条\n")

    out = []
    for r in rows:
        uid, text = r["item_uid"], r["text"] or ""
        # seg_summary 是多段连在一起，取第 2 段（跳过开场套话）
        if src_kind == "seg_summary":
            import re
            parts = [p.strip() for p in re.split(r"第\d+段：", text) if p.strip()]
            text = parts[1] if len(parts) > 1 else (parts[0] if parts else "")
        text = " ".join(text.split())[:200]
        if len(text) < 20:
            continue
        hkey = hashlib.md5(f"{uid}|{text}".encode()).hexdigest()
        if hkey in cache:
            q = cache[hkey]
        else:
            try:
                raw = call_llm(PROMPT.format(text=text), timeout=120)
                q = (json.loads(raw).get("query") or "").strip()
            except Exception as e:
                print(f"    [!] {type(e).__name__}: {str(e)[:40]}")
                continue
            if not q:
                continue
            cache[hkey] = q
        out.append((uid, q, text[:60], r["id"]) if with_block_id
                   else (uid, q, text[:60]))
        if len(out) >= limit:
            break
    _save(cache)
    print(f"  造出 {len(out)} 条改写查询（缓存 {len(cache)}）\n")
    for _it in out[:6]:
        q, src = _it[1], _it[2]
        print(f"    {q}")
        print(f"        ← 源: {src}…")
    con.close()
    return out


def evaluate(limit: int = 20):
    """用改写查询测「段摘要」的价值：有 seg_summary vs 没有"""
    import rag_core as rc
    from core_schema import connect
    from paths import DB, VEC
    con = connect(DB)
    con.row_factory = __import__("sqlite3").Row
    vi = rc.VectorIndex(str(VEC))
    qs = make(limit)
    if not qs:
        con.close()
        return

    # 分成两组：有 seg_summary 的条目 vs 没有的
    have = {r["item_uid"] for r in con.execute(
        "SELECT DISTINCT item_uid FROM content_block WHERE kind='seg_summary'")}
    g_have = [(u, q) for u, q, _s in qs if u in have]
    g_none = [(u, q) for u, q, _s in qs if u not in have]
    print(f"  有 seg_summary 的条目: {len(g_have)} 条查询 · "
          f"没有的: {len(g_none)} 条\n")

    def mrr(items, kinds=None):
        ranks = []
        for uid, q in items:
            hits = rc.hybrid(con, vi, q, top_k=10, kinds=kinds)
            uids = [h.get("item_uid") for h in hits]
            ranks.append(uids.index(uid) + 1 if uid in uids else None)
        n = len(ranks) or 1
        hit = sum(1 for x in ranks if x)
        m = sum(1 / x for x in ranks if x) / n
        return hit / n, m, ranks

    print("═══ 结果 ═══\n")
    for label, items in (("有 seg_summary", g_have), ("无 seg_summary", g_none)):
        if not items:
            continue
        r10, m, ranks = mrr(items)
        print(f"  {label:<18} R@10 {r10*100:5.0f}%  MRR {m:.3f}   排名 {ranks}")
    print()
    print("  读法：")
    print("    · 若「有 seg_summary」组明显更好 → 段摘要确实提供了新的检索入口")
    print("      （但要小心：两组的条目本身不同，这仍是观察而非对照实验）")
    print("    · 若两组都差 → 说明改写查询这一档确实比前几档难，")
    print("      而当前检索在这种难度下的表现才是真实水平")
    con.close()


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "make"
    n = 20
    for a in sys.argv[1:]:
        if a.isdigit():
            n = int(a)
    if mode == "eval":
        evaluate(n)
    else:
        make(n)
