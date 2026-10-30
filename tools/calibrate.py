#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把「首条语义贴近度」标定成 P(库里确实有相关内容)

为什么需要：分区检索用 min_sim 判断「这个分区有没有相关内容」，而实测
「有内容」与「无内容」两组的第一名相似度【重叠】（0.636~0.846 vs
0.517~0.756），没有任何阈值能完全分开。此前的处置是「不改阈值，只当
它是粗筛」。

而 Know Before You Fetch（arXiv 2606.29959）给的思路更对：**原始信号
排序可以不错，但概率质量很差（ECE 0.275~0.711），而逻辑回归标定之后
ECE 降到 0.009~0.062、AUROC 基本不变**。也就是说：别拿原始相似度直接
比阈值，而要先把它标定成「概率」，再在概率上决策。

本文件做同一件事：拟合 p = σ(α·s + β)，s 是首条贴近度，标签是
「该查询在库里确有相关内容」。

标签怎么来（这是本实现的边界）：
    项目现在没有足够的人工相关性标注（pick 只有个位数）。所以用【构造
    样本】拟合：正样本用库内条目的真实文本当查询（该命中任何相关内容），
    负样本用与库无关的话题。构造样本的分布不等于真实查询分布 ——
    因此这里产出的是「可用的初始标定」，而不是「已验证的部署阈值」。
    等 pick 攒够（门槛 5 条，见 kb.py 的提示），应改用真实标注重拟合。

用法：
    python calibrate.py            # 拟合并报告 ECE / AUROC 对比
    python calibrate.py --apply    # 把参数写进 partitions.json（谨慎）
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


import argparse
import json
import math
import sys
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent

from core_schema import connect          # noqa: E402
from paths import DB                     # noqa: E402

# 与库无关的话题（负样本）。刻意覆盖多个领域，避免「全部偏技术」这类偏差。
NEGATIVE_QUERIES = [
    "量子纠缠退相干时间的测量方法", "塞尔维亚语名词变格表", "火山岩薄片偏光鉴定",
    "宋朝盐铁专营制度的演变", "北极燕鸥的迁徙路线", "罗马混凝土的火山灰配方",
    "鸟类羽毛的微观结构", "敦煌壁画颜料成分分析", "亚马逊雨林冠层物种调查",
    "古埃及象形文字破译史", "深海热液喷口的化能合成", "日语敬语的二重敬语规范",
]

POSITIVE_QUERIES_MIN = 12      # 至少取这么多条库内查询


def score_query(con, vi, model, q: str) -> float:
    import numpy as np
    import rag_core as rc
    v = np.array(list(model.query_embed([q]))[0], dtype=np.float32)
    v = v / (np.linalg.norm(v) + 1e-9)
    r = vi.search(v, 1, with_dist=True)
    return 1.0 - float(r[0][1]) if r else 0.0


def collect_samples(con, vi, model):
    """返回 (pos, neg)

    ★ 正样本不能用「条目标题查它自己」—— 实测那样贴近度直接到 1.000、
      AUROC 虚高到 0.979，根本没有标定空间，ECE 反而「没改善」。
      论文里的正样本是真实查询，有难有易；所以要造接近真实难度的：
        ① 用条目的要点/主题词（不是完整标题）—— 真实用户不会背标题
        ② 用摘要里抽的一段话 —— 语义对得上但字面不同
    """
    import random
    q = con.execute
    rnd = random.Random(11)

    items = q("""SELECT i.uid, i.title FROM item i
        WHERE EXISTS(SELECT 1 FROM content_block cb WHERE cb.item_uid=i.uid
            AND cb.kind IN ('subtitle','subtitle_seg','danmaku','comment'))""").fetchall()
    rnd.shuffle(items)

    pos, used = [], 0
    for r in items:
        if used >= 40:
            break
        # ① 主题词（库里 derive 出的 topics）—— 只有标签没有完整表述
        tp = q("""SELECT content FROM derived WHERE item_uid=? AND kind='topics'
            LIMIT 1""", (r["uid"],)).fetchone()
        # ② 摘要的一段（去掉开头的「这是一段…」套话）
        sm = q("""SELECT content FROM derived WHERE item_uid=? AND kind='summary'
            LIMIT 1""", (r["uid"],)).fetchone()
        cands = []
        if tp and tp["content"]:
            try:
                t = json.loads(tp["content"])
                if isinstance(t, list) and len(t) >= 2:
                    cands.append(" ".join(str(x) for x in t[:3]))
            except Exception:
                pass
        if sm and sm["content"]:
            txt = str(sm["content"])
            try:
                txt = json.loads(txt)
            except Exception:
                pass
            txt = str(txt)
            if len(txt) >= 24:
                cands.append(txt[8:48])
        if not cands:
            continue
        qy = rnd.choice(cands)
        if len(qy.strip()) < 4:
            continue
        pos.append((score_query(con, vi, model, qy), 1))
        used += 1
    neg = [(score_query(con, vi, model, t), 0) for t in NEGATIVE_QUERIES]
    return pos, neg


