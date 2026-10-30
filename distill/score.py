#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
score —— 统一的评分抽象

概念层的问题（见 docs-概念审计.md 问题 3）：
  「评分」这件事在四处各自实现，因子与阈值互不复用：
    块级    rag_core.LITERAL_BOOST / CANDIDATE_K
    提炼级  extract.SCORE_KEYS
    条目级  lifecycle.W / KEEP_THRESHOLD / DISCARD_THRESHOLD
    来源级  source_weight.W_BASE / W_SCORE / W_KEEP

  后果：加一个因子要改四处；阈值不可比较；无法回答「这个条目为什么被留下」。

降维后：所有评分都是同一件事 ——
      在某个【粒度】上，用一组【因子】与其【权重】算出一个【0~1 的分】，
      再按【阈值】决定归类。

  score(granularity, subject, factors) -> ScoreResult

设计要点：
  · 因子是「纯函数」：接收一个上下文（context），返回 0~1 的分与说明
  · 总分的合成方式是「加权平均」——这是唯一在当前四处都成立的形式
  · 每个因子保留「实际贡献 = 权重 × 分值」，因此可以解释「为什么是这个分」
  · 阈值同尺度：所有粒度的分都归一到 0~1，阈值因此可比

用法：
    from score import Factor, Scorer
    s = Scorer("item", [
        Factor("saved", 0.28, lambda ctx: 1.0 if ctx["marked"] else 0.0),
        ...
    ])
    r = s.evaluate({"marked": True, ...})
    print(r.score, r.explain())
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


import sys
from dataclasses import dataclass, field
from typing import Callable, Any

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")


@dataclass
class Factor:
    """一个评分因子

    name    因子名（用于解释输出）
    weight  权重（相对值，内部会归一化，所以不必手工凑成 1.0）
    fn      纯函数：context -> float（会被夹到 0~1）
    note    这个因子衡量什么（可选，用于解释）
    """
    name: str
    weight: float
    fn: Callable[[dict], float]
    note: str = ""

    def value(self, ctx: dict) -> float:
        try:
            v = float(self.fn(ctx))
        except Exception:
            v = 0.0
        # 夹到 [0,1]：因子函数不必自己保证范围
        return 0.0 if v < 0 else (1.0 if v > 1 else v)


@dataclass
class ScoreResult:
    """评分结果（含分解，用于解释「为什么是这个分」）"""
    granularity: str
    score: float
    parts: list = field(default_factory=list)   # [(因子名, 权重, 分值, 贡献)]
    meta: dict = field(default_factory=dict)

    def explain(self) -> str:
        """人类可读的分解"""
        lines = [f"  {self.granularity} 总分 {self.score:.4f}"]
        for name, w, v, contrib in sorted(self.parts, key=lambda x: -x[3]):
            bar = "█" * max(1, int(contrib * 40)) if contrib > 0 else ""
            lines.append(f"    {name:<14} 权重{w:>5.2f} × 值{v:>4.2f} "
                         f"= 贡献{contrib:>6.3f}  {bar}")
        return "\n".join(lines)

    def top_factors(self, n: int = 3) -> list:
        """贡献最大的 n 个因子（用于简述「为什么」）"""
        return sorted(self.parts, key=lambda x: -x[3])[:n]


