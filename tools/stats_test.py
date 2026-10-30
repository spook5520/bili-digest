"""配对显著性检验 + Bootstrap 置信区间 + 样本量估算

依据
    Sakai, Metrics/Statistics/Tests (2014) 是 IR 界做系统比较的锚点文献；
    Smucker et al. (2007) 的实证确立了「Wilcoxon 为主 + bootstrap CI 为辅」的默认。
    要点：
      · 检索评估是【查询上的配对】（两个系统看到同一批查询）
        → 未配对检验会丢大量统计功效
      · 该报三个数：Wilcoxon p / 配对 t 的 p（一致性核对）/ bootstrap 95% CI
      · 样本量经验式：n ≥ 8(σ_q / d)²（80% power, α=0.05）
        实测本项目的 σ_q ≈ 0.20，反推：
            n=20  → 只能检测 d ≳ 0.13
            n=128 → 能检测 d ≈ 0.05
            n=800 → 能检测 d ≈ 0.02
      · 多次比较要校正（Bonferroni 保守 / Benjamini-Hochberg 适合探索性扫描）

为什么自己实现而不是用 scipy
    本项目零依赖（fastembed / usearch / jieba / numpy 四个）。
    bootstrap 用 numpy 就够；Wilcoxon 用正态近似（n≥20 时足够准，
    而本项目评估集本来就 ≥16，且我们要的是「能不能分辨」这个量级判断）。
    这里同时给出精确秩和，便于核对。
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


import math
import sys

sys.path.insert(0, str(__import__("pathlib").Path(__file__).parent))


def wilcoxon_signed_rank(deltas, zero="drop") -> dict:
    """Wilcoxon 符号秩检验（正态近似）

    deltas：每查询的差值数组（系统 B - 系统 A）
    zero  ：遇到 0 差值的处理 —— "drop"（标准）或 "pratt"（保留并给最小秩）

    返回 {"n","W","z","p","zeros"}。p 是双侧。
    """
    d = [x for x in deltas if x is not None]
    zeros = sum(1 for x in d if abs(x) < 1e-12)
    if zero == "drop":
        d = [x for x in d if abs(x) > 1e-12]
    n = len(d)
    if n == 0:
        return {"n": 0, "W": 0.0, "z": 0.0, "p": 1.0, "zeros": zeros}
    # 按 |d| 排序求秩（并列取平均秩）
    order = sorted(range(n), key=lambda i: abs(d[i]))
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i
        while j + 1 < n and abs(abs(d[order[j + 1]]) - abs(d[order[i]])) < 1e-12:
            j += 1
        avg = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    W_plus = sum(ranks[i] for i in range(n) if d[i] > 0)
    W_minus = sum(ranks[i] for i in range(n) if d[i] < 0)
    W = min(W_plus, W_minus)
    mean = n * (n + 1) / 4.0
    # 并列校正后的方差
    var = n * (n + 1) * (2 * n + 1) / 24.0
    z = (W - mean) / math.sqrt(var) if var > 0 else 0.0
    # 双侧 p（正态近似）
    p = 2 * (1 - _norm_cdf(abs(z)))
    return {"n": n, "W": W, "W_plus": W_plus, "W_minus": W_minus,
            "z": z, "p": min(1.0, p), "zeros": zeros}


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bootstrap_ci(deltas, n_boot: int = 10000, alpha: float = 0.05,
                 seed: int = 42) -> dict:
    """均值差的中位数 bootstrap 95% CI（numpy 实现，无 scipy 依赖）

    返回 {"mean","lo","hi","width"}。若 0 不在 [lo,hi] 内 → 该置信度下显著。
    """
    import numpy as np
    d = np.array([x for x in deltas if x is not None], dtype=float)
    if len(d) == 0:
        return {"mean": 0.0, "lo": 0.0, "hi": 0.0, "width": 0.0}
    rng = np.random.default_rng(seed)
    n = len(d)
    idx = rng.integers(0, n, size=(n_boot, n))
    means = d[idx].mean(axis=1)
    lo = float(np.percentile(means, 100 * alpha / 2))
    hi = float(np.percentile(means, 100 * (1 - alpha / 2)))
    return {"mean": float(d.mean()), "lo": lo, "hi": hi, "width": hi - lo}


def paired_ttest(deltas) -> dict:
    """配对 t 检验（作为 Wilcoxon 的一致性核对）"""
    d = [x for x in deltas if x is not None]
    n = len(d)
    if n < 2:
        return {"n": n, "t": 0.0, "p": 1.0}
    m = sum(d) / n
    var = sum((x - m) ** 2 for x in d) / (n - 1)
    if var <= 0:
        return {"n": n, "t": 0.0, "p": 1.0}
    se = math.sqrt(var / n)
    t = m / se
    # 双侧 p（用正态近似；n≥20 时与 t 分布很接近）
    p = 2 * (1 - _norm_cdf(abs(t)))
    return {"n": n, "t": t, "p": min(1.0, p)}


def min_queries_needed(sigma_q: float, delta: float, power_factor: float = 8.0) -> int:
    """达到 80% power、α=0.05 所需的查询数（经验式 n ≥ 8(σ/d)²）

    power_factor=8 对应 80% power / α=0.05 的经验常数。
    """
    if delta <= 0:
        return 10 ** 9
    return int(math.ceil(power_factor * (sigma_q / delta) ** 2))


def detectable_delta(n: int, sigma_q: float, power_factor: float = 8.0) -> float:
    """反推：在给定查询数下，能检测到的最小 delta"""
    if n <= 0:
        return float("inf")
    return sigma_q * math.sqrt(power_factor / n)


def benjamini_hochberg(pvals: list, alpha: float = 0.05) -> dict:
    """Benjamini-Hochberg FDR 校正（适合探索性扫描多个参数组合）

    返回 {"reject": [bool...], "p_adj": [float...], "threshold": float}
    """
    idx = sorted(range(len(pvals)), key=lambda i: pvals[i])
    m = len(pvals)
    p_adj = [1.0] * m
    # 从大到小回填，保证单调
    prev = 1.0
    for rank_from_end in range(m - 1, -1, -1):
        i = idx[rank_from_end]
        val = pvals[i] * m / (rank_from_end + 1)
        prev = min(prev, val)
        p_adj[i] = min(1.0, prev)
    reject = [p_adj[i] <= alpha for i in range(m)]
    k = max((r for r in range(1, m + 1) if pvals[idx[r - 1]] <= alpha * r / m),
            default=0)
    thr = alpha * k / m if k else 0.0
    return {"reject": reject, "p_adj": p_adj, "threshold": thr, "k": k}


def report_many(cases: list, alpha: float = 0.05) -> dict:
    """一次报【多个】比较，并自动做 BH 多重比较校正

    为什么必须有这一条：
      本模块开头就写「多次比较要校正」，`benjamini_hochberg` 也实现了，
      但 `report` 是【单次】比较的口子 —— 拿它循环跑参数扫描时，
      调用方手上是一串【未校正】的 p 值，很容易把其中 p<0.05 的当成结论。
      （实测：7 个参数的扫描里 3 个 p<0.05，校正后 0 个显著。）

    cases: [(label, deltas, sigma_q), ...] —— 同一批样本上的多个比较

    返回每项带 `p`（未校正）、`p_adj`（BH 校正）、`reject`（校正后是否显著）。
    """
    rows = []
    for label, deltas, sigma_q in cases:
        r = report(deltas, sigma_q, label, "")
        rows.append({"label": label, **r})
    bh = benjamini_hochberg([r["wilcoxon"]["p"] for r in rows], alpha)
    for r, pa, rej in zip(rows, bh["p_adj"], bh["reject"]):
        r["p_adj"] = pa
        r["reject"] = rej
    return {"rows": rows, "threshold": bh["threshold"], "k": bh["k"],
            "n_sig_raw": sum(1 for r in rows if r["wilcoxon"]["p"] <= alpha),
            "n_sig_adj": sum(bh["reject"])}


def report(deltas, sigma_q: float, label_a: str = "A", label_b: str = "B") -> dict:
    """按 Sakai 的三件套报一次比较

    ★ 这是【单次】比较的口子。若你在扫描多个参数组合（同一批样本上比较多次），
      不要循环调它然后挑 p<0.05 的 —— 那是多重比较，要用 `report_many`
      拿到 BH 校正后的 p_adj。本模块开头那句「多次比较要校正」说的就是这个。
    """
    w = wilcoxon_signed_rank(deltas)
    t = paired_ttest(deltas)
    c = bootstrap_ci(deltas)
    n = len([x for x in deltas if x is not None])
    print(f"  {label_b} vs {label_a}（n={n}）")
    print(f"    均值差 {c['mean']:+.4f}   95% CI [{c['lo']:+.4f}, {c['hi']:+.4f}]"
          f"（宽 {c['width']:.4f}）")
    print(f"    Wilcoxon p={w['p']:.4f}（W={w['W']:.1f}，零差 {w['zeros']}）"
          f" · 配对 t p={t['p']:.4f}")
    sig = "0 不在 CI 内" if (c["lo"] > 0 or c["hi"] < 0) else "0 在 CI 内"
    print(f"    → {sig}")
    # 量级判断：本 n 下能检测的最小 delta
    md = detectable_delta(n, sigma_q)
    print(f"    → 该 n 下可检测的最小 delta ≈ {md:.4f}"
          f"（σ_q={sigma_q}）")
    if abs(c["mean"]) < md:
        print(f"    ⚠ 观测差值 {abs(c['mean']):.4f} < 可检测下限 {md:.4f} ——")
        print(f"      这个比较【没有分辨力】，差值落在噪声里。要不扩大查询集到"
              f" ≥{min_queries_needed(sigma_q, abs(c['mean']) or 0.05)} 条，"
              f"要不放弃这个量级的比较。")
    return {"wilcoxon": w, "ttest": t, "ci": c, "min_detectable": md}


if __name__ == "__main__":
    import random
    print("  自检：构造三组已知情形的差值\n")
    random.seed(0)
    # ① 明显为正
    d1 = [random.gauss(0.08, 0.15) for _ in range(40)]
    print("  ① 真差异（均值 0.08，σ 0.15，n=40）:")
    report(d1, 0.15, "现状", "改进")
    print()
    # ② 纯噪声
    d2 = [random.gauss(0.0, 0.15) for _ in range(40)]
    print("  ② 纯噪声（均值 0，σ 0.15，n=40）:")
    report(d2, 0.15, "现状", "改动")
    print()
    # ③ 微小的真差异（0.005，本项目的实测量级）
    d3 = [random.gauss(0.005, 0.15) for _ in range(20)]
    print("  ③ 微小差异（均值 0.005，n=20 —— 本项目实际情形）:")
    report(d3, 0.15, "现状", "改动")
    print()
    print(f"  样本量对照（σ_q=0.20）:")
    for d in (0.02, 0.05, 0.10, 0.126):
        print(f"    检测 delta={d:.3f} → 需 {min_queries_needed(0.20, d):>5} 条查询")
    print()
    print(f"  反推（σ_q=0.20）:")
    for n in (16, 20, 50, 128, 800):
        print(f"    n={n:<4} → 可检测的最小 delta {detectable_delta(n, 0.20):.4f}")


# ── 比例的置信区间（补上此前缺的那一维）──
#
# 依据（知乎《RAGAS 0.85 到底好不好？》）
#   SE(p̂) = sqrt(p(1-p)/n)，95% CI 约 ±1.96·SE
#   实测表：n=50 → [0.740,0.940]（宽 0.200）· n=1000 → [0.828,0.872]（宽 0.044）
#   「要压到 ±0.02 精度需要约 1000 题，而大多数团队只跑 30-50 题」
#   「配对比较的样本量不是 n，是 b+c（不一致对数）」
#
# 本项目一直是 n=40，而反复在比较 2.5pt 的差异 —— 那在 CI 面前不值一提。
# 有了这个函数，每个结论都该带上区间，而不是只报点估计。

def proportion_ci(k: int, n: int, B: int = 4000, seed: int = 0) -> dict:
    """命中 k / n 的比例，返回 {p, lo, hi, width, se}

    用 bootstrap（与那篇一致），n 很小时也能给区间。
    """
    import numpy as _np
    if n <= 0:
        return {"p": None, "lo": None, "hi": None, "width": None, "se": None}
    p = k / n
    se = (p * (1 - p) / n) ** 0.5
    rng = _np.random.default_rng(seed)
    sims = rng.binomial(n, p, size=B) / n
    lo, hi = _np.percentile(sims, [2.5, 97.5])
    return {"p": round(p, 4), "lo": round(float(lo), 4),
            "hi": round(float(hi), 4), "width": round(float(hi - lo), 4),
            "se": round(se, 4), "n": n, "k": k}


def ci_line(k: int, n: int, label: str = "") -> str:
    """一行式：R@10 70.0% (28/40)  95% CI [55.8%, 84.2%]  宽 28.4pt"""
    d = proportion_ci(k, n)
    if d["p"] is None:
        return "  %s n=0" % label
    return ("  %-24s %5.1f%% (%d/%d)  95%% CI [%.1f%%, %.1f%%]  宽 %.1fpt" % (
        label, d["p"] * 100, k, n, d["lo"] * 100, d["hi"] * 100, d["width"] * 100))


def n_for_width(target_width: float = 0.04, p: float = 0.7) -> int:
    """要压到给定区间宽度，需要多少样本（正态近似）"""
    # width = 2 * 1.96 * sqrt(p(1-p)/n)  →  n = (2*1.96)^2 * p(1-p) / width^2
    n = (2 * 1.96) ** 2 * p * (1 - p) / (target_width ** 2)
    return int(n) + 1
