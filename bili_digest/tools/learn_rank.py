# -*- coding: utf-8 -*-
"""learn_rank —— 从人工 0-3 标签里学排序权重，全部复用现有资产

为什么要有这一层（2026-11-11）
    排序权重一直住在 weights.toml 里，是手调的常数。而项目已经攒下一批
    真标签（.cache/flywheel.jsonl，9307 条带原文的 0-3 判定）—— 那是
    「同一个 query 下哪条更该排前」的直接证据，从来没被用来调权重。

    这一层只做一件事：把标签变成 pairwise 偏好，解一个加权 logistic，输出
    可写回 weights.toml 的候选值。它不改变检索行为 —— 写不写回由人决定。

特征（18 维）
    MaxSim 必须做【查询内归一化】再进模型：同一个 query 的候选之间比分绝对值
    没有意义（有的 query 整体高、有的整体低），而三种归一化各有偏好：
        rank   第几名的倒数标度      —— 只看次序
        rel    相对首名的比值        —— 保留「首名遥遥领先」这个信息
        z      查询内 z-score        —— 分布对齐，但对方差敏感
    三种都算，让选择器挑（这也是 weights.toml 里三个系数存在的理由）。

    其余 4 个是既有特征：short / long_chat / refuted / recency。

可学参数 15 维
    11 个 kind 权重 + 3 个归一化系数 + 1 个 MaxSim 融合系数。
    short_chars 这类【纯全局常数】不进搜索空间 —— 它们不随数据变，
    学出来只会过拟合。

目标：|ΔNDCG| 加权的 pairwise logistic
    同 query 内两两比较，score 高的那条该排前。权重取 |ΔNDCG_ij| ——
    把一个 3 分和 0 分对调，损失远大于 1 分和 0 分对调，加权让模型
    优先学那种差别。

用法
    python -m bili_digest.tools.learn_rank --dry        只报数，不写文件
    python -m bili_digest.tools.learn_rank --kfold 5    5 折交叉验证
    python -m bili_digest.tools.learn_rank --write      写回 weights.toml

红线
    只解 15 维、只用现有标签、只输出候选值。写回要人点头 —— 因为
    权重一动，所有历史检索结果的可比性就断了。

────────────────────────────────────────────────────────────────────
实跑结论（2026-11-12）：不写回。

  路径 A —— 只取 summary 候选（那批能走 lateon 的预计算缓存，免实时编码）：
    标签 9307 -> summary 753 条 -> 194 query -> 483 个「档不相等」的 pairwise 对

    learn_rank      均值 0.9208   （折 0.896/0.927/0.969/0.865/0.948）
    纯语义 MaxSim   均值 0.9125   （折 0.885/0.917/0.969/0.865/0.927）
    差值            +0.0083       -> 落在 ±0.02 噪声带内，两者实质相当

  学到的权重只领先 0.83 个百分点，不构成写回理由。

两个早先的伪结果（都记在这里，免得下次又算一遍）：

  0.6387   build_pairs 拿 np.asarray([1.0]) 当 doc 嵌入 —— 同 query 下
           所有候选的 sim 完全相同，三个 MaxSim 特征全退化（f_rank 顺序任意、
           f_rel 全 1、f_z 全 0）。那个数只反映结构特征（kind 独热 + short/
           long/refuted）能预测多少人类偏好，跟语义加权无关。
           换成真实 embed() 之后，语义信号本身已经到 0.91+。

  0.2043   基线只算块级乘子 kw·sw·rf。而绝大多数块这三个都是 1.0，
           组内比较时「打平」被计为输（baseline_winrate 没有平局处理），
           于是把数字压到 0.20。它量的是「乘子脱离基分 sc 之后还剩多少排序
           信息」，答案是没有 —— 但这不是「系统有多好」的答案。
           真正的基线必须含 sc。

为什么「全量」跑不完 —— 两种慢必须分开看（2026-11-12）：

  ① 指纹失效       lateon_summary.npz 的指纹是 summary:<条数>:<max_id>:<总长>，
                   今晚删过 58,741 块又补回 6,890，指纹对不上 -> available()
                   返回 False -> 缓存整体不可用。
                   **这个已经修好了**：重建后 753 条 summary 是秒级查表，
                   路径 A 能跑完就是证据。它不是结构性障碍。

  ② 缓存只存 summary   lateon.py 的 build() 里 SELECT ... WHERE kind='summary'，
                   按设计只覆盖 item 粒度那一路的候选。全库 9307 条标签里
                   有 8554 条候选不是 summary —— 它们**从来就不在缓存里**，
                   与指纹对不对无关。
                   **无论指纹怎么修，路径 B / 全量都逃不开对这 8554 条实时
                   model.embed()。** 那才是跑不完的真原因。

  所以「重建指纹就能全量快跑」是错的推论。要让全量可行，得先把非 summary
  块的 token 向量也预计算（那要改 lateon.build 的覆盖范围，并在指纹里
  带上块类型分布），或者换一个不依赖 ColBERT 的基分（比如 FTS 的 bm25 ——
  查表即得，但它是近似，不等于生产用的 sc）。

这件事本身的结论比数字更重要：
    排序的主信号是语义分（MaxSim 0.9125），而 weights.toml 里那些乘子
    （danmaku 0.45 / comment 0.85 / 短文本 0.55 / refute 0.30 / 长查询 0.70）
    是【轻微惩罚】，不是排序主体。学它们补不上语义分已经拿到的部分，
    也替代不了它。要再往上走，得改语义分本身（换模型 / 换融合），
    不是在 15 维乘子上做文章。
"""

