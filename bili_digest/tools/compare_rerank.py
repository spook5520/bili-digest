# -*- coding: utf-8 -*-
"""compare_rerank —— bestfit 三种 list-wise 排法的【离线配对对照】

为什么要单独一个脚本
    bestfit.py 只负责产出排序下标，不负责判断「有没有变好」。
    而 failed_directions.md:15 判 BestFit 无效是 n=1 的定性观察，:26 记的
    heuristic_rerank 无改善也是 n=40 的比例读数 —— 都没有配对显著性检验。
    AGENTS-PLAN.md 要求：可检测下限 0.011，小于 1.1pt 的改动一律按未证实处理。
    所以这里在同一批查询、同一批候选、同一份 gold 上做【查询级配对】比较。

★ 三条口径边界（结论的含义全靠它们限定，改一条结论就不成立）
    ① 「原顺序」不是 flywheel.jsonl 的行顺序。
       _flywheel_log() 只落【本次新判定、未命中 judge_cache】的块，text 截到
       400 字，且跨 4 天多次评估累积追加（实测 486 组里 252 组有重复 block_id、
       116 组跨天）。它是【判定日志】，不是评估快照，写盘顺序不是检索顺序。
       --source hybrid 用 eval_retrieval.collect_pool() 重建真实池，顺序 = 多路
       入池中【第一个变体】的检索排名，与 eval_retrieval.run() 算指标时一致；
       --source flywheel 则改用确定性乱序，明确承认它是无信息输入。

    ② 两个池源，基线含义完全不同，【绝不能混用或互推】：
       · --source hybrid：用 collect_pool 重建【真实检索排名】作 original 基线。
         它走 rag_core.hybrid —— block 粒度、【不含 mLateOn】；mLateOn 接在
         retrieve.py:488-496 的 item 粒度路径上，是另一条链路。所以这个池
         回答「LLM list-wise 能否改进 hybrid 的 block 池排序」，【不是】
         「能否超过生产检索的 mLateOn」。
         实测 486 query 只剩 55 个可用（410 个池不足 3 条有 gold 的块、
         440 块无 gold——flywheel 的查询来自历史评估，块后来删过又重建，
         md5(q|全文) 大量失配）。n=55 的可检测下限 ≈0.034，比 1.1pt 差 3 倍，
         【这个池源给不了可判读的结论】，只作方向性读数。
       · --source flywheel：用 flywheel 的 (q,block_id) 全量候选，按内容去重、
         从 content_block 回查全文，用【确定性乱序】作 original 基线（无信息输入）。
         实测 350 个「相关+不相关」混合的 query（抽样后仍有混合），n 足够。它回答的是
         「给足证据后 LLM 能否从无信息池里把相关块提到前面，PermSC/Setwise
         是否比单次 list-wise 更稳」，【不回答】「接到检索上能涨几个点」。
       bestfit.py docstring 里「对手已换成 mLateOn」说的是技术可行性，
       不是本实验的直接对照对象。

    ③ gold（0~3）由 eval_retrieval.judge_batch 的同一个 LLM 判出：
       hybrid 源取自 bili_digest/tools/.cache/judge_cache.json（键 md5(q|全文)，
       30269 条）；flywheel 源取自 flywheel.score（同一次判定的落盘结果）。
       用 LLM 重排去贴合这份 gold，正确解读是【对齐下游 LLM 的偏好】，
       不能当成独立人工标注上的提升。eval_retrieval.py 开头也明说：
       同一套判分标准下比较 A 与 B，判分偏差在两边同时出现，相对差值可信、
       绝对分数不可信 —— 这正是本脚本只用配对差值的原因。

对照的方法
    original   池原顺序（基线，不调 LLM）
    heuristic  rag_core.heuristic_rerank —— 手写规则，failed_directions.md:26 的那一套
    single     bestfit.rank_single        —— 一次 list-wise 全排
    permsc     bestfit.rank_permsc(k=3)  —— 3 个输入排列各排一次，按平均名次聚合
    setwise    bestfit.rank_setwise(g=3) —— 每轮在 3 条里挑 1 条，约 n-1 次调用
    oracle     按 gold 降序（天花板，只作参照，不参与显著性检验）

    ★ 证据给足 700 字（bestfit 默认），直接回击 :15 判定的根因 text[:220]。

成本与断点续跑
    LLM 响应按 md5(prompt) 缓存到 .cache/compare_rerank_llm.json；
    每个查询算完立刻把结果写进 .cache/compare_rerank_result_<source>.json，
    重跑只补没做完的查询。429 / 超时有限重试，不静默吞错。
    --dry-run 用确定性假 LLM 验证管线，结果【不可用于结论】。

用法
    python -m bili_digest.tools.compare_rerank --build --source both   # 建两个池（不烧 LLM）
    python -m bili_digest.tools.compare_rerank --dry-run --limit 5     # 验管线
    python -m bili_digest.tools.compare_rerank --run --limit 60        # pilot
    python -m bili_digest.tools.compare_rerank --report --source both  # 只读结果报统计
    # 换池源、换方法、限制证据字数：
    python -m bili_digest.tools.compare_rerank --run --source hybrid \
        --methods original,heuristic,single,permsc,oracle --limit 0
"""
import argparse
import hashlib
import json
import math
import os
import random
import statistics
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from bili_digest import paths  # noqa: E402,F401