def fit_logistic(samples, iters: int = 400, lr: float = 0.5):
    """一维逻辑回归（梯度下降）—— 特征只有首条贴近度

    不引 sklearn：一维参数用几十行就够，与项目的轻依赖取向一致。
    """
    a, b = 0.0, 0.0
    n = len(samples)
    for _ in range(iters):
        ga = gb = 0.0
        for s, y in samples:
            p = 1.0 / (1.0 + math.exp(-(a * s + b)))
            ga += (p - y) * s
            gb += (p - y)
        a -= lr * ga / n
        b -= lr * gb / n
    return a, b


def predict(a, b, s: float) -> float:
    return 1.0 / (1.0 + math.exp(-(a * s + b)))


def ece(pairs, bins: int = 8) -> float:
    """Expected Calibration Error —— 论文里用来量化「概率质量」的指标"""
    buckets = [[] for _ in range(bins)]
    for p, y in pairs:
        buckets[min(int(p * bins), bins - 1)].append((p, y))
    e = 0.0
    n = len(pairs) or 1
    for bk in buckets:
        if not bk:
            continue
        avg_p = sum(x[0] for x in bk) / len(bk)
        avg_y = sum(x[1] for x in bk) / len(bk)
        e += len(bk) / n * abs(avg_p - avg_y)
    return e


def auroc(pairs) -> float:
    """排序质量（标定不该损害它）"""
    pos = [p for p, y in pairs if y == 1]
    neg = [p for p, y in pairs if y == 0]
    if not pos or not neg:
        return float("nan")
    win = sum(1 for a in pos for b in neg if a > b) + \
        0.5 * sum(1 for a in pos for b in neg if a == b)
    return win / (len(pos) * len(neg))


def main() -> int:
    ap = argparse.ArgumentParser(description="标定「库里有没有」的概率")
    ap.add_argument("--apply", action="store_true", help="把参数写进 partitions.json")
    a = ap.parse_args()

    import rag_core as rc
    from paths import VEC
    con = connect(DB)
    con.row_factory = __import__("sqlite3").Row
    vi = rc.VectorIndex(str(VEC))
    model = rc.deps()["model"]

    pos, neg = collect_samples(con, vi, model)
    samples = pos + neg
    print(f"  构造样本：正 {len(pos)} · 负 {len(neg)}")
    ps = [s for s, _ in pos]
    ns = [s for s, _ in neg]
    print(f"    正样本贴近度 {min(ps):.3f}~{max(ps):.3f}")
    print(f"    负样本贴近度 {min(ns):.3f}~{max(ns):.3f}")

    alpha, beta = fit_logistic(samples)
    print(f"\n  拟合 p = σ({alpha:.3f}·s + {beta:.3f})")

    raw_pairs = [(s, y) for s, y in samples]
    cal_pairs = [(predict(alpha, beta, s), y) for s, y in samples]
    print(f"\n  概率质量：")
    print(f"    原始相似度 ECE {ece(raw_pairs):.3f} · AUROC {auroc(raw_pairs):.3f}")
    print(f"    标定后     ECE {ece(cal_pairs):.3f} · AUROC {auroc(cal_pairs):.3f}")

    # 用标定后的概率给出可读的判断线
    print(f"\n  标定后的解释（p = 库里确有相关的概率）：")
    for s in (0.55, 0.65, 0.72, 0.80, 0.85):
        print(f"    贴近度 {s:.2f} → p = {predict(alpha, beta, s):.2f}")

    if a.apply:
        pp = HERE / "partitions.json"
        cfg = json.loads(pp.read_text(encoding="utf-8")) if pp.exists() else {}
        cfg["calibration"] = {"alpha": round(alpha, 6), "beta": round(beta, 6),
                             "note": "由 calibrate.py 拟合（构造样本，非人工标注）"}
        pp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n  ✓ 已写入 {pp.name} 的 calibration 段")
    else:
        print("\n  （加 --apply 才会写入配置）")
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