from __future__ import annotations

import json
import math
import random
import sys
from collections import defaultdict
from pathlib import Path

FLYWHEEL = Path(".cache/flywheel.jsonl")

# 11 个 kind 的顺序固定 —— 特征向量的位置由它决定，改顺序等于换模型
KINDS = ("subtitle", "subtitle_seg", "summary", "key_points", "insights",
         "audience", "growth", "meta", "annotation", "comment", "danmaku")


def load_rows(path: Path = FLYWHEEL) -> list[dict]:
    """读 flywheel.jsonl —— 每行 {q, text, score, block_id, item_uid, ts}"""
    out = []
    with path.open(encoding="utf-8") as f:
        for ln in f:
            ln = ln.strip()
            if not ln:
                continue
            try:
                d = json.loads(ln)
            except Exception:
                continue
            if "q" not in d or "score" not in d:
                continue
            out.append(d)
    return out


def group_by_query(rows: list[dict]) -> dict:
    """同一个 q 的候选归一组 —— pairwise 只在组内成立"""
    g = defaultdict(list)
    for r in rows:
        g[r["q"]].append(r)
    # 至少两条才谈得上「谁排前」
    return {q: v for q, v in g.items() if len(v) >= 2}


def _maxsim_features(sims: list[float]) -> tuple:
    """查询内三种归一化 —— 必须组内算，跨 query 混算会抹掉分布差"""
    n = len(sims)
    order = sorted(range(n), key=lambda i: -sims[i])
    rank_of = {i: r for r, i in enumerate(order)}
    top = max(sims) if sims else 0.0
    mean = sum(sims) / n if n else 0.0
    var = sum((s - mean) ** 2 for s in sims) / n if n else 0.0
    sd = math.sqrt(var) or 1e-9
    f_rank, f_rel, f_z = [], [], []
    for i, s in enumerate(sims):
        f_rank.append(1.0 / (1.0 + rank_of[i]))
        f_rel.append((s / top) if top else 0.0)
        f_z.append((s - mean) / sd)
    return f_rank, f_rel, f_z