# __file__ = <root>/bili_digest/tools/compare_rerank.py → parents[2] = <root>
ROOT = Path(__file__).resolve().parents[2]
CACHE = Path(".cache")
LLM_CACHE = CACHE / "compare_rerank_llm.json"
JUDGE_CACHE = Path("bili_digest/tools/.cache/judge_cache.json")
FLYWHEEL = CACHE / "flywheel.jsonl"

METHODS = ("original", "heuristic", "single", "permsc", "setwise", "oracle")
LLM_METHODS = ("single", "permsc", "setwise")


def pool_path(src: str) -> Path:
    return CACHE / ("compare_rerank_pool_%s.json" % src)


def result_path(src: str) -> Path:
    return CACHE / ("compare_rerank_result_%s.json" % src)


def _md5(s: str) -> str:
    return hashlib.md5(s.encode("utf-8")).hexdigest()


def _valid_response(raw: str, prompt: str) -> bool:
    """LLM 响应必须真的含可用排序，否则视为失败并重试。

    ★ 为什么必须有这一层（2026-11-12 实测逼出来的）：
      Setwise 的响应里出现过 {"best": null} / {"best": 0} / 空串 /
      畸形 JSON / 模型擅自加 note 字段。而 bestfit._parse_best 会把这些都
      兜底成【选窗口第一条】，等价于「模型认为不用重排」—— 失败被静默记成
      一次合法判断，还会被缓存下来。实测 230 条响应里 9 条如此（3.9%），
      足以把 Setwise 的表面读数压低一大截。这与本项目此前 0.639（占位向量）
      和 0.2043（丢掉语义基分）两个伪结果同型：测量链坏了，不是方法坏了。
    """
    try:
        d = json.loads(raw or "")
    except Exception:
        return False
    if not isinstance(d, dict):
        return False
    if '{"best"' in prompt:                 # Setwise 的 SETWISE_TAIL
        v = d.get("best")
        return isinstance(v, int) and not isinstance(v, bool) and v >= 1
    o = d.get("order")                      # list-wise 的 PROMPT_TAIL
    return isinstance(o, list) and len(o) >= 2


