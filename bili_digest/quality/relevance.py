# -*- coding: utf-8 -*-
"""
relevance —— 用多个元数据信号判「两条视频是否相关」

★ 现状（2026-10-30 审计）：**整个模块零引用**。
  `grep -rn "relevance" --include="*.py" .` 在全项目（含测试）只命中两处噪音：
    kb.py:698           注释里的英文单词
    test_core.py:1247   一个字符串列表里恰好有 "relevance"
  没有一处 `import relevance` / `from relevance import ...`。

  所以 build() / score() / is_relevant() 三个函数都从未在运行时执行过。
  保留不删的理由：它记录的「多信号合判」思路（单信号最多 +1，达不到阈值 2）
  对将来做 abstain 增强仍有参考价值；删掉是不可逆的。
  但**不要误以为当前检索在用这个判据** —— 它没有。

为什么需要
    本项目此前的相关性判据都是**单维度二值**，同一个量在 0.09~0.62 之间摆：
      · 共享 topic（df>=2）→ 0.498
      · 共享 topic（df<=20）→ 0.077（判据把共享掐死）
      · summary 向量 >0.6 → 0.451、>0.7 → 0.090
    因为每个判据只用了信号的一个侧面，阈值一调结论就翻。

    依据（知乎《理解---向量搜索评估 Ground Truth 构造》）：
    「规则代替人工：利用现成的精确元数据来**反向定义什么算相似**」，
    多维度打分再设阈值（Shader 相同 +3、顶点数同量级 +1~2、总分 >=2 判相关），
    「相当于自动生成了一份完美的参考答案卷」。

★ 第一版做错了（已修）：
    ① 声明了 5 个信号，`vec_sim` 根本没实现 —— 典型的「留位没接线」
    ② 更严重：topic_shared 给了 +2，**单独就够阈值**，
       于是这条判据实际退化成了「topic 判据 + 其他加权」，
       而「只靠 topic 就判相关」正是要治的病（50 章）。
       文档里写「没有任何单一信号能单独达阈」是假的。

修正后
    每个信号最多 +1，**单信号不可能达阈 2** —— 至少两个信号同时成立才判相关。

    topic_shared   共享 df>=2 的 topic        +1   内容线索
    title_overlap  标题词重叠 >= 2 个          +1   字面线索
    duration_ratio 时长比在 0.5~2 倍内         +1   体裁线索
    same_author    同一 UP 主                  +1   来源线索
    vec_sim        summary 向量相似度 >0.6     +1   语义线索

边界
    · 只是**代理判据**，不是人工标注。
    · 权重全为 1 是刻意的（避免任何单信号过强）；没有做优化，也不需要。
    · 时长不可靠的条目（7/384 存在 duration 与字幕矛盾）→ 缺失时不加分，不猜。
"""

import os as _os
import sys as _sys

ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
from bili_digest import paths  # noqa: E402,F401

import json as _json
def _terms(s):
    from bili_digest.schema.core_schema import _tokenizer as _tk
    from bili_digest.retrieve import rag_core as rc
    return set(t for t in _tk().lcut(str(s or ""))
               if t.strip() and t not in rc.STOPWORDS and len(t) > 1)


def build(con, with_vec: bool = True):
    """一次性构建判定所需的数据（topics / df / 标题 / 时长 / 作者 / 向量）"""
    from collections import Counter
    topics, df, title, dur, author, summ = {}, Counter(), {}, {}, {}, {}
    for r in con.execute("SELECT item_uid, content FROM derived WHERE kind = ?", ("topics",)):
        try:
            ts = set(str(x).strip() for x in _json.loads(str(r[1])) if str(x).strip())
        except Exception:
            continue
        topics[r[0]] = ts
        for t in ts:
            df[t] += 1
    for r in con.execute("SELECT uid, title, duration_sec, author_name FROM item"):
        title[r[0]] = str(r[1] or "")
        dur[r[0]] = r[2] or 0
        author[r[0]] = str(r[3] or "")
    vec = {}
    if with_vec:
        try:
            import numpy as _np
            from bili_digest.retrieve import rag_core as rc
            d = rc.deps()
            model = d["model"]
            for r in con.execute(
                    "SELECT item_uid, text FROM content_block WHERE kind = ?",
                    ("summary",)):
                summ.setdefault(r[0], str(r[1] or ""))
            for u, s in summ.items():
                if not s:
                    continue
                v = _np.array(list(model.query_embed([s[:400]]))[0], dtype=_np.float32)
                vec[u] = v / (_np.linalg.norm(v) + 1e-9)
        except Exception:
            vec = {}
    return {"topics": topics, "df": df, "title": title, "dur": dur,
            "author": author, "vec": vec}


def score(ctx, a, b):
    """返回 (总分, 命中的信号 dict)。每个信号最多 +1。"""
    if not a or not b or a == b:
        return 0.0, {}
    hits = {}
    ta = set(t for t in ctx["topics"].get(a, set()) if ctx["df"][t] >= 2)
    tb = set(t for t in ctx["topics"].get(b, set()) if ctx["df"][t] >= 2)
    if ta & tb:
        hits["topic_shared"] = 1.0
    if len(_terms(ctx["title"].get(a)) & _terms(ctx["title"].get(b))) >= 2:
        hits["title_overlap"] = 1.0
    da, db = ctx["dur"].get(a) or 0, ctx["dur"].get(b) or 0
    if da > 0 and db > 0:
        r = float(da) / float(db)
        if 0.5 <= r <= 2.0:
            hits["duration_ratio"] = 1.0
    if ctx["author"].get(a) and ctx["author"].get(a) == ctx["author"].get(b):
        hits["same_author"] = 1.0
    va, vb = ctx.get("vec", {}).get(a), ctx.get("vec", {}).get(b)
    if va is not None and vb is not None:
        try:
            if float(va @ vb) > 0.6:
                hits["vec_sim"] = 1.0
        except Exception:
            pass
    return sum(hits.values()), hits


def is_relevant(ctx, a, b, thresh: float = 2.0) -> bool:
    """至少两个信号同时成立才判相关（单信号最多 +1，达不到 2）"""
    return score(ctx, a, b)[0] >= thresh