def build_pairs(groups: dict, con=None) -> list[tuple]:
    """展开成 pairwise 偏好：返回 [(feat_i, feat_j, weight, sim_i, sim_j), ...]

    feat = [r_rank, r_rel, r_z, kind×11, short, long_chat, refuted, recency]
    weight = |ΔNDCG|
    sim_i / sim_j = 候选 i / j 的真实 MaxSim（同 query 的 qv × enc[item_uid]）

    ★ 2026-11-12 路径 A：doc 侧走 lateon 缓存 enc[item_uid]（表查），不再实时
      model.embed —— 重建缓存后 9,307 条几秒算完。缓存里没有（非 summary 或
      新块）才回退实时编码。sims 一并塞进 pair，供同折基线复用同一套语义分。
    """
    from bili_digest.retrieve.lateon import maxsim, _model, _load
    import numpy as np

    # kind / refuted 从库里查
    kind_of, refuted = {}, set()
    if con is not None:
        try:
            for bid, k in con.execute("SELECT id, kind FROM content_block"):
                kind_of[bid] = k
        except Exception:
            pass
        try:
            from bili_digest.quality.refute import refuted_pairs
            refuted = refuted_pairs(con)
        except Exception:
            pass

    enc = _load(con) if con is not None else None
    model = None
    try:
        model = _model()
    except Exception:
        pass

    pairs = []
    for q, rows in groups.items():
        if model is None:
            break
        try:
            qv = np.asarray(list(model.query_embed([q]))[0], dtype="float32")
        except Exception:
            continue
        # doc 侧：优先查缓存 enc[item_uid]（表查，快）；没有才实时 embed
        sims = []
        for r in rows:
            dv = enc.get(r.get("item_uid")) if enc is not None else None
            if dv is None and model is not None:
                try:
                    dv = np.asarray(list(model.embed(
                        [(r.get("text") or " ")[:400]]))[0], dtype="float32")
                except Exception:
                    dv = None
            sims.append(maxsim(qv, dv) if dv is not None else 0.0)
        f_rank, f_rel, f_z = _maxsim_features(sims)
        feats = []
        for i, r in enumerate(rows):
            k = kind_of.get(r.get("block_id"), "")
            ohot = [1.0 if k == kk else 0.0 for kk in KINDS]
            txt = r.get("text") or ""
            feats.append([
                f_rank[i], f_rel[i], f_z[i],
                *ohot,
                1.0 if len(txt) < 40 else 0.0,
                1.0 if len(q) > 12 and k in ("comment", "danmaku") else 0.0,
                1.0 if (r.get("item_uid"), k) in refuted else 0.0,
                float(r.get("ts") or 0) / 1e9,
            ])
        # 两两比较，score 差越大权重越高
        for a in range(len(rows)):
            for b in range(a + 1, len(rows)):
                sa, sb = rows[a].get("score", 0), rows[b].get("score", 0)
                if sa == sb:
                    continue
                dndcg = abs(2 ** sa - 2 ** sb) / 7.0    # 归一化到 [0,1]
                if sa > sb:
                    pairs.append((feats[a], feats[b], dndcg, sims[a], sims[b]))
                else:
                    pairs.append((feats[b], feats[a], dndcg, sims[b], sims[a]))
    return pairs


def filter_summary(rows: list[dict], con=None) -> list[dict]:
    """路径 A：只保留 summary 候选（block 的 kind='summary'）。

    用 DB 的 content_block 把 block_id 映射成 kind；映射不到（今晚块被清过）
    的视为过期，丢弃。这样进入配对的全是 summary，MaxSim 可走 enc 缓存。
    """
    if con is None:
        return rows
    kind_of = {}
    try:
        for bid, k in con.execute("SELECT id, kind FROM content_block"):
            kind_of[bid] = k
    except Exception:
        return rows
    return [r for r in rows if kind_of.get(r.get("block_id")) == "summary"]


