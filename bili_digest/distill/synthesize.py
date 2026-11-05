#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
synthesize —— 反刍合成（鲸鱼模型第 6 层）

需求原话：「每周/每月让 AI 生成主题综述、矛盾点、待验证问题、行动项」

之前的问题：知识库只进不出。笔记写完就结束，没有横向总结。
本模块产出四类合成物：
  report          周期综述（这段时间收了什么、脉络是什么）
  contradictions  矛盾点（A 说 X、B 说非 X）
  questions       待验证问题（现有材料回答不了的）
  actions         行动项（可以动手做什么）

关键设计：合成只看 derived（摘要/要点/洞察/打分），不回头读原文。
  理由：原文在 content_block 不可变，需要核对时点 evidence 回到原块即可；
  合成层若直接吞原文，会在长上下文里丢掉结构、且成本随库增长失控。
  这是「摘要只是索引」的延伸——合成是「索引的索引」。

证据链：每条合成结论都带回 uid 列表，可点回原条目。
"""

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


import json
import sqlite3
import sys
from pathlib import Path
from bili_digest.paths import DB

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent

from bili_digest.schema.core_schema import render_budgeted, connect, now_sec


DDL = """
CREATE TABLE IF NOT EXISTS synthesis (
    id         INTEGER PRIMARY KEY,
    kind       TEXT NOT NULL,     -- report / contradictions / questions / actions
    scope      TEXT,              -- 作用域描述（如 tier=knowledge 或 topic=Frida）
    content    TEXT NOT NULL,     -- JSON
    sources    TEXT,              -- JSON: [item_uid, ...] 证据链
    model      TEXT,
    created_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_syn_kind ON synthesis(kind, created_at);
"""


def ensure_table(con) -> None:
    con.executescript(DDL)
    con.commit()


def gather(con, tier: str = "knowledge", topic: str = None,
           limit: int = 40, uids: list = None) -> list[dict]:
    """收集待合成的素材（来自 derived，不读原文）

    uids 给定时【只取这些条目】—— 这条路径比 topic 过滤可靠：
      topic 是关键词匹配，而提炼出的主题词未必包含查询用的词。
      实测：research 抓了五条同一技术主题的视频，提炼后的主题词全是
      「浏览器 / 性能优化 / 知识科普」这类泛词，不含那个具体技术名 ——
      于是按 topic 过滤时刚抓的素材一条都用不上，合成出来还是抓之前那批。
      而语义检索能正确召回它们（它看的是内容不是标签），所以用它的结果做限定。
    """
    sql = """
        SELECT i.uid, i.title, i.author_name, i.duration_sec, l.tier,
               d.kind dk, d.content dc
        FROM item i
        JOIN derived d ON d.item_uid = i.uid
        LEFT JOIN lifecycle l ON l.item_uid = i.uid
        WHERE d.kind IN ('summary','key_points','topics','insights','scores')
    """
    args = []
    if uids:
        ph = ",".join("?" * len(uids))
        sql += f" AND i.uid IN ({ph})"
        args.extend(uids)
    if tier:
        sql += " AND l.tier = ?"
        args.append(tier)
    # 不在这里 LIMIT —— 那是按【数据库行】截断，而每个条目有 5 个 kind 行，
    # limit*5 行只覆盖到约 limit/5 个条目（实测想取 40 条，实际只有 25 条）。
    # 更糟的是 topic 筛选发生在这之后：先截成 25 条再按主题筛，
    # 只要那 25 条里没有该主题就是空的（实测 --topic RAG 直接报「没有可用素材」，
    # 而库里明明有 105 条带提炼的 knowledge 条目）。
    # 本地 SQLite 全量拉取很便宜（百来条 × 5 行），限制放在最后按【条目】做。
    sql += " ORDER BY COALESCE(i.saved_at,0) DESC"

    by_uid = {}
    for r in con.execute(sql, args):
        e = by_uid.setdefault(r["uid"], {
            "uid": r["uid"], "title": r["title"], "author": r["author_name"],
            "tier": r["tier"], "summary": None, "key_points": [],
            "topics": [], "insights": [], "scores": None})
        try:
            v = json.loads(r["dc"])
        except Exception:
            continue
        k = r["dk"]
        if k == "summary":
            e["summary"] = v
        elif k in ("key_points", "topics", "insights"):
            e[k] = v or []
        elif k == "scores":
            e["scores"] = v

    out = list(by_uid.values())
    if topic:
        # ★ 按【词】匹配，不是把整个 topic 当子串。
        #
        # 之前是 t in title（t 为整串），于是只有单词能工作 ——
        # --topic RAG 有结果（注释里也只出现这种用法），
        # 而 --topic "某某框架 运行时原理"（词组）永远匹配不到任何标题，
        # 合成会报「没有可用素材」，看起来像「库里没有」，其实是筛选口径的问题。
        #
        # 实测踩到：research 用语义检索找到 10 条相关，交给这里合成时得到 0 条 ——
        # 同一个主题，两处判「相关」的口径不一致。
        #
        # 改成：分词后【任一词命中】即算相关（比原来宽，但那是应有的宽度 ——
        # 语义检索能召回的东西，关键词筛选不该把它全部滤掉）。
        try:
            from bili_digest.schema.core_schema import _tokenizer as _tk
            toks = [w.strip() for w in _tk().cut(topic) if len(w.strip()) >= 2]
        except Exception:
            toks = [w for w in topic.split() if len(w) >= 2]
        low_topic = topic.lower()
        # ★ 英文词要按【词边界】匹配，不能直接子串。
        #
        # 实测踩到（2026-11-04）：--topic RAG 把《辐射3》那条也选了进来 ——
        # 因为它的 summary 里写着某 UP 主的名字（含 "rag" 三个字母），
        # 而 "rag" 是 "_badrage_" 的子串。
        # 中文没有词边界问题（「Frida」不会出现在「Fridays」里也不影响），
        # 但英文缩写一律会被更长的英文单词吞掉。
        #
        # 而且这个 bug 会让「问 A 答 B」看起来像「库里没有 A」—— 比不返回更糟。
        import re as _re

        def _has(term: str, blob: str) -> bool:
            """中文用子串；纯 ASCII 词用词边界。"""
            t = term.lower()
            if not t:
                return False
            if t.isascii() and t.replace("-", "").replace("_", "").isalnum():
                return _re.search(r"(?<![a-z0-9])" + _re.escape(t) + r"(?![a-z0-9])", blob) is not None
            return t in blob

        if toks:
            def _hit(e, _toks=toks, _low=low_topic):
                blob = " ".join([
                    str(e["title"] or ""),
                    " ".join(str(x) for x in (e["topics"] or [])),
                    str(e["summary"] or ""),
                ]).lower()
                return (_has(_low, blob)
                        or any(_has(w, blob) for w in _toks))
            out = [e for e in out if _hit(e)]
        else:
            t = low_topic
            out = [e for e in out
                   if t in str(e["title"]).lower()
                   or any(t in str(x).lower() for x in e["topics"])
                   or t in str(e["summary"]).lower()]
    # 有打分的优先（质量高），无分的按收藏顺序
    out.sort(key=lambda e: (-(e["scores"] or {}).get("mean", 0), ))
    return out[:limit]


def render_materials(items: list[dict], max_chars: int = 3000) -> str:
    """把素材渲染成 LLM 输入

    预算渲染走 core_schema.render_budgeted（唯一实现）——
    这里原来自己写「累计到 max_chars 就停 + 追加未列入提示」，
    与 extract 的两处各写一遍、且截断行为不一致。
    """
    lines = []
    for i, e in enumerate(items, 1):
        sc = e["scores"] or {}
        head = f"[{i}] {e['title']}（{e['author'] or '?'}"
        if sc.get("mean") is not None:
            head += f" · 细滤{sc['mean']}"
        head += "）"
        block = [head]
        if e["summary"]:
            block.append(f"    摘要：{str(e['summary'])[:150]}")
        if e["topics"]:
            block.append(f"    主题：{'/'.join(str(x) for x in e['topics'][:6])}")
        for ins in (e["insights"] or [])[:3]:
            claim = ins.get("claim") if isinstance(ins, dict) else str(ins)
            if claim:
                block.append(f"    洞察：{str(claim)[:120]}")
        lines.append("\n".join(block))
    rendered, _used, _dropped = render_budgeted(
        lines, max_chars,
        tail_note="  …（另有 {n} 条未列入）")
    return rendered


PROMPTS = {
    "report": """下面是知识库里的一批条目素材（摘要/主题/洞察/细滤评分）。

{materials}

请只输出 JSON：
{{
  "overview": "3~5 句话概括这批内容整体在讲什么、有什么脉络",
  "themes": [{{"name": "主题名", "items": [编号], "note": "该主题下的共同点或进展"}}],
  "gaps": ["这批内容明显没覆盖到的方向"]
}}
要求：只依据素材；themes 的 items 用条目编号；中文。""",

    "contradictions": """下面是知识库里的条目素材。

{materials}

请找出其中互相矛盾或结论不一致的地方。只输出 JSON：
{{
  "contradictions": [
    {{"topic": "分歧点", "side_a": {{"claim": "一方观点", "items": [编号]}},
      "side_b": {{"claim": "另一方观点", "items": [编号]}},
      "note": "可能的原因（如适用场景不同、时间不同、前提不同）"}}
  ]
}}
要求：
1. 只在素材确有不一致时输出；没有就给空数组，不要硬凑
2. 区分「真矛盾」与「不同场景下的不同结论」，后者要在 note 里说明
3. 中文。""",

    "questions": """下面是知识库里的条目素材。

{materials}

基于这些材料，指出哪些问题目前还回答不了。只输出 JSON：
{{
  "questions": [
    {{"question": "待验证的问题", "why": "为什么现有材料答不了",
      "related": [编号], "how_to_verify": "可以通过什么方式验证"}}
  ]
}}
要求：问题要具体、可验证，不要泛泛而问；中文。""",

    "actions": """下面是知识库里的条目素材。

{materials}

提炼可以直接动手做的行动项。只输出 JSON：
{{
  "actions": [
    {{"action": "具体可执行的动作", "basis": [编号], "effort": "low/medium/high"}}
  ]
}}
要求：
1. 只列出素材明确支持的动作，不要凭空建议
2. 动作要具体（"用 Frida hook 某个函数" 而不是 "学习逆向"）
3. 中文。""",
}


def _llm(prompt: str, timeout: int = 180) -> str:
    from bili_digest.distill import extract
    return extract.call_llm(prompt, timeout=timeout)


def synthesize(con, kind: str = "report", tier: str = "knowledge",
               topic: str = None, limit: int = 25, verbose: bool = True,
               uids: list = None) -> dict:
    if kind not in PROMPTS:
        return {"error": f"未知类型 {kind}，可选 {list(PROMPTS)}"}
    ensure_table(con)

    items = gather(con, tier=tier, topic=topic, limit=limit, uids=uids)
    if not items:
        return {"error": "没有可用素材（需先跑 derive 提炼）"}

    mats = render_materials(items)
    if verbose:
        print(f"  素材 {len(items)} 条，输入 {len(mats)} 字")

    raw = _llm(PROMPTS[kind].format(materials=mats))
    try:
        j = json.loads(raw)
    except Exception as e:
        return {"error": f"LLM 输出非 JSON: {str(e)[:60]}"}

    # 把编号映射回 uid（证据链）
    idx2uid = {i: e["uid"] for i, e in enumerate(items, 1)}
    used = set()

    def _collect_refs(obj):
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k in ("items", "related", "basis") and isinstance(v, list):
                    for n in v:
                        if n in idx2uid:
                            used.add(idx2uid[n])
                else:
                    _collect_refs(v)
        elif isinstance(obj, list):
            for x in obj:
                _collect_refs(x)

    _collect_refs(j)

    from bili_digest.distill import extract
    _k, info = extract._load_api_key()
    scope = topic or f"tier={tier}"
    con.execute("""
        INSERT INTO synthesis(kind,scope,content,sources,model,created_at)
        VALUES(?,?,?,?,?,?)
    """, (kind, scope, json.dumps(j, ensure_ascii=False),
          json.dumps(sorted(used)), info.split("|", 1)[1], now_sec()))

    # 「待验证问题」额外落进 open_question 表 —— 实现 annotate.py 里那句注释
    # 承诺的路径（「由 synthesize --questions 产出，人可标记已解决」）。
    #
    # 此前那条路径没接上：synthesize 只写 synthesis 表，open_question 一直是空的。
    # 两张表的职责其实不同，都该留：
    #   synthesis     某一次综述的【快照】（kind/scope/created_at，看历史用）
    #   open_question 【问题池】—— 带 status(open/answered/dropped)，
    #                  能追踪「这个问题后来解决了没有」，而这恰恰是它存在的理由：
    #                  一次综述产出的问题，价值在于之后能被一条条划掉。
    # 若只留快照，问题会散在各次综述的 JSON 里，无法聚合也无法追踪。
    if kind == "questions":
        items = j if isinstance(j, list) else (j.get("questions") or [])
        try:
            from bili_digest.distill import annotate
            annotate.ensure_table(con)
        except Exception:
            pass
        n_new = 0
        for it in items:
            q = (it.get("question") if isinstance(it, dict) else str(it) or "").strip()
            if not q:
                continue
            how = it.get("why") if isinstance(it, dict) else None
            # UNIQUE(question)：同一个问题重复出现时不重复入库（幂等）
            cur = con.execute(
                "INSERT OR IGNORE INTO open_question(item_uid,question,how,status,"
                "created_at) VALUES(?,?,?,?,?)", (None, q, how, "open", now_sec()))
            n_new += cur.rowcount
        if n_new:
            j["_new_questions"] = n_new
    con.commit()
    j["_sources"] = sorted(used)
    return j


def show(con, kind: str = None, limit: int = 3):
    ensure_table(con)
    sql = "SELECT * FROM synthesis"
    args = []
    if kind:
        sql += " WHERE kind=?"
        args.append(kind)
    sql += " ORDER BY created_at DESC LIMIT ?"
    args.append(limit)
    rows = con.execute(sql, args).fetchall()
    if not rows:
        print("  还没有合成结果")
        return
    for r in rows:
        print(f"\n  【{r['kind']}】 {r['scope']}  "
              f"{__import__('datetime').datetime.fromtimestamp(r['created_at']):%Y-%m-%d %H:%M}")
        try:
            j = json.loads(r["content"])
        except Exception:
            print(f"    {r['content'][:200]}")
            continue
        print(f"    {json.dumps(j, ensure_ascii=False, indent=2)[:900]}")


def add_cli_args(p, *, with_db: bool = True) -> None:
    """声明 CLI 参数；kb.py 复用此定义，保证两边一致"""
    if with_db:
        p.add_argument("--db", default=str(DB))
    p.add_argument("--report", action="store_true", help="周期综述")
    p.add_argument("--contradictions", action="store_true", help="矛盾点")
    p.add_argument("--questions", action="store_true", help="待验证问题")
    p.add_argument("--actions", action="store_true", help="行动项")
    p.add_argument("--topic", help="限定主题（匹配标题/主题词/摘要）")
    p.add_argument("--tier", default="knowledge", help="作用分级；空字符串表示不限")
    p.add_argument("--limit", type=int, default=25)
    p.add_argument("--kind", help="看历史结果时限定类型（report/contradictions 等）")
    p.add_argument("--show", action="store_true", help="看历史合成结果")
    return p


def run(a, con) -> dict:
    """业务逻辑（kb.py 与独立入口共用）"""
    kinds = [k for k, flag in (("report", a.report), ("contradictions", a.contradictions),
                               ("questions", a.questions), ("actions", a.actions)) if flag]
    if a.show:
        # --kind 显式指定时优先于动作参数
        show(con, a.kind or (kinds[0] if kinds else None))
        return {"shown": True}
    if not kinds:
        print("  用法：--report | --contradictions | --questions | --actions "
              "[--topic X] [--tier knowledge] | --show")
        return {}
    out = {}
    for k in kinds:
        print(f"\n=== {k} ===")
        r = synthesize(con, k, tier=a.tier or None, topic=a.topic, limit=a.limit)
        if r.get("error"):
            print(f"  {r['error']}")
        else:
            print(f"  {json.dumps(r, ensure_ascii=False, indent=2)[:1400]}")
        out[k] = r
    return out


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="反刍合成（综述/矛盾/问题/行动）")
    add_cli_args(ap)
    a = ap.parse_args(argv)
    con = connect(a.db)
    con.row_factory = sqlite3.Row
    try:
        run(a, con)
    finally:
        con.close()


if __name__ == "__main__":
    main()
