#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
expand —— 查询扩展（解决短查询的词汇鸿沟）

缺口来自哪里
    实测「我收藏里关于 RAG 都讲了什么」：去噪后查询变成「rag」（单个英文短词），
    向量路用它编码找近邻 → 三个结果全是弹幕「Too」「Yukikaze」这类短英文词。
    也就是：短查询在向量空间里离「其它短文本」更近，而不是离「语义相关的内容」更近。

    这是经典的词汇鸿沟问题。项目早先的观测（obs_selfrecall）也记录过同一现象：
    「主题词式短查询查不到」。标准解法就是查询扩展。

为什么用 keywords 的共现，而不是 LLM 改写
    keywords.py 建了 keyword ↔ block 的二部图。它有两个方向可用：
      ① 顺着「词 → 块」找内容   —— 我当「第三路检索」用过，实测无收益
      ② 顺着「词 → 共同出现的词」找相关词 —— 这才是它的正确用途

    用共现扩展的好处：零 LLM 成本、确定、可解释。
    LLM 改写更准，但每次查询都要调用（成本与延迟都高），
    而且对本项目的规模（300 余条）属于杀鸡用牛刀。
    所以：规则扩展为默认，LLM 改写留作可选。

扩展策略
    对每个查询词 w：
      · 找与它共现最多的 N 个词（同一块里出现 → 共现）
      · 按共现强度（归一化的 Jaccard 变体）取前 N
    把扩展词以【低权重】拼进查询 —— 不是替换，是补充。
    为什么低权重：扩展词是「推测的相关词」，可能带偏；
    原词才是用户真实的意图。

★ 已评估（2026-10）：接入会让检索明显变差，故保持未接入

    这条是【实测结论】，不是设计时的猜测。做法：topic 档 200 条查询
    （短/泛，正是本模块针对的「词汇鸿沟」场景），把原查询与扩展查询
    两路结果并集建池、用同一套 LLM 判定配对比较：

        不扩展    nDCG@10 0.8985
        查询扩展  nDCG@10 0.7637
        均值差    −0.1347（可检测下限 0.0246，即 5.5 倍）
        Wilcoxon p=0.0000 · 零差仅 3/200

    病因（从扩展结果直接可见）：
        「Frida APP逆向 Hook」      → +python server 调用 安装
        「网络梗 鬼畜音频 叮咚鸡口音」 → +访问 协议 连接 合法 网站 设备
        「个人成长 兴趣重拾 社会压力」 → +结合 玩家 自然 数学

    共现统计在【大杂烩语料】上抓不到语义关系：库里同时有「Frida 逆向」
    与「Python 服务器」，两者共享大量通用词（安装/调用/报错），共现强度
    高但语义无关。语料越杂，共现越接近「通用词共现」。

    所以「方向 ②（词→共现词）才是正确用途」这句话本身也没有依据 ——
    它与方向 ① 一样被实测否掉了。本文件保留是为了留住这条结论，
    不要让下一个人因为它「看起来合理」而接入。
