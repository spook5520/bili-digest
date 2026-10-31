# -*- coding: utf-8 -*-
"""browse —— 按主题浏览（匹配「收藏」这个动作的组织轴）

依据（arXiv 2509.20187, How People Manage Knowledge in their Second Brains）
    核心发现：「参与者的知识检索策略，**影响他们如何构建与维护内容**。」

    因果方向是反的：不是「怎么建库决定怎么检索」，是「怎么检索决定怎么建库」。

    再对本项目：B站「收藏」这个动作是**按条目**的（「这个以后可能有用」），
    而 kb_search 是**按问题**的（「什么讲了这个」）。两个轴不一样，
    用户得把收藏时的模糊印象翻译成一个问题 —— 翻译成本就是使用门槛。
    这解释了 27.x 的观察：1137/1177 条从没出现在任何检索结果里。

    所以补的不是「更好的检索」（已经 91.8% 了），是**浏览轴**。

数据源（这里踩过一个坑）
    有两套主题数据：
      topic / topic_member   738 个主题 · 1606 条关系 —— 来自 distill/topics.py 的关键词抽取【旧】
      derived.topics         597 条目 · 2679 个主题词次 —— LLM 提炼【新，且与检索的 topic 粒度同源】

    第一版用了 topic_member，于是「知识科普」只显示 4 条（而 topic.n_items 说 122）。
    两个表内部自洽（SUM(n_items) = 1606 = member 行数），但它是更早、更粗的一批数据。
    改用 derived.topics —— 与主检索路径一致，避免「浏览看到的」和「检索命中的」不是同一套主题。

用法
    python -m browse                  # 列全部主题，按条目数降序
    python -m browse --topic RAG      # 列该主题下的条目
"""

import os as _os
import sys as _sys

ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
from bili_digest import paths  # noqa: E402,F401


def _index(con):
    """从 derived.topics 建「主题 -> [(uid, title, saved_at)]」索引（进程内缓存）"""
    import json as _json
    idx = {}
    rows = con.execute(
        "SELECT d.item_uid, d.content, i.title, i.saved_at FROM derived d "
        "JOIN item i ON i.uid = d.item_uid WHERE d.kind = ?", ("topics",)).fetchall()
    for r in rows:
        try:
            ts = _json.loads(str(r[1]))
        except Exception:
            continue
        for t in ts:
            name = str(t).strip()
            if not name:
                continue
            idx.setdefault(name, []).append((r[0], str(r[2] or ""), r[3]))
    return idx


def classify(con):
    """把 derived.topics 里的词按覆盖条目数分三档

    为什么分档：1112 个词里 1001 个只覆盖 1 条（90%）。把它们都叫「主题」会同时造成两个问题：
      ① browse 列出 1112 项，其中 1001 项点进去只有一条 —— 没有浏览价值
      ② 用「共享主题」判断两条是否相关时，独占词不可能被共享，判据会被掐成 0
         （50 章的 precision 0.077 就是这么来的）

    实测分布：
      df>=4    49 个   ← 真主题（知识科普 190 / 效率工具 153 / B站短视频 134 …）
      df=2~3   62 个   ← 弱共享，可当「关联词」
      df=1   1001 个   ← 独占，其实是「关键词」不是主题
    """
    idx = _index(con)
    real, weak, single = [], [], []
    for k, v in idx.items():
        n = len(v)
        if n >= 4:
            real.append({"topic": k, "n": n})
        elif n >= 2:
            weak.append({"topic": k, "n": n})
        else:
            single.append({"topic": k, "n": n})
    for lst in (real, weak, single):
        lst.sort(key=lambda x: (-x["n"], x["topic"]))
    return {"real": real, "weak": weak, "single": single}


def topics(con, limit=40, include_keywords=False):
    """主题列表，按条目数降序（源：derived.topics）

    include_keywords=False（默认）只返回覆盖 >=2 条的，即真正的主题与关联词。
    那 1001 个独占词是关键词，不是主题 —— 想看它们用 include_keywords=True。
    """
    c = classify(con)
    out = c["real"] + (c["weak"] if include_keywords else [])
    return out[:limit]


def items_of(con, topic, limit=30):
    """某主题下的条目，按收藏时间降序（源：derived.topics）"""
    idx = _index(con)
    rows = idx.get(topic, [])
    rows = sorted(rows, key=lambda x: -(x[2] or 0))[:limit]
    return [{"uid": u, "title": t, "saved_at": sa} for u, t, sa in rows]


def find(con, keyword):
    """按关键词找主题（子串匹配）"""
    idx = _index(con)
    hits = [{"topic": k, "n": len(v)} for k, v in idx.items() if keyword in k]
    hits.sort(key=lambda x: -x["n"])
    return hits[:10]


def main() -> int:
    import argparse
    from bili_digest import paths as _p
    _p.enable_utf8_stdout()
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB
    ap = argparse.ArgumentParser(description="按主题浏览知识库")
    ap.add_argument("--topic", default=None, help="主题名（可模糊）")
    ap.add_argument("--limit", type=int, default=40)
    a = ap.parse_args()
    con = connect(DB)
    con.row_factory = __import__("sqlite3").Row
    try:
        if not a.topic:
            ts = topics(con, a.limit)
            print("  共 %d 个主题（按条目数降序）" % len(ts))
            print()
            for t in ts:
                print("    %-24s %3d 条" % (str(t["topic"])[:24], t["n"]))
            print()
            print("  看某个主题：kb.py browse --topic <名字>")
            return
        # 先精确，再模糊
        its = items_of(con, a.topic, a.limit)
        if not its:
            cand = find(con, a.topic)
            if not cand:
                print("  没有匹配的主题：%s" % a.topic)
                return
            print("  「%s」没有精确匹配，相近的主题：" % a.topic)
            for c in cand:
                print("    %-24s %3d 条" % (str(c["topic"])[:24], c["n"] or 0))
            return
        print("  主题「%s」下 %d 条" % (a.topic, len(its)))
        print()
        import time as _t
        for it in its:
            d = _t.strftime("%Y-%m", _t.localtime(it["saved_at"])) if it["saved_at"] else "?"
            print("    %s  %-14s %s" % (d, it["uid"].split(":")[-1], it["title"][:48]))
    finally:
        con.close()


if __name__ == "__main__":
    main()