# 权重归一化：Scorer 会把权重和归一到 1，所以调用方可以按「相对重要性」写，
# 不必手工凑成 1.0 —— 这解决了四处实现里「权重和必须等于 1」的隐性约束。
class Scorer:
    """一个粒度的评分器

    granularity  粒度名（block / item / source / extraction）
    factors      正向因子（加权平均，权重内部归一化）
    penalties    惩罚因子（从总分里减去 weight × value）——
                 它们不是加权平均的组成部分，因为惩罚是「一票否决」性质，
                 不该被其它因子的权重稀释
    bonus        加成因子（加上 weight × value，权重不归一化）——
                 用于「同类信号更强时额外加分」（如收藏夹数 > 1）
    keep         归类阈值（>= 视为保留）；None 表示只算分不归类
    discard      丢弃阈值（<= 视为丢弃）
    """

    def __init__(self, granularity: str, factors: list, penalties: list = None,
                 bonus: list = None, keep: float = None, discard: float = None):
        if not factors:
            raise ValueError("至少需要一个正向因子")
        self.granularity = granularity
        self.factors = factors
        self.penalties = penalties or []
        self.bonus = bonus or []
        total = sum(f.weight for f in factors)
        if total <= 0:
            raise ValueError("正向权重之和必须为正")
        self._norm = [(f, f.weight / total) for f in factors]
        self.keep = keep
        self.discard = discard

    def evaluate(self, ctx: dict) -> ScoreResult:
        parts = []
        s = 0.0
        for f, w in self._norm:
            v = f.value(ctx)
            c = w * v
            s += c
            parts.append((f.name, round(w, 4), round(v, 4), round(c, 4)))
        for f in self.penalties:
            v = f.value(ctx)
            c = -abs(f.weight) * v
            s += c
            parts.append((f"{f.name}(罚)", round(-abs(f.weight), 4),
                          round(v, 4), round(c, 4)))
        for f in self.bonus:
            v = f.value(ctx)
            c = abs(f.weight) * v
            s += c
            parts.append((f"{f.name}(加)", round(abs(f.weight), 4),
                          round(v, 4), round(c, 4)))
        s = max(0.0, min(s, 1.0))
        return ScoreResult(self.granularity, round(s, 4), parts)

    def classify(self, score: float) -> str:
        """按阈值归类 —— 所有粒度的分都在 0~1，所以阈值可比"""
        if self.discard is not None and score <= self.discard:
            return "discard"
        if self.keep is not None and score >= self.keep:
            return "keep"
        return "review"

    def evaluate_and_classify(self, ctx: dict):
        r = self.evaluate(ctx)
        return r, self.classify(r.score)


# ── 因子库：常用因子的标准实现（供各粒度复用）──

def factor_linear(key: str, lo: float, hi: float, note: str = "") -> Callable:
    """把 ctx[key] 从 [lo, hi] 线性映射到 [0,1]（超出则夹紧）"""
    def f(ctx):
        v = ctx.get(key)
        if v is None:
            return 0.0
        if hi == lo:
            return 1.0 if v >= hi else 0.0
        return (float(v) - lo) / (hi - lo)
    return f


def factor_bool(key: str) -> Callable:
    """布尔因子：真为 1，假为 0"""
    return lambda ctx: 1.0 if ctx.get(key) else 0.0


def factor_ratio(num_key: str, den_key: str, cap: float = 1.0) -> Callable:
    """比值因子：ctx[num]/ctx[den]，封顶 cap"""
    def f(ctx):
        d = ctx.get(den_key)
        if not d:
            return 0.0
        return min(float(ctx.get(num_key, 0)) / float(d), cap)
    return f


def factor_log(key: str, scale: float, note: str = "") -> Callable:
    """对数因子：适合「数量」类指标（点赞数、弹幕数）——
    这类指标的量级跨度大，线性映射会让极值主导。
    value = log(1+n) / log(1+scale)，封顶 1"""
    import math
    def f(ctx):
        n = ctx.get(key)
        if n is None or n <= 0:
            return 0.0
        return min(math.log1p(float(n)) / math.log1p(scale), 1.0)
    return f


if __name__ == "__main__":
    # 自检
    s = Scorer("demo", [
        Factor("a", 2.0, factor_bool("x"), "布尔因子"),
        Factor("b", 1.0, factor_linear("y", 0, 10), "线性因子"),
        Factor("c", 1.0, factor_log("z", 1000), "对数因子"),
    ], keep=0.5, discard=0.2)

    r, cls = s.evaluate_and_classify({"x": True, "y": 5, "z": 100})
    print(r.explain())
    print(f"  归类: {cls}")
    print()
    r2, cls2 = s.evaluate_and_classify({"x": False, "y": 0, "z": 0})
    print(r2.explain())
    print(f"  归类: {cls2}")
