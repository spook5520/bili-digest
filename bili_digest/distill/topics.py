#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
topics —— 主题词的收敛与实体化

为什么需要这个模块
    检索/图谱的质量依赖「主题词」，但主题词是 LLM 每次自由生成的：
    · 322 个词里 93% 只出现一次（无法形成任何结构）
    · 同义不归并（'GTA 4' 与 'GTA4'、'Minecraft 模组' 与 'Minecraft模组'）
    · 没有受控词表，下一次提炼还会产生更多新词

    结果：edge 里的 shared_topic 连不起来（实测只有 24 条边），
    而任何建立在主题词上的结构（簇 / 主题页 / 演化）都无从生长。

    所以先收敛，再谈结构。

两条路，都要走
    事后归并（merge_existing）  把已有词表聚类归并 —— 补历史
    事前约束（prompt_hint）     提炼时提示 LLM 优先复用已有词 —— 治本
"""

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent

# ── 规则层：不改语义的规范化 ──

def norm_key(t: str) -> str:
    """规范化的比较键：小写 + 去空格/下划线/连字符

    'GTA 4' / 'GTA4' / 'gta_4' → 'gta4'
    'Minecraft 模组' / 'Minecraft模组' → 'minecraft模组'
    注意：这【只用于比较】，不改写实际存储的主题词（保留 LLM 原样更好读）。
    """
    return re.sub(r"[\s_\-·]+", "", t.strip().lower())


def canonical(t: str) -> str:
    """给一组同义词选一个代表：取最长的（通常信息更完整）

    'GTA 4' 与 'GTA4' → 取 'GTA 4'（有空格，更像正常写法）
    """
    return t.strip()


def merge_by_rule(all_topics: Counter) -> dict:
    """规则归并：只处理「规范化后完全一致」的

    这类归并零风险（确实是同一个词的不同写法），不需要 LLM。
    """
    groups = defaultdict(list)
    for t in all_topics:
        groups[norm_key(t)].append(t)
    mapping = {}
    for k, variants in groups.items():
        if len(variants) == 1:
            continue
        # 代表：优先「首字母大写的英文形式」，否则最长
        rep = max(variants, key=lambda x: (len(x), x))
        for v in variants:
            if v != rep:
                mapping[v] = rep
    return mapping


def merge_by_llm(con, all_topics: Counter, min_count: int = 1,
                 verbose: bool = True) -> dict:
    """LLM 语义归并 —— 规则归并只处理「写法不同」，语义同义得靠它

    规则层实测只能归 2 组（'GTA4'/'GTA 4' 这类），而真正的同义是：
        '安卓逆向' 与 'Android逆向'、'RDR2' 与 '荒野大镖客2'、
        '游戏考据' 与 '游戏细节分析'
    这些只能靠语义判断。

    成本控制：只处理出现≥min_count 的（长尾单次词没有归并收益 ——
    它们本来就不构成结构）。

    ★ 但"这部分占比小得多"这句是错的，实测相反（2026-10）：
        总数 621 词 · 出现≥2 次的 41 · 单次 580（93%）
      长尾不是小得多，而是压倒性。所以【归并在结构上就管不到单例】——
      min_count=2 意味着那 93% 的词根本不进归并流程。这是设计边界，不是缺陷。

    ★ 那"93% 单例"到底是不是问题？重新量过之后，答案要分用途看：
        每条目平均 4.5 个主题词 · 全部 1099 个实例中
          落在默认喂给 LLM 的那 40 个高频词里的  517（47%）← 事前约束在生效
          不落在那 40 个里的（即每条目新造约 2.4 个）582（53%）
      即：prompt_hint 的复用约束是有效的，单例来自「每条目仍在造新词」这个
      自然长尾，而不是合并没做好。
        对【检索】不是问题（关键词匹配够用）
        对【导航】反而有用（宽泛词好用）
        只对【社区发现】是问题 —— 而那条路已经由 community.load_keyword_graph
        用 keyword 表解决了（keyword 0% 单例）。
      所以不必为消除单例去调归并或加严约束。
    """
    from bili_digest.distill import extract
    words = [t for t, n in all_topics.most_common() if n >= min_count]
    if len(words) < 2:
        return {}

    prompt = (
        "下面是一批从视频内容里提取的主题词。请把【指同一事物】的合并成一组，"
        "没同义的就单独保留。\n\n"
        f"主题词：{json.dumps(words, ensure_ascii=False)}\n\n"
        "要求：\n"
        "1. 只合并确实同义的（'GTA4'/'GTA 4'、'安卓逆向'/'Android逆向'）\n"
        "2. 不要合并上下位关系（'游戏' 与 'GTA' 不是同义）\n"
        "3. 每组给一个代表词（优先用更通用的中文）\n"
        "4. 输出 JSON：[{\"canonical\":\"代表词\",\"aliases\":[\"别名1\",\"别名2\"]}, ...]\n"
        "5. 只输出有合并的组；没有同义的就输出 []\n"
    )
    try:
        res = extract.call_llm(prompt, timeout=180)
    except SystemExit as e:
        if verbose:
            print(f"  LLM 不可用（未配 key）: {str(e).splitlines()[0]}")
        return {}
    except Exception as e:
        if verbose:
            print(f"  LLM 归并失败: {type(e).__name__}: {str(e)[:60]}")
        return {}

    groups = None
    try:
        s = res[res.find("["): res.rfind("]") + 1]
        groups = json.loads(s)
    except Exception:
        # 兜底：模型可能包在 ```json 里
        m = re.search(r"```(?:json)?\s*(\[.*?\])\s*```", res, re.S)
        if m:
            try:
                groups = json.loads(m.group(1))
            except Exception:
                groups = None
    if not isinstance(groups, list):
        if verbose:
            print(f"  LLM 返回无法解析（前 80 字）: {res[:80]!r}")
        return {}

    mapping = {}
    for g in groups:
        if not isinstance(g, dict):
            continue
        rep = str(g.get("canonical") or "").strip()
        if not rep:
            continue
        for al in (g.get("aliases") or []):
            al = str(al or "").strip()
            if al and al != rep:
                mapping[al] = rep
    return mapping


def build_vocab(con, min_count: int = 2) -> Counter:
    """从库里统计主题词频次。

    ★ 用下标 r[0] 取列，不用 r["content"]。
      按列名取值要求连接设了 row_factory = sqlite3.Row；没设时返回 tuple，
      r["content"] 抛 TypeError —— 而下面那个 `except Exception: continue`
      把异常吞了，于是词表【静默为空】。实测：同一个库，无 row_factory 得 0 个词，
      有则得 1740 个。而 prompt_hint 见词表为空就 return ""，
      于是「优先复用已有主题词」这条约束从未生效，模型一直在自由造词 ——
      health 报的泛词率 5.2%，源头就在这里。
      下标不依赖任何连接配置，对两种连接都成立。
    """
    c = Counter()
    for r in con.execute("SELECT content FROM derived WHERE kind='topics'"):
        try:
            for t in json.loads(r[0]):
                if isinstance(t, str) and t.strip():
                    c[t.strip()] += 1
        except Exception:
            continue
    return c


def apply_mapping(con, mapping: dict, source: str = "rule") -> int:
    """把归并映射写回 derived.topics，并【持久化映射本身】

    为什么要存映射：归并的产物不只是「derived.topics 里换了词」，
    还包括「原来的说法指向哪里」。后者此前只活在内存里，跑完就没了，
    于是 topic.aliases 永远是空的 —— 而 rebuild_entity 会 DELETE FROM topic，
    映射不落库就【重建一次丢一次】。见 ensure_table 里 topic_alias 的注释。

    ★ 这里曾写过另一个动机：「原写法（如 Root权限）再也搜不到」。
      **实测证伪了它**：归并前后分别用原写法与代表词检索，召回完全相同 ——
      因为混合检索本来就处理这类变体（向量路认语义相同；
      jieba 把 "Root权限" 与 "Root 权限" 都切成 Root+权限，FTS 路同样命中）。
      所以本表的价值是【统计口径的归一】（742→738、出现≥2次的 68→71），
      与检索可达性无关。
    """
    from bili_digest.schema.core_schema import now_sec
    n = 0
    if mapping:
        con.executemany(
            "INSERT OR REPLACE INTO topic_alias(alias, canonical, source, ts) "
            "VALUES(?,?,?,?)",
            [(a, c, source, now_sec()) for a, c in mapping.items() if a != c])
    for r in con.execute("SELECT item_uid, content FROM derived WHERE kind='topics'"):
        try:
            ts = json.loads(r["content"])
        except Exception:
            continue
        new = []
        for t in ts:
            t2 = mapping.get(t, t)
            if t2 not in new:
                new.append(t2)
        if new != ts:
            con.execute("UPDATE derived SET content=? WHERE item_uid=? AND kind='topics'",
                        (json.dumps(new, ensure_ascii=False), r["item_uid"]))
            n += 1
    con.commit()
    return n


# 泛词阈值：某主题词在库里出现的条目数达到这个数，就算失去区分力。
#
# 取 50 与 quality/health.py 的「主题具体度」判据同一个数 —— 两处各写一个阈值，
# 迟早会一个说合格、另一个说不合格。诊断与约束必须用同一把尺。
GENERIC_DF = 50


def prompt_hint(con, top_n: int = 40, context: str = None) -> str:
    """给提炼提示用的「已有词表」片段 —— 事前约束

    这是治本的那一半：让 LLM 优先复用已有词，而不是每次造新词。
    并明确「可以新增」—— 否则会把新概念硬塞进旧词，反而更糟。

    ★ context 给定时，按【相关性】选词，而不是按全库词频。

    依据 LORex（arXiv 2505.13282「Rank, Chunk, and Expand」）：
      纯生成式让 LLM 面对全部候选，要么引入噪声、要么为避开噪声而丢掉相关项。
      它的解法是「判别式排序 + 生成式推理」——先把候选按相关性排好再给。

    为什么这条对本库是必需的（实测）：
      之前固定给「全库最高频的 40 个词」。而抓来的五条同一技术主题的视频，
      提炼出的主题词全是「浏览器 / 性能优化 / 知识科普」这类泛词，
      没有一条带上那个具体技术名 —— 因为给它的 40 个词里【没有可复用的相关项】，
      于是「优先复用」这条指示要么空转、要么被误用成「把新概念塞进泛词」。
      改成按相关性选之后，提示里会出现「真的能用上」的词。
    """
    c = build_vocab(con)
    vocab = [t for t, n in c.items() if n >= 2]
    if not vocab:
        return ""

    if context:
        # 判别阶段：挑出【在本文里出现过】的已有词 —— 它们才是真正可复用的。
        blob = context.lower()
        relevant = [t for t in vocab if t.lower() in blob]
        relevant.sort(key=lambda t: -c[t])
        # 相关的排前，再用高频词补到 top_n 作兜底。
        #
        # 为什么不能只给相关的：实测那条 Windows 商店的内容只命中 1 个词，
        # 而提示里只给 1 项，LLM 会觉得「没有可复用的」而照旧自由造词 ——
        # 与「给 40 个泛词」是两个极端，都不好用。
        # LORex 的 chunk 那一步说的是「分批给相关的」，不是「只给一个」。
        # 所以：相关项优先、泛词补位凑够量，且明确区分两者的性质。
        rel_set = set(relevant[:top_n // 2])
        # ★ 泛词不进「可复用」列表。
        #
        # health 的判据是 min(df of topics) >= 50 就算没有区分力，实测 5.2% 的条目
        # 全是这种词；而这里原来无条件把最高频的词当「常用词」推荐复用 ——
        # 一边诊断泛词过多，一边在源头推荐泛词，越复用越泛。
        # 上限取 50 与 health 的阈值对齐：同一个事实只该有一个数。
        fill = [t for t, n in c.most_common(top_n) if 2 <= n < GENERIC_DF and t not in rel_set]
        # 补位词限 10 个：原来给到 26 个，注意力被稀释，而其中大多是
        # 「科普」「浏览器」这类还没到泛词阈值、但也不具体的中频词。
        # 标签也改成中性 —— 原来写「这些是常用的泛词」又说「能用上才用」，
        # 等于先告诉模型它们没区分力、再请它随便用。
        rest = fill[:10]
        if rel_set:
            head = "、".join(sorted(rel_set, key=lambda t: -c[t]))
            tail = ("\n其余出现过的词（非首选，只在确实贴切时才用）：" + "、".join(rest)) if rest else ""
            return ("【已有主题词，本文可能用得上，优先复用】" + head
                    + "\n（以上词在本条内容里出现过，能用它们表达就别造新词。）"
                    + tail)
        # 一个都没命中：说明这条内容在讲词表里没有的东西
        # —— 此时【明确允许新建】，比硬塞旧词好
        return ("\n（本条内容与库里已有主题词都对不上 —— "
                "请为该主题【新造】准确的主题词，不要硬塞到泛泛的旧词里。）")

    common = [t for t, n in c.most_common(top_n) if 2 <= n < GENERIC_DF]
    if not common:
        return ""
    return ("【已有主题词，优先复用】" + "、".join(common)
            + "\n（以上是知识库里已有的主题词。能用它们表达就别造新词；"
              "但如果确实有新概念，照常新增 —— 不要硬塞。）")


def ensure_table(con) -> None:
    """主题实体表：结构层的地基

    与 derived.topics 的区别：
      derived.topics   某条目「提到了哪些主题」—— 内容
      topic / topic_member  主题作为实体：有多少条目、何时首次出现、别名 —— 结构
    """
    con.executescript("""
    CREATE TABLE IF NOT EXISTS topic (
        name        TEXT PRIMARY KEY,      -- 规范名
        aliases     TEXT,                  -- JSON 数组：归并前的各种写法
        n_items     INTEGER DEFAULT 0,     -- 归属条目数
        first_seen  INTEGER,               -- 首次出现时间
        last_seen   INTEGER,
        parent      TEXT                   -- 上位主题（可选，用于层级）
    );
    CREATE TABLE IF NOT EXISTS topic_member (
        topic       TEXT NOT NULL,
        item_uid    TEXT NOT NULL,
        weight      REAL DEFAULT 1.0,
        PRIMARY KEY (topic, item_uid)
    );
    CREATE INDEX IF NOT EXISTS idx_tm_topic ON topic_member(topic);
    -- 归并映射的持久化。为什么必须独立成表：
    --   （注：这里的动机是"映射会随重建丢失"，不是"原写法搜不到" ——
    --     后者实测不成立，见 apply_mapping 的 docstring。）
    --   topic.aliases 是【衍生】字段，而 rebuild_entity 会先 DELETE FROM topic
    --   再从 derived.topics 重建 —— 那张表里只剩代表词，原名已经没了。
    --   所以若把映射只存在 topic.aliases 里，重建一次就丢一次。
    --   实测的现状正是如此：319 个主题，aliases 全空（一个都没填过），
    --   词数从 621 收敛到 319 的过程没有任何记录 —— 归并变成了静默丢弃。
    CREATE TABLE IF NOT EXISTS topic_alias (
        alias       TEXT PRIMARY KEY,   -- 归并前的写法
        canonical   TEXT NOT NULL,      -- 归并到的代表词
        source      TEXT,               -- rule / llm
        ts          INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_tm_item ON topic_member(item_uid);
    """)


def rebuild_entity(con) -> dict:
    """从 derived.topics 重建 topic / topic_member"""
    ensure_table(con)
    con.execute("DELETE FROM topic")
    con.execute("DELETE FROM topic_member")
    from bili_digest.schema import core_schema as cs
    ts_now = cs.now_sec()
    per_topic = defaultdict(set)
    for r in con.execute("""SELECT d.item_uid, d.content, i.published_at
                            FROM derived d LEFT JOIN item i ON i.uid=d.item_uid
                            WHERE d.kind='topics'"""):
        try:
            ts = json.loads(r["content"])
        except Exception:
            continue
        for t in ts:
            if isinstance(t, str) and t.strip():
                per_topic[t.strip()].add(r["item_uid"])
    # 别名从持久表读（不能来自 derived —— 那里只剩代表词了）
    #
    # canonical → [alias, ...]，且只保留那些 canonical 确实还在用的。
    aliases = defaultdict(list)
    try:
        for r in con.execute("SELECT alias, canonical FROM topic_alias"):
            aliases[r["canonical"]].append(r["alias"])
    except Exception:
        pass
    for name, uids in per_topic.items():
        for uid in uids:
            con.execute("INSERT OR REPLACE INTO topic_member(topic,item_uid,weight) "
                        "VALUES(?,?,1.0)", (name, uid))
        al = sorted(aliases.get(name) or [])
        con.execute("""INSERT OR REPLACE INTO topic(name,aliases,n_items,first_seen,last_seen)
                       VALUES(?,?,?,?,?)""",
                    (name, json.dumps(al, ensure_ascii=False) if al else None,
                     len(uids), ts_now, ts_now))
    con.commit()
    n_multi = sum(1 for u in per_topic.values() if len(u) >= 2)
    return {"topics": len(per_topic), "members": sum(len(u) for u in per_topic.values()),
            "multi_item_topics": n_multi}


# ── 主题一致性（NPMI）──
#
# 为什么需要它：上一轮查社区发现时卡在「社区质量没有客观指标」，只能靠眼睛看。
# topic coherence 就是这个缺的判据 —— 它问「同一组主题词在语料里是否真的同现」，
# 不需要人工标注。指标用 NPMI（Bouma 2009；Aletras & Stevenson 2013 系统比较后推荐）：
#
#     NPMI(w1,w2) = log( P(w1,w2) / (P(w1)P(w2)) ) / -log P(w1,w2)   ∈ [-1, 1]
#
#   -1 = 从不共现 · 0 = 相互独立 · 1 = 完全共现
#
# 本项目恰好有现成数据：keyword_block(term, block_id) 的共现统计直接可用，
# 不必重扫语料。
#
# ★ 必须先拆词：topics 是多词复合概念（「安卓逆向」），而 keyword_block 存的是
#   单词（「逆向」）。实测按整词查命中率只有 11%，于是中位数恒为 -1 ——
#   那不是「主题质量差」，是查不到词。拆词后命中率 83%。
#
# 实测（242 条可算）：中位数 +0.301。高的如「行为经济学/心理学/经济决策」+0.624；
# 低的如「音乐片段/B站短视频/歌词」-1.000 —— 后者暴露的模式是：
# 「B站短视频」这类宽泛元标签跨所有内容，跟谁都不共现，会拉低整组一致性。
#
# ★★ 上面这组读数现在是【不可复现的】（2026-11-24 复核）——
#   它测于 keyword_block 还在库里的时候。此后 keywords.build 改成
#   edges=False 默认不建这张表（keywords.py:164-175，97 万行 / 45 MB），
#   于是今天跑 coherence_report 拿到的是 n=0 / skipped=866 / median=None。
#   同理 community.py:220-225 那组对照（标签 +0.237 vs keyword +0.341）
#   也是同一批边的读数，现在同样复算不出来。
#   这不是「主题质量变好了」，是**度量所依赖的边不存在了**。
#   要复现：先 `python -m bili_digest.retrieve.keywords --build --edges`
#   （约 45 MB、几分钟），跑完可再删。见 docs-准则总表.md §7③：
#   凡是「测过」的结论都要能被重跑，否则只能算历史记录。


def _cooc_docs(con):
    """词 → 出现过的块 id 集合，以及总块数

    ★ 依赖 `keyword_block`（词×块边）。这张表**按需物化、默认不建**
      （`keywords.build(edges=False)`，见 keywords.py:165-175）。
      表空时这里返回空 dict，下游 coherence 全部 skipped —— 结果是
      「n=0 / median=None」，看起来像「质量没问题」，其实**根本没算**。
      所以调用方必须先看 `edge_source_empty()`，别把 0 当结论。
    """
    from collections import defaultdict as _dd
    docs = _dd(set)
    for r in con.execute("SELECT term, block_id FROM keyword_block"):
        docs[r[0]].add(r[1])
    n = con.execute("SELECT COUNT(*) FROM content_block").fetchone()[0]
    return docs, n


def edge_source_empty(con) -> bool:
    """keyword_block 是否为空 —— 空则 coherence 全部不可算（原因不是「没主题」）"""
    try:
        return con.execute("SELECT COUNT(*) FROM keyword_block").fetchone()[0] == 0
    except Exception:
        return True


def _split_for_coherence(term, docs, max_parts: int = 3) -> list:
    """把复合概念拆成语料里确实存在的词（整词命中则原样返回）"""
    if term in docs:
        return [term]
    from bili_digest.schema.core_schema import _tokenizer as _tk
    parts = [str(w).strip().lower() for w in _tk().cut(str(term))]
    return [w for w in parts if len(w) >= 2 and w in docs][:max_parts]


def npmi_pair(a, b, docs, n) -> float:
    da, db = docs[a], docs[b]
    both = len(da & db)
    if both == 0:
        return -1.0
    p_both = both / n
    import math as _m
    return _m.log(p_both / (len(da) / n * len(db) / n)) / (-_m.log(p_both))


def coherence(terms, docs, n):
    """一组主题词的 NPMI 一致性（两两平均）；无一对可算时返回 None"""
    vals = []
    for t in terms:
        parts = _split_for_coherence(t, docs)
        for i in range(len(parts)):
            for j in range(i + 1, len(parts)):
                vals.append(npmi_pair(parts[i], parts[j], docs, n))
    return (sum(vals) / len(vals)) if vals else None


def coherence_report(con, worst: int = 5, best: int = 5) -> dict:
    """全部条目的 topics 一致性 —— 可从命令行跑，也供测试调用"""
    import json as _j
    import statistics as _st
    docs, n = _cooc_docs(con)
    _no_edges = edge_source_empty(con)
    vals, skipped = [], 0
    for r in con.execute("SELECT item_uid, content FROM derived WHERE kind='topics'"):
        try:
            ts = [str(x) for x in _j.loads(r[1] or "[]")]
        except Exception:
            continue
        if not ts:
            continue
        c = coherence(ts, docs, n)
        if c is None:
            skipped += 1
            continue
        vals.append((c, r[0], ts))
    vals.sort(reverse=True)
    out = {"n": len(vals), "skipped": skipped,
           "median": _st.median([v[0] for v in vals]) if vals else None,
           "mean": (sum(v[0] for v in vals) / len(vals)) if vals else None,
           "best": vals[:best], "worst": vals[-worst:] if vals else [],
           # ★ 把「为什么 n=0」说清楚：缺边 ≠ 没主题。
           "edge_source_empty": _no_edges,
           "note": ("keyword_block 为空（按需物化、默认不建），一致性无法计算 —— "
                    "n=0 不代表 topics 没问题。先跑 "
                    "`python -m bili_digest.retrieve.keywords --build --edges`。"
                    if _no_edges else "")}
    return out


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="主题词收敛与实体化")
    ap.add_argument("--report", action="store_true", help="只看现状")
    ap.add_argument("--apply-rule", action="store_true", help="应用规则归并")
    ap.add_argument("--apply-llm", action="store_true", help="应用 LLM 语义归并")
    ap.add_argument("--llm-min-count", type=int, default=2,
                    help="LLM 归并只处理出现≥N次的词（长尾单次词无归并收益）")
    ap.add_argument("--rebuild", action="store_true", help="重建主题实体表")
    ap.add_argument("--hint", action="store_true", help="输出提炼用的词表提示")
    a = ap.parse_args()

    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB
    con = connect(DB)
    con.row_factory = __import__("sqlite3").Row

    if a.hint:
        print(prompt_hint(con))
        con.close()
        return

    c = build_vocab(con)
    multi = {t: n for t, n in c.items() if n >= 2}
    print(f"═══ 主题词现状 ═══")
    print(f"  总数 {len(c)} · 出现≥2次的 {len(multi)} · 单次 {len(c)-len(multi)}"
          f" ({(len(c)-len(multi))/max(len(c),1)*100:.0f}%)")

    rule_map = merge_by_rule(c)
    print(f"\n  规则可归并（同义词不同写法）: {len(rule_map)} 组")
    for k, v in list(rule_map.items())[:10]:
        print(f"    {k!r} → {v!r}")

    if a.apply_rule and rule_map:
        n = apply_mapping(con, rule_map)
        print(f"\n  已更新 {n} 条 derived.topics")
        c = build_vocab(con)
        multi2 = {t: n for t, n in c.items() if n >= 2}
        print(f"  归并后：总数 {len(c)} · 出现≥2次的 {len(multi2)}")

    if a.apply_llm:
        print(f"\n═══ LLM 语义归并（处理出现≥{a.llm_min_count}次的词）═══")
        llm_map = merge_by_llm(con, c, min_count=a.llm_min_count)
        if llm_map:
            print(f"  归并映射 {len(llm_map)} 条:")
            for k, v in list(llm_map.items())[:15]:
                print(f"    {k!r} → {v!r}")
            n = apply_mapping(con, llm_map)
            print(f"\n  已更新 {n} 条 derived.topics")
            c = build_vocab(con)
            multi3 = {t: n for t, n in c.items() if n >= 2}
            print(f"  归并后：总数 {len(c)} · 出现≥2次的 {len(multi3)}")
        else:
            print("  没有可归并的（或 LLM 不可用）")

    if a.rebuild:
        r = rebuild_entity(con)
        print(f"\n═══ 主题实体 ═══")
        print(f"  topic {r['topics']} 个 · 归属 {r['members']} 条 · "
              f"被≥2条目共享的 {r['multi_item_topics']} 个")
        print(f"\n  规模最大的主题:")
        # 不再读 topic.n_items —— 那是写入时的快照，之后 topic_member 变了它不跟着变。
        # 实测漂移：安卓逆向 n_items=38 而实际 52、网络梗 1 vs 2。
        # 这是「同一事实两处存」的典型：缓存下来的聚合值迟早会撒谎，改成实时 COUNT。
        for row in con.execute(
                "SELECT t.name, COUNT(m.item_uid) AS n_items FROM topic t "
                "LEFT JOIN topic_member m ON m.topic = t.name "
                "GROUP BY t.name ORDER BY n_items DESC LIMIT 12"):
            print(f"    {row['n_items']:>3}  {row['name']}")
    con.close()


if __name__ == "__main__":
    main()
