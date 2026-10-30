# -*- coding: utf-8 -*-
"""
termify —— 把口语查询译成术语化表达，再过检索

为什么需要它（一次决定性的诊断）
    实测：改写档 40 条查询里 9 条召回失败（目标连 200 名都进不了）。
    把它们的库内原文拿出来当查询，【两条都是第 1 名】：

      口语：东西全存起来会占太多地方，不常用的存着也没啥用  → 200 内无
      原文：缓存无处不在，但全缓存会内存不足且冷数据效益低    → 第 1 名

      口语：让AI把机器人挪到自己前面，怎么还是会被打          → 200 内无
      原文：让AI把bot位置改到自身前面，保留update原逻辑仍会…   → 第 1 名

    而第三条口语查询能中（第 1 名），因为它自带术语「检索增强」。

    **所以索引、向量、打分都没问题 —— 问题是口语与书面语之间的语义鸿沟。**
    这也解释了为什么前三类改动都无效：
      多路召回（改候选池）· 朴素描述（给【文档】补口语）· 白化（改空间）
      它们都没动【查询侧】。而文档侧本来就够好（原文查第一名）。

与 rewrite_eval 的区别
    rewrite_eval  是【评估档】—— 它造的是「像真人会怎么问」的查询，用来测。
    termify       是【功能】—— 它把真人问法译回术语，用来查。
    两者方向相反：一个从原文生成口语，一个从口语还原术语。
"""

import os as _os
import sys as _sys

_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)
import paths  # noqa: E402,F401


PROMPT = """把下面这句话改写成【技术术语化的检索查询】。

要求：
- 保留原意，但用【技术表达】替换生活化说法
  例：「东西存太多会爆掉」→「内存不足 / 缓存容量上限」
  例：「不常用的存着没用」→「冷数据缓存效益低」
  例：「让 AI 挪位置还被攻击」→「AI 位置更新后仍被攻击的时序问题」
- 输出 3 个不同角度的改写
- 若原句已含术语，保留它
- 输出为 JSON：{{"variants": ["改写1", "改写2", "改写3"]}}
  （注意 call_llm 强制 json_object 模式，prompt 里必须出现 json 字样，
   否则服务端直接 400 —— 这一点实测踩过两次。）

原句：{q}
"""


def termify(query: str, n: int = 3, verbose: bool = False) -> list:
    """把口语查询译成术语化表达，返回若干变体（含原句）

    LLM 不可用时返回 [原句] —— 调用方不必处理异常。
    """
    q = (query or "").strip()
    if not q:
        return []
    try:
        import extract
        import json as _json
        raw = extract.call_llm(PROMPT.format(q=q))
        outs = []
        try:
            j = _json.loads(raw or "{}")
            outs = [str(v).strip() for v in (j.get("variants") or [])]
        except Exception:
            # 万一没走 JSON，退回按行取
            outs = [l.strip(" -0123456789.	") for l in (raw or "").splitlines()]
        outs = [v for v in outs if len(v) >= 4 and v != q][:n]
        if verbose:
            print("    改写：%s" % " | ".join(outs))
        return [q] + outs
    except Exception as e:
        if verbose:
            print("    （改写不可用：%s）" % type(e).__name__)
        return [q]


def main():
    import argparse
    import paths as _p
    _p.enable_utf8_stdout()
    ap = argparse.ArgumentParser(description="口语查询 → 术语化")
    ap.add_argument("query")
    a = ap.parse_args()
    for v in termify(a.query, verbose=True):
        print("  ·", v)


if __name__ == "__main__":
    main()