def _read_json(p: Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json(p: Path, obj) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


# ─────────────────────────────────────────────────────────────────────────────
# 阶段 1：建池（只读数据库 + 只读判定缓存，不调 LLM）
# ─────────────────────────────────────────────────────────────────────────────

def _build_hybrid(pool_size: int = 10) -> dict:
    """池源 A：重建真实检索池（collect_pool 第一变体排名）。

    ★ 实测（2026-11-12）：486 个 query 只有 55 个可用 —— 410 个池不足 3 条
      有 gold 的块、440 块无 gold。原因是 flywheel 的查询来自历史多次评估，
      而 content_block 后来删过又重建过，md5(q|全文) 大量失配。
      n=55 时 detectable_delta(55, σ≈0.088) ≈ 0.034，比 1.1pt 下限差 3 倍，
      【这个池源不足以判读 1.1pt 级差异】，只能给方向性读数。
    """
    import sqlite3
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB, VEC
    from bili_digest.retrieve import rag_core as rc
    from bili_digest.tools import eval_retrieval as ev

    judge = _read_json(JUDGE_CACHE, {})
    if not judge:
        raise RuntimeError("judge_cache 为空或不存在：%s" % JUDGE_CACHE)
    queries = []
    for line in FLYWHEEL.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        q = json.loads(line).get("q")
        if q and q not in queries:
            queries.append(q)

    con = connect(DB)
    con.row_factory = sqlite3.Row
    vi = rc.VectorIndex(str(VEC))
    out, stats = [], {"queries": len(queries), "kept": 0, "no_mix": 0,
                      "too_small": 0, "gold_missing": 0, "blocks": 0}
    t0 = time.time()
    try:
        for n, q in enumerate(queries, 1):
            # 与 eval_retrieval.run() 默认的两路入池完全一致
            pool = ev.collect_pool(con, vi, q, [{}, {"recency": 0.3}], pool_size)
            items, miss = [], 0
            for bid, text, uid in pool[:pool_size]:
                g = judge.get(_md5("%s|%s" % (q, text)))
                if g is None:
                    miss += 1
                    continue        # 无 gold 的块不进对照，避免「未判定当不相关」的偏
                row = con.execute(
                    "SELECT kind, weight FROM content_block WHERE id=?",
                    (bid,)).fetchone()
                it = con.execute(
                    "SELECT title FROM item WHERE uid=?", (uid,)).fetchone()
                items.append({
                    "block_id": bid,
                    "item_uid": uid,
                    "title": (it["title"] if it else "") or "",
                    "kind": (row["kind"] if row else "") or "",
                    "weight": (row["weight"] if row else None),
                    "text": text or "",     # 全文，不截 400 —— 这是 :15 的核心修正
                    "g": int(g),
                })
            stats["gold_missing"] += miss
            if len(items) < 3:
                stats["too_small"] += 1
                continue
            gains = [x["g"] for x in items]
            if not (any(g >= 2 for g in gains) and any(g < 2 for g in gains)):
                stats["no_mix"] += 1
                continue
            out.append({"q": q, "items": items, "gold_missing": miss})
            stats["kept"] += 1
            stats["blocks"] += len(items)
            if n % 100 == 0:
                print("    ...%d/%d  可用 %d  %.0fs" % (
                    n, len(queries), stats["kept"], time.time() - t0),
                    flush=True)
    finally:
        con.close()

    doc = {"meta": {"source": "hybrid", "pool_size": pool_size,
                    "judge_cache_entries": len(judge),
                    "built_sec": round(time.time() - t0, 1),
                    "baseline": "original = 真实检索排名（第一变体）",
                    "order": "collect_pool 第一变体检索排名（rag_core.hybrid, block 粒度, 无 mLateOn）",
                    "gold": "judge_cache md5(q|全文)，同一 LLM 判定",
                    "power": "n=55 时 detectable_delta≈0.034，不足以判 1.1pt"},
           "stats": stats, "queries": out}
    _write_json(pool_path("hybrid"), doc)
    print("\n  [hybrid] 建池完成：%d/%d 可用 · %d 块 · 无 gold 丢弃 %d · 无混合 %d · 过小 %d · %.0fs"
          % (stats["kept"], stats["queries"], stats["blocks"],
             stats["gold_missing"], stats["no_mix"], stats["too_small"],
             time.time() - t0))
    return doc


def _build_flywheel(pool_size: int = 10, seed: int = 20261112) -> dict:
    """池源 B：flywheel 全量候选 —— 用来回答「重排能力」而非「叠加检索的增益」。

    为什么需要第二个池源：hybrid 只剩 55 个可用 query，统计功效不够。
    而 flywheel 有 419 个「既有相关又有不相关」的 query，n 足够。

    ★ 代价（必须写进结论）：flywheel 是【判定日志】，行顺序 = 跨 4 天多次评估
      的追加顺序，不是检索顺序。所以这里用【确定性打乱】作为 original 基线，
      它是【无信息输入】。本池回答的是：
        「给足全文证据后，LLM 能否从无信息池里把相关块提到前面？
          PermSC / Setwise 是否比单次 list-wise 更稳？」
      【不回答】「接到当前检索上能涨几个点」——那是 hybrid 池的问题。

    去重：按 (q, block_id)，同一块被多次判过时取【最后一次】（ts 最大）的
    score，并把冲突数量报出来，不静默合并。
    全文：从 content_block 按 block_id 回查，解决 flywheel 写盘截到 400 字的问题。
    """
    import sqlite3
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB
    from bili_digest.tools import stats_test as st

    con = connect(DB)
    con.row_factory = sqlite3.Row
    groups, conflicts, dup = {}, 0, 0
    for line in FLYWHEEL.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        q, bid = r.get("q"), r.get("block_id")
        if not q or bid is None:
            continue
        g = groups.setdefault(q, {})
        if bid in g:
            dup += 1
            if g[bid]["g"] != r["score"]:
                conflicts += 1
            if r.get("ts", 0) >= g[bid]["ts"]:
                g[bid] = {"g": int(r["score"]), "ts": r.get("ts", 0),
                          "uid": r.get("item_uid")}
        else:
            g[bid] = {"g": int(r["score"]), "ts": r.get("ts", 0),
                      "uid": r.get("item_uid")}

    stats = {"queries": len(groups), "kept": 0, "no_mix": 0, "too_small": 0,
             "blocks": 0, "duplicates": dup, "score_conflicts": conflicts,
             "no_fulltext": 0}
    out, t0 = [], time.time()
    try:
        for q, blocks in groups.items():
            rng = random.Random(_md5(q) + ":%d" % seed)
            bids = list(blocks)
            rng.shuffle(bids)                  # 无信息基线：确定性乱序
            items = []
            for bid in bids[:pool_size]:
                row = con.execute(
                    "SELECT item_uid, kind, weight, text FROM content_block WHERE id=?",
                    (bid,)).fetchone()
                if row is None:
                    stats["no_fulltext"] += 1
                    continue                   # 块后来被删，只能用剩下的
                uid = row["item_uid"] or blocks[bid]["uid"]
                it = con.execute("SELECT title FROM item WHERE uid=?",
                                 (uid,)).fetchone()
                items.append({
                    "block_id": bid, "item_uid": uid,
                    "title": (it["title"] if it else "") or "",
                    "kind": row["kind"] or "", "weight": row["weight"],
                    "text": row["text"] or "", "g": blocks[bid]["g"],
                })
            if len(items) < 3:
                stats["too_small"] += 1
                continue
            gains = [x["g"] for x in items]
            if not (any(g >= 2 for g in gains) and any(g < 2 for g in gains)):
                stats["no_mix"] += 1        # 抽样后全是相关/全不相关 → 无信息
                continue
            out.append({"q": q, "items": items, "gold_missing": 0})
            stats["kept"] += 1
            stats["blocks"] += len(items)
    finally:
        con.close()

    doc = {"meta": {"source": "flywheel", "pool_size": pool_size,
                    "seed": seed, "built_sec": round(time.time() - t0, 1),
                    "baseline": "original = 确定性乱序（无信息输入）",
                    "order": "flywheel 判定日志按 (q,block_id) 去重后确定性打乱",
                    "gold": "flywheel.score（同一 LLM 判定，冲突取 ts 最大）",
                    # 与 report() 用同一功效常数；旧写死的 8.0 偏保守 0.96%。
                    "power": "n≈%d，detectable_delta≈%.4f（σ=0.088 估计）"
                             % (stats["kept"],
                                0.088 * math.sqrt(st.POWER_FACTOR /
                                                  max(stats["kept"], 1)))},
           "stats": stats, "queries": out}
    _write_json(pool_path("flywheel"), doc)
    print("\n  [flywheel] 建池完成：%d/%d 可用 · %d 块 · 重复 %d · 分数冲突 %d"
          " · 全文缺失 %d · 抽样后无混合 %d · 过小 %d · %.0fs"
          % (stats["kept"], stats["queries"], stats["blocks"], dup, conflicts,
             stats["no_fulltext"], stats["no_mix"], stats["too_small"],
             time.time() - t0))
    return doc


def build_pool(pool_size: int = 10, source: str = "both",
               seed: int = 20261112) -> dict:
    out = {}
    if source in ("hybrid", "both"):
        out["hybrid"] = _build_hybrid(pool_size)
    if source in ("flywheel", "both"):
        out["flywheel"] = _build_flywheel(pool_size, seed)
    return out


# ─────────────────────────────────────────────────────────────────────────────
# 阶段 2：可注入的带缓存 LLM
# ─────────────────────────────────────────────────────────────────────────────

class CachedLLM:
    """按 prompt 缓存；每次成功调用后落盘，429/超时有限重试。"""

    def __init__(self, dry: bool = False, retries: int = 3):
        self.dry = dry
        self.retries = retries
        self.d = {} if dry else _read_json(LLM_CACHE, {})
        self.calls = 0
        self.hits = 0
        self.fails = 0
        self._dirty = 0
        # run() 是 query 级并发；同一份缓存字典会被多个工作线程读写。
        # 只在【查表 / 回填 / 落盘】处持锁，网络调用绝不在锁内，否则并发退化成串行。
        self._lock = threading.Lock()

    def __call__(self, prompt: str) -> str:
        key = _md5(prompt)
        with self._lock:
            if key in self.d:
                self.hits += 1
                return self.d[key]
        if self.dry:
            # 确定性假 LLM：只验管线，绝不用于结论
            rng = random.Random(int(key[:8], 16))
            n = prompt.count("\n") - 8
            n = max(2, min(n, 20))
            if '{"best"' in prompt:
                return json.dumps({"best": rng.randint(1, n)})
            order = list(range(1, n + 1))
            rng.shuffle(order)
            return json.dumps({"order": order})

        raw = None
        for attempt in range(self.retries):
            try:
                from bili_digest.distill.extract import call_llm
                cand = call_llm(prompt, timeout=180)
                if not _valid_response(cand, prompt):
                    raise ValueError("响应不可用：%s" % str(cand)[:60])
                raw = cand
                break
            except Exception as e:
                self.fails += 1
                print("    [!] LLM %s（第 %d 次）：%s"
                      % (type(e).__name__, attempt + 1, str(e)[:70]), flush=True)
                if attempt + 1 < self.retries:
                    time.sleep(min(2 ** attempt * 3, 20))
        if raw is None:
            # 抛异常让 run() 跳过这条 query（不写结果），下次重跑会重试。
            # 绝不返回空串 —— 那会被 _parse_order/_parse_best 兜底成「不用重排」。
            raise RuntimeError("LLM 重试 %d 次仍无有效响应" % self.retries)
        with self._lock:
            self.calls += 1
            self.d[key] = raw
            self._dirty += 1
            need = self._dirty >= 25
        if need:
            self.flush()
        return raw

    def flush(self) -> None:
        with self._lock:
            if not self.dry and self._dirty:
                _write_json(LLM_CACHE, dict(self.d))
                self._dirty = 0


# ─────────────────────────────────────────────────────────────────────────────
# 阶段 3：跑对照
# ─────────────────────────────────────────────────────────────────────────────

def _hits(items: list) -> list:
    """构造 bestfit / heuristic_rerank 都吃得下的 hits，带 _idx 便于映射回下标"""
    return [{"title": x["title"][:60], "text": x["text"],
             "kind": x["kind"], "weight": x["weight"],
             "evidence": {"text": x["text"]}, "_idx": i}
            for i, x in enumerate(items)]


def _metrics(order: list, items: list, k: int) -> dict:
    from bili_digest.tools import eval_retrieval as ev
    gains = [items[i]["g"] for i in order]
    return {"ndcg": ev.ndcg(gains, k), "cp": ev.context_precision(gains, k),
            "order": order}


def rank_orders(q: str, items: list, llm, chars: int,
                k_perm: int, group: int, use: tuple) -> tuple:
    """返回 (orders, aux)；orders[method] = 原下标顺序，aux 放 τ 等附加读数"""
    from bili_digest.retrieve import rag_core as rc
    from bili_digest.tools import bestfit as bf
    hits, n = _hits(items), len(items)
    orders, aux = {}, {}
    if "original" in use:
        orders["original"] = list(range(n))
    if "oracle" in use:
        orders["oracle"] = sorted(range(n), key=lambda i: (-items[i]["g"], i))
    if "heuristic" in use:
        hs = [dict(h) for h in hits]
        rc.heuristic_rerank(hs, q)
        orders["heuristic"] = [h["_idx"] for h in hs]
    if "single" in use:
        orders["single"] = bf.rank_single(q, hits, llm=llm, chars=chars)
    if "permsc" in use:
        o, tau, taus, _rs = bf.rank_permsc(q, hits, k=k_perm, llm=llm, chars=chars)
        orders["permsc"] = o
        aux["tau_mean"] = tau
        aux["taus"] = taus
    if "setwise" in use:
        orders["setwise"] = bf.rank_setwise(q, hits, group=group, llm=llm, chars=chars)
    return orders, aux


def run(limit: int, chars: int, k: int, k_perm: int, group: int,
        dry: bool, use: tuple, seed: int, source: str = "flywheel",
        workers: int = 4) -> dict:
    doc = _read_json(pool_path(source), None)
    if not doc:
        raise RuntimeError("没有池文件，先跑 --build")
    queries = doc["queries"]
    rng = random.Random(seed)
    # 打乱【查询顺序】而不是池顺序：池顺序必须保持真实检索排名
    idxs = list(range(len(queries)))
    rng.shuffle(idxs)
    if limit > 0:
        idxs = idxs[:limit]

    results = {} if dry else _read_json(result_path(source), {})
    if not dry:
        # 断点续跑：已算完的 query 在提交前就排除，工作线程不必碰 results
        before = len(idxs)
        idxs = [qi for qi in idxs if queries[qi]["q"] not in results]
        if before != len(idxs):
            print("  跳过已完成 %d 条" % (before - len(idxs)), flush=True)
    print("  池源 %s · %d query · 基线：%s · 本次 %d · 并发 %d · 方法 %s%s"
          % (source, len(queries), doc["meta"]["baseline"], len(idxs),
             workers, ",".join(use),
             "  [DRY RUN 结果不可用于结论]" if dry else ""), flush=True)

    llm = CachedLLM(dry=dry)
    t0 = time.time()
    done = 0

    def one(qi: int):
        row = queries[qi]
        q = row["q"]
        items = row["items"]
        orders, aux = rank_orders(q, items, llm, chars, k_perm, group, use)
        rec = {"n": len(items), "gold_missing": row["gold_missing"],
               "m": {m: _metrics(o, items, k) for m, o in orders.items()},
               "aux": aux}
        return q, rec

    try:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(one, qi) for qi in idxs]
            for pos, fut in enumerate(as_completed(futs), 1):
                try:
                    q, rec = fut.result()
                except Exception as e:
                    print("    [!] 某条 query 失败（不中断）：%s %s"
                          % (type(e).__name__, str(e)[:70]), flush=True)
                    continue
                if not dry:
                    results[q] = rec
                    _write_json(result_path(source), results)  # 每条即落盘
                done += 1
                if pos % 10 == 0 or pos == 1:
                    print("    ...%d/%d  LLM 新调用 %d 命中缓存 %d 失败 %d  %.0fs"
                          % (pos, len(idxs), llm.calls, llm.hits, llm.fails,
                             time.time() - t0), flush=True)
    finally:
        llm.flush()
    print("\n  跑完 %d 条 · 新调用 %d · 缓存命中 %d · 失败 %d · %.0fs"
          % (done, llm.calls, llm.hits, llm.fails, time.time() - t0))
    return results