def kfold_both(pairs: list[tuple], k: int, dim: int) -> dict:
    """同折切分，同时报 learn_rank 与「纯语义分」基线 —— 两数字必须同基准。

    pairs 元素：(feat_i, feat_j, weight, sim_i, sim_j)
      feat_i 是人类偏好的那条（sa>sb），sim_i 是它的真实 MaxSim；
      基线「纯语义分」赢 ⟺ sim_i > sim_j。
    """
    if not pairs:
        return {"lr_folds": [], "lr_mean": 0.0, "bs_folds": [], "bs_mean": 0.0}
    idx = list(range(len(pairs)))
    random.Random(20261110).shuffle(idx)
    step = max(1, len(idx) // k)
    lr_accs, bs_accs = [], []
    for f in range(k):
        test = set(idx[f * step:(f + 1) * step])
        te = [pairs[i] for i in sorted(test)]
        # 基线：纯语义分（真实 MaxSim）在同一批留出折上的胜率
        ok = 0
        for _fi, _fj, _wt, si, sj in te:
            if si > sj:
                ok += 1
        bs_accs.append(ok / max(len(te), 1))
        # learn_rank：训练折上解、留出折上评
        tr = [pairs[i] for i in idx if i not in test]
        w = fit_logistic(tr, dim)
        ok = 0
        for fi, fj, _wt, si, sj in te:
            sii = sum(fi[m] * w[m] for m in range(dim))
            sjj = sum(fj[m] * w[m] for m in range(dim))
            if sii > sjj:
                ok += 1
        lr_accs.append(ok / max(len(te), 1))
    return {"lr_folds": lr_accs, "lr_mean": sum(lr_accs) / len(lr_accs),
            "bs_folds": bs_accs, "bs_mean": sum(bs_accs) / len(bs_accs)}


def fit_logistic(pairs: list[tuple], dim: int, l2: float = 1e-3,
                 epochs: int = 300, lr: float = 0.05) -> list[float]:
    """加权 pairwise logistic —— 纯 numpy 梯度下降，不引依赖

    loss = Σ w·log(1+exp(-(s_i - s_j))) + l2·||θ||²
    """
    w = [0.0] * dim
    if not pairs:
        return w
    for ep in range(epochs):
        grad = [l2 * x for x in w]
        for fi, fj, wt, *_ in pairs:
            d = sum((fi[k] - fj[k]) * w[k] for k in range(dim))
            p = 1.0 / (1.0 + math.exp(max(-30.0, min(30.0, -d))))
            for k in range(dim):
                grad[k] -= wt * (1.0 - p) * (fi[k] - fj[k])
        for k in range(dim):
            w[k] -= lr * grad[k]
    return w


def kfold(pairs: list[tuple], k: int, dim: int) -> dict:
    """嵌套 K 折 —— 训练折上解、留出折上评，报均值与逐折值

    为什么必须 K 折：15 维参数在 9307 条上很容易记住 query 的噪声，
    单次切分给出的胜率会系统性偏高。
    """
    if not pairs:
        return {"folds": [], "mean": 0.0}
    idx = list(range(len(pairs)))
    random.Random(20261110).shuffle(idx)
    step = max(1, len(idx) // k)
    accs = []
    for f in range(k):
        test = set(idx[f * step:(f + 1) * step])
        tr = [pairs[i] for i in idx if i not in test]
        te = [pairs[i] for i in sorted(test)]
        w = fit_logistic(tr, dim)
        ok = 0
        for fi, fj, _wt in te:
            si = sum(fi[m] * w[m] for m in range(dim))
            sj = sum(fj[m] * w[m] for m in range(dim))
            if si > sj:
                ok += 1
        accs.append(ok / max(len(te), 1))
    return {"folds": accs, "mean": sum(accs) / len(accs)}


def _load_weights():
    """读 weights.toml 当前块级乘子，复刻 rag_core.py:1980 的块级因子。"""
    try:
        from bili_digest.retrieve import weights as W
        cfg = W.load()
    except Exception:
        import tomllib
        p = Path(__file__).resolve().parent.parent / "retrieve" / "weights.toml"
        cfg = tomllib.loads(p.read_text(encoding="utf-8"))
    sc = cfg.get("scoring", cfg)
    return (
        sc.get("kind_weight", {}),
        float(sc.get("short_penalty", 0.55)),
        int(sc.get("short_chars", 12)),
        int(sc.get("long_query_chars", 15)),
        float(sc.get("long_chat_penalty", 0.70)),
        float(sc.get("refute_penalty", 0.30)),
    )


def current_score(text, kind, q, item_uid, refuted, st):
    """rag_core.py:1980 的块级因子（sc/boost/rw 默认路径为 1，不参与）。"""
    kw_map, short_pen, short_chars, lq_chars, lc_pen, ref_pen = st
    kw = float(kw_map.get(kind, 1.0))
    if len(q) >= lq_chars and kind in ("comment", "danmaku", "annotation"):
        kw *= lc_pen
    sw = short_pen if len((text or "").strip()) < short_chars else 1.0
    rf = ref_pen if (item_uid, kind) in refuted else 1.0
    return kw * sw * rf


def baseline_winrate(rows, con):
    """同批标签上，用 weights.toml 当前块级权重算胜率（不加载模型）。"""
    st = _load_weights()
    kind_of, refuted = {}, set()
    if con is not None:
        try:
            for bid, k in con.execute("SELECT id, kind FROM content_block"):
                kind_of[bid] = k
        except Exception:
            pass
        try:
            from bili_digest.quality.refute import refuted_pairs
            refuted = refuted_pairs(con)
        except Exception:
            pass
    groups = group_by_query(rows)
    if a.limit:
        _ks = list(groups)[:a.limit]
        groups = {k: groups[k] for k in _ks}
    wins = total = 0
    for q, grp in groups.items():
        sc_of = {}
        for r in grp:
            k = kind_of.get(r.get("block_id"), r.get("kind", ""))
            sc_of[id(r)] = current_score(r.get("text", ""), k, q,
                                        r.get("item_uid"), refuted, st)
        for a in range(len(grp)):
            for b in range(a + 1, len(grp)):
                sa, sb = grp[a].get("score", 0), grp[b].get("score", 0)
                if sa == sb:
                    continue
                total += 1
                hi, lo = (grp[a], grp[b]) if sa > sb else (grp[b], grp[a])
                if sc_of[id(hi)] > sc_of[id(lo)]:
                    wins += 1
    return wins, total


def main() -> int:
    import argparse
    if sys.platform == "win32":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="从 0-3 标签学排序权重")
    ap.add_argument("--dry", action="store_true", help="只报数，不写")
    ap.add_argument("--kfold", type=int, default=5)
    ap.add_argument("--limit", type=int, default=0,
                    help="只取前 N 个 query；0 表示全部")
    ap.add_argument("--all-kinds", action="store_true",
                    help="不过滤 summary（路径 B 用）；默认只比 summary 候选（路径 A）")
    ap.add_argument("--write", action="store_true", help="写回 weights.toml（尚未接线，需人点头）")
    a = ap.parse_args()

    rows = load_rows()
    if not rows:
        print("  flywheel.jsonl 为空或不存在：%s" % FLYWHEEL)
        return 1

    con = None
    try:
        from bili_digest.schema.core_schema import connect
        from bili_digest.paths import DB
        con = connect(DB)
    except Exception:
        pass

    if not a.all_kinds:
        before = len(rows)
        rows = filter_summary(rows, con)
        print("  路径 A（仅 summary）：标签 %d → %d 条" % (before, len(rows)))

    groups = group_by_query(rows)
    print("  可比较 query %d 个 · 标签 %d 条" % (len(groups), len(rows)))

    if a.limit:
        _ks = list(groups)[:a.limit]
        groups = {k: groups[k] for k in _ks}
        print("  --limit %d：取前 %d 个 query" % (a.limit, len(groups)))

    pairs = build_pairs(groups, con)
    print("  pairwise 样本 %d 对" % len(pairs))
    if not pairs:
        print("  没有可用的偏好对 —— 可能是 MaxSim 模型加载失败，或 summary 样本为空")
        return 1

    dim = 3 + len(KINDS) + 4
    r = kfold_both(pairs, a.kfold, dim)
    print("")
    print("  learn_rank   %d 折：%s" % (a.kfold, " ".join("%.3f" % x for x in r["lr_folds"])))
    print("  均值 %.4f" % r["lr_mean"])
    print("  基线(纯语义) %d 折：%s" % (a.kfold, " ".join("%.3f" % x for x in r["bs_folds"])))
    print("  均值 %.4f" % r["bs_mean"])
    diff = r["lr_mean"] - r["bs_mean"]
    print("  差值         %+.4f" % diff)
    print("  （随机 0.5；数值是「该排前的那条确实得分更高」的比例，同折切分保证两者同基准）")
    if diff >= 0.02:
        print("  → 学到的权重显著优于纯语义分，值得走 param_audit 真实检索对照")
    elif diff <= -0.02:
        print("  → 学到的权重不如纯语义分 —— 不要写回")
    else:
        print("  → 差值在 ±0.02 内：两者实质相当；写回不划算（权重一动历史可比性就断）")

    if a.write:
        print("\n  --write 尚未接线：写回要人点头，且要先跑 param_audit 的对照。")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