"""

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


import argparse
import sys
from collections import defaultdict
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent

# 扩展词总数上限与单次扩展比
MAX_EXPAND = 6
# 扩展词与原词的拼接权重：原词重复 expand_weight 次以抬高其权重。
# 这是「软加权」—— 不用改检索算法，只在查询文本层面体现。
EXPAND_WEIGHT = 2


def related_terms(con, term: str, top_n: int = MAX_EXPAND,
                  min_co: int = 3) -> list:
    """找与 term 共现最多的词

    共现定义：在同一个内容块里出现过。
    强度：共现次数 / sqrt(df(term) * df(other))（Jaccard 变体的近似）

    min_co 过滤：共现少于该次数的不算相关（噪声太多）。
    """
    import math
    row = con.execute("SELECT df FROM keyword WHERE term=?", (term,)).fetchone()
    if not row:
        return []
    df_a = row["df"] or 1
    out = []
    for r in con.execute("""
        SELECT b.term AS t, COUNT(*) AS co
        FROM keyword_block a JOIN keyword_block b ON b.block_id = a.block_id
        WHERE a.term = ? AND b.term <> ?
        GROUP BY b.term ORDER BY co DESC LIMIT ?""", (term, term, top_n * 4)):
        co = r["co"]
        if co < min_co:
            break
        d = con.execute("SELECT df FROM keyword WHERE term=?", (r["t"],)).fetchone()
        df_b = (d["df"] if d else 1) or 1
        strength = co / math.sqrt(df_a * df_b)
        out.append((r["t"], co, round(strength, 3)))
    out.sort(key=lambda x: -x[2])
    return out[:top_n]


def expand_query(con, query: str, max_expand: int = MAX_EXPAND,
                 verbose: bool = False) -> dict:
    """返回 {"query": 扩展后的查询, "added": [...], "base": [...]}

    注意：只对【内容词】扩展（沿用 aggregate 的意图词表），
    意图词扩展出的是更多意图词，没有意义。
    """
    try:
        # 用 query_terms 的统一词表（基础层）而不是 aggregate 的 ——
        # 实测两处停用词表不一致，导致扩展词里混进「我们」「的话」。
        from bili_digest.retrieve.query_terms import QUERY_STOP, tokenize
        terms = [t for t in tokenize(query) if t not in QUERY_STOP]
    except Exception:
        return {"query": query, "added": [], "base": []}

    if not terms:
        return {"query": query, "added": [], "base": []}

    added = []
    for w in terms:
        # ① 共现扩展
        for t, co, st in related_terms(con, w, top_n=max_expand):
            if t not in terms and t not in added:
                added.append(t)
        # ② 子串扩展 —— 补共现不足的情况。
        #
        # 实测：查询「rag」的共现扩展为空（「rag」在库里 df 只有 1，
        # 共现次数达不到 min_co）。但库里明明有「graphrag」——
        # 这是缩写/全称的关系，共现统计抓不到，子串能抓到。
        #
        # 但必须约束为【词首或词尾】匹配：
        #   早先只写 LIKE '%rag%' → 匹配到 'dragonbornyoung'
        #   （'drag' 里含 'rag'，纯属巧合）。
        #   而 'graphrag' 是「以 rag 结尾」，这是真实的缩写关系。
        if len(added) < 2 and len(w) >= 3:
            for r in con.execute(
                    "SELECT term FROM keyword WHERE (term LIKE ? OR term LIKE ?) "
                    "AND term <> ? AND df >= 2 ORDER BY df DESC LIMIT 6",
                    (f"{w}%", f"%{w}", w)):
                t = r["term"]
                if t not in terms and t not in added:
                    added.append(t)

    # ③ 扩展词也要过一遍意图词表 ——
    # 实测扩展结果里混进了「我们」「的话」「他们」这类词，因为 keywords 的
    # 停用词表比 query_terms.QUERY_STOP 短（后者专门收了中文查询的
    # 意图词/虚词）。现在两边共用同一份，不会再漂移。
    try:
        from bili_digest.retrieve.query_terms import QUERY_STOP
        added = [t for t in added if t not in QUERY_STOP]
    except Exception:
        pass
    added = added[:max_expand]

    if not added:
        return {"query": query, "added": [], "base": terms}

    # 原词重复 EXPAND_WEIGHT 次抬高权重（软加权，不改检索算法）
    base_part = " ".join(list(terms) * EXPAND_WEIGHT)
    q2 = f"{base_part} {' '.join(added)}"
    if verbose:
        print(f"    查询扩展: {terms} → +{added}")
    return {"query": q2, "added": added, "base": terms}


def main() -> int:
    ap = argparse.ArgumentParser(description="查询扩展（共现扩展）")
    ap.add_argument("query")
    ap.add_argument("--top-k", type=int, default=5)
    ap.add_argument("--no-expand", action="store_true", help="对照：不扩展")
    a = ap.parse_args()

    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB, VEC
    from bili_digest.retrieve import rag_core as rc
    con = connect(DB)
    con.row_factory = __import__("sqlite3").Row
    vi = rc.VectorIndex(str(VEC))

    if a.no_expand:
        q2 = a.query
        print(f"  ── 对照（不扩展）──")
    else:
        r = expand_query(con, a.query, verbose=True)
        q2 = r["query"]
        print(f"  ── 扩展后 ──")

    hits = rc.hybrid(con, vi, q2, top_k=a.top_k)
    print(f"  查询「{a.query}」")
    if not a.no_expand:
        print(f"  实际送入: {q2[:100]}")
    for h in hits:
        print(f"    {h['score']:.3f} [{h['kind']}] {str(h['text'])[:58]}")
    con.close()


if __name__ == "__main__":
    main()


# ★ 人工同义词表（2026-11-04）
#
#   为什么不接上面的共现扩展：实测把「Frida」扩成了「friday」——
#   某个视频里同时说了 Frida 和 Friday，而 strength = co / sqrt(df_a × df_b)，
#   friday 的 df 很小 -> 分母小 -> strength 高。稀有词碰巧共现被当成了强相关。
#   而模块开头「已评估 2026-10」的 nDCG -0.1347（n=200, p<0.0001）是同一病因的量化版。
#
#   为什么这个表可行：
#     ① 库只有 1294 条目、主题集中（top12 topic 覆盖大半），几十个词就够
#     ② 人写的表不会把工具名扩成星期几
#     ③ 零延迟、零 token、可解释、可审计
#     ④ 依据：QE 综述（arXiv 2509.07794）说 QE 是短查询的标准解法，
#        但 topic drift 是核心风险、且要 cost-aware invocation ——
#        手写表同时解决这两条（不会 drift，零成本）
#
#   表里的词全部来自真实 query_log 的 34 个短查询 + 库的 top12 topic。
#   不做自动发现同义词 —— 那正是 friday 的来源。
SYNONYMS = {
    # 安卓逆向（query_log 里最高频：安卓逆向 hook 13 次 + Frida 系列 15 次）
    "frida": ["hook", "安卓逆向", "动态调试", "xposed"],
    "逆向": ["破解", "反编译", "ida", "jadx", "hook", "frida"],
    "hook": ["frida", "xposed", "注入", "逆向"],
    "xposed": ["frida", "hook", "模块"],
    "jadx": ["反编译", "逆向", "apk"],
    # 检索 / RAG（「检索」11 次 + RAG 相关 9 次）
    "rag": ["检索增强", "向量检索", "知识库", "embedding", "分块"],
    "检索": ["向量检索", "rrf", "embedding", "召回", "bge"],
    "向量": ["embedding", "bge", "检索", "召回"],
    "知识库": ["rag", "检索", "obsidian"],
    # 效率工具 / 开源工具（库的 top2 topic）
    "效率": ["效率工具", "快捷键", "自动化", "工作流"],
    "开源": ["开源工具", "开源软件", "github", "自建"],
    "工具": ["效率工具", "开源工具", "软件", "脚本"],
    # Windows / 操作系统
    "windows": ["win11", "win10", "系统", "优化"],
    "系统": ["windows", "linux", "操作系统", "重装"],
    "linux": ["debian", "ubuntu", "终端", "命令行"],
    # 游戏模组
    "模组": ["mod", "minecraft", "我的世界", "整合包"],
    "minecraft": ["我的世界", "模组", "mod", "整合包"],
    # 弹幕 / B站
    "弹幕": ["b站", "弹幕文化", "互动"],
    "b站": ["弹幕", "短视频", "up主"],
    # 性能优化
    "性能": ["优化", "性能优化", "卡顿", "帧率"],
}


def expand_by_synonyms(query: str, max_terms: int = 3) -> str:
    """按人工同义词表扩展查询 —— 命中就拼上，不命中就原样返回

    为什么用它而不是 expand_query：
      expand_query 用 keyword_block 共现，实测把「Frida」扩成「friday」。
      这里只认手写的表 —— 表里没有就绝不扩展，宁可少扩也不扩错。

    拼法：原查询在前、扩展词在后，空格拼接（hybrid 会把整串当一条 query 编码）。
    """
    s = (query or "").strip()
    if not s:
        return s
    low = s.lower()
    added = []
    for k, vs in SYNONYMS.items():
        if k in low:
            for v in vs:
                if v.lower() not in low and v not in added:
                    added.append(v)
    return s + (" " + " ".join(added[:max_terms]) if added else "")