# ─────────────────────────────────────────────────────────────────────────────
# 阶段 4：配对统计
# ─────────────────────────────────────────────────────────────────────────────

def report(k: int, source: str = "flywheel") -> None:
    from bili_digest.tools import stats_test as st
    results = _read_json(result_path(source), {})
    if not results:
        print("  没有结果，先跑 --run")
        return
    keys = sorted(results)
    print("\n  配对统计：n=%d query（同一批候选、同一份 gold）" % len(keys))
    pool = _read_json(pool_path(source), {})
    print("  池源 = %s · 基线 = %s"
          % (source, pool.get("meta", {}).get("baseline", "?")))
    # 独立功效估算：用项目已测的 σ(D)=0.0878，而不是用本次 Δ 的 σ 自证
    fixed = st.detectable_delta(len(keys), 0.0878, power_factor=st.POWER_FACTOR)
    print("  独立功效：σ=0.0878（AGENTS-PLAN 已测）→ 本 n 可检测下限 %.4f；"
          "1.1pt 需 n≥%d" % (fixed, st.min_queries_needed(
              0.0878, 0.011, power_factor=st.POWER_FACTOR)))
    print("  ⚠ 若效应量级小于 %.4f，本样本【没有分辨力】，不得据此下结论。\n"
          % fixed)

    for metric in ("ndcg", "cp"):
        cases = []
        for m in ("heuristic", "single", "permsc", "setwise"):
            if m not in results[keys[0]]["m"]:
                continue
            deltas = [r["m"][m][metric] - r["m"]["original"][metric]
                      for r in results.values() if m in r["m"]]
            sigma = statistics.pstdev(deltas) if len(deltas) > 1 else 0.0
            cases.append(("%s Δ%s@%d" % (m, metric.upper(), k), deltas, sigma))
        print("  ── %s ──" % metric.upper())
        out = st.report_many(cases)
        for r in out["rows"]:
            ci, w = r["ci"], r["wilcoxon"]
            ci_ok = ci["lo"] > 0 or ci["hi"] < 0
            power_ok = abs(ci["mean"]) >= fixed
            if r["reject"] and ci_ok and power_ok:
                flag = "显著"
            elif r["reject"]:
                flag = "未证实（CI 跨 0 或低于分辨力）"
            else:
                flag = "未证实"
            print("    %-22s 均值 %+.4f  CI[%+.4f,%+.4f]  p=%.4f  p_adj=%.4f  %s"
                  % (r["label"], ci["mean"], ci["lo"], ci["hi"],
                     w["p"], r["p_adj"], flag))
        print("    BH: 未校正显著 %d / 校正后显著 %d\n"
              % (out["n_sig_raw"], out["n_sig_adj"]))

    # ── 方法间配对：B 阶段真正要回答的两组问题 ──
    # 「比原顺序好」几乎是显然的（原顺序在 flywheel 源是无信息乱序），
    # 有信息量的是「LLM 是否优于手写规则」「PermSC/Setwise 是否优于单次」。
    pairs = (("single", "heuristic", "single vs heuristic（LLM vs 手写规则）"),
             ("permsc", "single", "permsc vs single（多排列聚合是否有增益）"),
             ("setwise", "single", "setwise vs single（局部选择是否有增益）"),
             ("setwise", "heuristic", "setwise vs heuristic"))
    cases = []
    have = results[keys[0]]["m"]
    for x, y, label in pairs:
        if x not in have or y not in have:
            continue
        deltas = [r["m"][x]["ndcg"] - r["m"][y]["ndcg"]
                  for r in results.values() if x in r["m"] and y in r["m"]]
        if len(deltas) < 2:
            continue
        cases.append((label, deltas, statistics.pstdev(deltas)))
    if cases:
        print("\n  ── 方法间配对（ΔnDCG@%d，正值 = 前者更好）──" % k)
        rows = []
        for label, deltas, _sigma in cases:
            w = st.wilcoxon_signed_rank(deltas)
            ci = st.bootstrap_ci(deltas)
            rows.append((label, w, ci))
        bh = st.benjamini_hochberg([r[1]["p"] for r in rows])
        for (label, w, ci), pa, rej in zip(rows, bh["p_adj"], bh["reject"]):
            ci_ok = ci["lo"] > 0 or ci["hi"] < 0          # bootstrap 与主检验一致
            power_ok = abs(ci["mean"]) >= fixed            # 过独立可检测下限
            # ★ 三道门全过才叫显著。实测踩过这个坑：n=120 时 single−heuristic
            #   Wilcoxon p=0.0122（BH 后仍 <0.05），但 CI 跨 0、且 |均值| 低于
            #   该 n 的可检测下限 —— 只看 p_adj 会把它误报成「显著」。
            if rej and ci_ok and power_ok:
                verdict = "显著"
            elif rej and not (ci_ok and power_ok):
                verdict = "未证实（CI 跨 0 或低于分辨力）"
            else:
                verdict = "未证实"
            print("    %-44s 均值 %+.4f  CI[%+.4f,%+.4f]  p=%.4f  p_adj=%.4f  %s"
                  % (label, ci["mean"], ci["lo"], ci["hi"], w["p"], pa, verdict))
        print("    BH 原始显著 %d / 校正后 p_adj<0.05 %d；"
              "最终判读还要过「CI 不跨 0」+「|均值|≥%.4f」两道门"
              % (sum(1 for r in rows if r[1]["p"] <= 0.05), bh["k"], fixed))

    taus = [r["aux"]["tau_mean"] for r in results.values()
            if r.get("aux") and "tau_mean" in r["aux"]]
    if taus:
        print("  PermSC 置换一致性 Kendall τ：均值 %.4f  中位 %.4f（n=%d，无需 gold）"
              % (sum(taus) / len(taus), statistics.median(taus), len(taus)))
        print("  τ 低 = 单次 list-wise 受输入顺序影响大；这正是 PermSC 要修的东西。")

    # 天花板与可检测下限
    base = statistics.mean(r["m"]["original"]["ndcg"] for r in results.values())
    orc = statistics.mean(r["m"]["oracle"]["ndcg"] for r in results.values()) \
        if "oracle" in results[keys[0]]["m"] else float("nan")
    print("\n  nDCG@%d  original %.4f · oracle %.4f（可提升空间 %.4f）"
          % (k, base, orc, orc - base))
    if orc - base > 1e-9:
        for m in ("heuristic", "single", "permsc", "setwise"):
            if m not in have:
                continue
            gain = statistics.mean(
                r["m"][m]["ndcg"] - r["m"]["original"]["ndcg"]
                for r in results.values() if m in r["m"])
            print("    天花板达成率 %-9s %5.1f%%  （Δ=%.4f / %.4f）"
                  % (m, 100 * gain / (orc - base), gain, orc - base))
    print("  ★ 判读纪律（AGENTS-PLAN.md）：小于 1.1pt 的改动一律按未证实处理；")
    print("    且 gold 与本重排同源 LLM，结论只可解读为「对齐下游 LLM 偏好」。")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--build", action="store_true", help="重建检索池（不调 LLM）")
    ap.add_argument("--run", action="store_true", help="跑对照")
    ap.add_argument("--report", action="store_true", help="只读结果报统计")
    ap.add_argument("--dry-run", action="store_true", help="假 LLM 验管线")
    ap.add_argument("--source", default="flywheel",
                    choices=("flywheel", "hybrid", "both"),
                    help="池源：flywheel=无信息乱序（n 足）/ hybrid=真实检索排名（n 少）")
    ap.add_argument("--limit", type=int, default=0, help="本次最多跑几个 query（0=全部）")
    ap.add_argument("--pool", type=int, default=10, help="每池最多几条候选")
    ap.add_argument("--chars", type=int, default=700, help="每条证据给 LLM 的字数")
    ap.add_argument("--k", type=int, default=10, help="指标 @k")
    ap.add_argument("--perms", type=int, default=3, help="PermSC 排列数")
    ap.add_argument("--group", type=int, default=3, help="Setwise 窗口大小")
    ap.add_argument("--seed", type=int, default=20261112)
    ap.add_argument("--workers", type=int, default=4,
                    help="query 级并发数（LLM 服务限流时调小）")
    ap.add_argument("--methods", default=",".join(METHODS))
    a = ap.parse_args()
    if not (a.build or a.run or a.report or a.dry_run):
        ap.print_help()
        return 0
    if a.build:
        build_pool(a.pool, "both" if a.source == "both" else a.source, a.seed)
    use = tuple(x.strip() for x in a.methods.split(",") if x.strip())
    src = a.source if a.source != "both" else "flywheel"
    if a.run or a.dry_run:
        r = run(a.limit if not a.dry_run else min(a.limit or 5, 5),
                a.chars, a.k, a.perms, a.group, a.dry_run, use, a.seed, src,
                a.workers if not a.dry_run else 1)
        if a.dry_run:
            print("\n  [DRY RUN] 抽样一条结果形状（数字无意义）：")
            q = next(iter(r), None)
            if q is None:
                # dry-run 不落盘，单独打一条形状给调用方看
                doc = _read_json(pool_path(src), {})
                row = doc["queries"][0]
                llm = CachedLLM(dry=True)
                orders, aux = rank_orders(row["q"], row["items"], llm,
                                          a.chars, a.perms, a.group, use)
                print("    q=%r  n=%d  methods=%s  tau=%s"
                      % (row["q"][:36], len(row["items"]), sorted(orders),
                         aux.get("tau_mean")))
    if a.report:
        for s in (("flywheel", "hybrid") if a.source == "both" else (src,)):
            print("\n  ===== 池源 %s =====" % s)
            report(a.k, s)
    return 0


if __name__ == "__main__":
    sys.exit(main())
