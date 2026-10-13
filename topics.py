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

import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))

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
    它们本来就不构成结构），实测这部分占比小得多。
    """
    import extract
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
    """从库里统计主题词频次"""
    c = Counter()
    for r in con.execute("SELECT content FROM derived WHERE kind='topics'"):
        try:
            for t in json.loads(r["content"]):
                if isinstance(t, str) and t.strip():
                    c[t.strip()] += 1
        except Exception:
            continue
    return c


def apply_mapping(con, mapping: dict) -> int:
    """把归并映射写回 derived.topics"""
    n = 0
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


def prompt_hint(con, top_n: int = 40) -> str:
    """给提炼提示用的「已有词表」片段 —— 事前约束

    这是治本的那一半：让 LLM 优先复用高频词，而不是每次造新词。
    只给高频的（避免提示过长），并明确「可以新增」——
    否则会把新概念硬塞进旧词，反而更糟。
    """
    c = build_vocab(con)
    common = [t for t, n in c.most_common(top_n) if n >= 2]
    if not common:
        return ""
    return ("【已有主题词，优先复用】" + "、".join(common)
            + "\n（以上是知识库里已有的主题词。能用它们表达就别造新词；"
              "但如果确实有新概念，照常新增 —— 不要硬塞。）")


def ensure_table(con):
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
    CREATE INDEX IF NOT EXISTS idx_tm_item ON topic_member(item_uid);
    """)


def rebuild_entity(con) -> dict:
    """从 derived.topics 重建 topic / topic_member"""
    ensure_table(con)
    con.execute("DELETE FROM topic")
    con.execute("DELETE FROM topic_member")
    import core_schema as cs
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
    for name, uids in per_topic.items():
        for uid in uids:
            con.execute("INSERT OR REPLACE INTO topic_member(topic,item_uid,weight) "
                        "VALUES(?,?,1.0)", (name, uid))
        con.execute("""INSERT OR REPLACE INTO topic(name,aliases,n_items,first_seen,last_seen)
                       VALUES(?,?,?,?,?)""", (name, None, len(uids), ts_now, ts_now))
    con.commit()
    n_multi = sum(1 for u in per_topic.values() if len(u) >= 2)
    return {"topics": len(per_topic), "members": sum(len(u) for u in per_topic.values()),
            "multi_item_topics": n_multi}


def main():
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

    from core_schema import connect
    from paths import DB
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
        for row in con.execute("SELECT name, n_items FROM topic ORDER BY n_items DESC LIMIT 12"):
            print(f"    {row['n_items']:>3}  {row['name']}")
    con.close()


if __name__ == "__main__":
    main()
