#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
graph —— 知识图谱边（图扩展检索）

参考 engraph：「纯向量检索把笔记当成孤立文档，但知识不是扁平的——
你的笔记互相链接、共享标签、引用同一个人和项目」。

本项目之前的 suggest_related 只做「同 UP + 同 tag」，而 tag 表从未打过，
实际是空的。这里改成建真实的边表，支持多跳扩展。

边类型：
  same_author    同 UP 主             权重 = 1.0
  shared_topic   共享 LLM 提炼的主题词  权重 = 共同主题数 / 各自主题数几何均值
  wikilink       Obsidian 笔记里的 [[双链]]  权重 = 1.0
  semantic       向量最近邻（可选，成本较高，默认不建）

用法：
  python graph.py --build              建边（幂等，可重复跑）
  python graph.py --expand <uid>       从某条目出发做 N 跳扩展
  python graph.py --stats              边的统计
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


import json
import math
import re
import sqlite3
import sys
import time
from collections import defaultdict
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent

from core_schema import connect, now_sec  # noqa: E402
from paths import DB  # noqa: E402

DDL = """
CREATE TABLE IF NOT EXISTS edge (
    src        TEXT NOT NULL,      -- item_uid
    dst        TEXT NOT NULL,      -- item_uid
    kind       TEXT NOT NULL,      -- same_author / shared_topic / wikilink / semantic
    weight     REAL DEFAULT 1.0,
    note       TEXT,               -- 附加说明（如共同主题词）
    updated_at INTEGER,
    PRIMARY KEY (src, dst, kind)
);
CREATE INDEX IF NOT EXISTS idx_edge_src ON edge(src, kind);
CREATE INDEX IF NOT EXISTS idx_edge_dst ON edge(dst, kind);
"""


def ensure_table(con):
    con.executescript(DDL)
    con.commit()


# ─────────────── 建边 ───────────────
# ─────────────── 通用「共享中间节点」连边 ───────────────
#
# 降维：same_author / shared_topic / shared_tag 三种边此前各写一个 builder，
# 但它们【机制相同】—— 都是「按某个 key 分组，组内两两连边」：
#     same_author   分组 key = author_uid    权重 = 1.0
#     shared_topic  分组 key = 主题词         权重 = Jaccard 变体
#     shared_tag    分组 key = tag 名         权重 = 1.0
# 差别只在【分组来源】和【权重算法】，而复杂度闸门（C(k,2) 会爆炸）
# 在三个 builder 里各写了一遍。
#
# 按「统一机制、各自决定策略」收敛为一处：机制是这个函数，
# 策略（怎么分组、权重怎么算）由调用方提供。
#
# 为什么不改成「动态二跳遍历」（那样连边表都不用）：
#   物化（现在）  查询快 O(1)，但写入要维护
#   动态（替代）  无需维护，但每次查询 O(deg) 遍历
# 本项目的图只在入库时变、而检索时频繁查（kb_related / expand）——
# 所以物化是对的，降维该是【概念上的统一】，不是实现上的替换。

def build_shared(con, kind: str, groups: dict, weight_fn=None, priority_fn=None,
                 max_pairs_per_group: int = 400, max_total: int = 40000) -> int:
    """通用连边：把 groups 里每组内的条目两两相连

    groups              {组标识: {item_uid, ...}}
    weight_fn           (组标识, uid_a, uid_b) -> float，默认恒定 1.0
    priority_fn         (uid, 组标识) -> float，越高越该保留。超限时按它截断。
                        **不能省**：截断依据决定了留下的是不是「该组的代表」。
                        早先这里直接 sorted(members) 截断 —— 那是字典序，
                        与「取中心节点」的意图不符（文档说中心、实现是字母序）。
    max_pairs_per_group 单组最多贡献多少对；超出时按 priority 取前 m 个
    max_total           全局上限，防多组叠加后仍失控

    复杂度：组大小 k → C(k,2)=k(k-1)/2 对。不加闸门时若一个组被多数条目
    共享，总边数即 O(n²)。实测规模-耗时：100→8.21ms、200→30.89ms(3.76x)、
    400→116.82ms(3.78x)、800→614.26ms(5.26x) —— 超线性，故必须设闸。
    """
    import math
    if max_pairs_per_group < 1:
        raise ValueError("max_pairs_per_group 必须 >= 1")

    con.execute("DELETE FROM edge WHERE kind=?", (kind,))
    ts = now_sec()

    # 单组上限反解：C(m,2) <= max_pairs_per_group 的最大 m
    m_cap = int((1 + math.sqrt(1 + 8 * max_pairs_per_group)) / 2)

    batch = []
    for gkey, members in groups.items():
        uids = sorted(members)
        if len(uids) < 2:
            continue
        if len(uids) > m_cap:
            # 按优先级截断（不是字典序）—— 保留更可能是「组代表」的那些
            if priority_fn:
                uids = sorted(uids, key=lambda u: -priority_fn(u, gkey))[:m_cap]
            else:
                uids = uids[:m_cap]
        cnt = 0
        for i in range(len(uids)):
            for j in range(i + 1, len(uids)):
                if cnt >= max_pairs_per_group:
                    break
                a, b = uids[i], uids[j]
                w = weight_fn(gkey, a, b) if weight_fn else 1.0
                note = str(gkey)
                batch.append((a, b, kind, w, note, ts))
                batch.append((b, a, kind, w, note, ts))
                cnt += 1
                if len(batch) >= max_total * 2:
                    break
            if cnt >= max_pairs_per_group:
                break

    if not batch:
        con.commit()
        return 0
    batch = batch[: max_total * 2]
    con.executemany(
        "INSERT OR REPLACE INTO edge(src,dst,kind,weight,note,updated_at) "
        "VALUES(?,?,?,?,?,?)", batch)
    con.commit()
    return len(batch)


# ─────────────── 各关系的「分组」与「权重」策略 ───────────────

def _groups_same_author(con) -> dict:
    """同 UP 主分组（返回全部成员）

    不在这里截断 —— 截断逻辑只该有一处（build_shared 按 priority_fn）。
    早先这里做「取最近 30 个」，build_shared 又按 max_pairs 反解截一次，
    两个截断叠在一起，语义就说不清了。
    """
    groups = {}
    for r in con.execute(
            "SELECT author_uid, uid FROM item "
            "WHERE author_uid IS NOT NULL AND author_uid<>''"):
        groups.setdefault(r["author_uid"], set()).add(r["uid"])
    return {k: v for k, v in groups.items() if len(v) >= 2}


def _groups_shared_topic(con) -> dict:
    """共享主题词分组（来自 derived.topics）"""
    groups = {}
    for r in con.execute("SELECT item_uid, content FROM derived WHERE kind='topics'"):
        try:
            ts = json.loads(r["content"])
        except Exception:
            continue
        for t in ts:
            if isinstance(t, str) and t.strip():
                groups.setdefault(t.strip(), set()).add(r["item_uid"])
    return groups


def _groups_shared_tag(con) -> dict:
    """共有 tag 分组"""
    groups = {}
    for r in con.execute("SELECT name, item_uid FROM tag "
                         "WHERE kind IN ('system','custom')"):
        groups.setdefault(r["name"], set()).add(r["item_uid"])
    return groups


def _weight_jaccard(topic, a, b):
    """Jaccard 变体：共同主题数 / 各自主题数的几何均值（对长尾更稳）"""
    # 由调用方在 build_shared_topic 里提供更精确的实现；这里给个可用默认
    return 1.0


def _item_order(con) -> dict:
    """uid → saved_at（截断优先级用：新近的优先）"""
    return {r["uid"]: (r["saved_at"] or 0)
            for r in con.execute("SELECT uid, saved_at FROM item")}


def build_same_batch(con, window_min: int = 30, max_per_batch: int = 40) -> int:
    """「同一次刷到的」——按收藏时间邻近聚类后组内连边

    为什么这条线索值得单独建（认知科学视角的一次审视）：
      这个库的用途是「找回我忘掉的、自己看过的东西」，那个动作在心理学里叫
      cued recall —— 人记不住整件事，但能靠一个线索把整段拉回来。
      逐条核对「人回忆时的线索」与「库支持的线索」，发现有三种缺失：

        时间 / 来源 / 内容 / 收藏动作 / 标记动作   已有
        形式（时长、弹幕量）                     数据有，缺查询入口
        情绪/评价（「让我震撼的」）                缺数据结构
        关联（「跟那个一起看的」）                 ← 本条补的就是它

      而「同一次刷到的」是比「同主题」更强的线索 ——
      同主题只是内容相似，而同批次是【行为证据】：
      当时它们在我脑子里就是同一类。人是按情境编码记忆的（episodic context）。

      实测数据支持这个判断：310 条有 saved_at 的条目里，
      相邻间隔在 30 分钟内的有 101 对（33%）；按「间隔 > 6 小时算新批次」
      切分得到 131 个批次，而批次内的主题高度一致：
        12 条那个批次全是 PostgreSQL；10 条的全是网络协议实测；
        9 条的全是木马排查 / Windows 工具；8 条的全是计算机网络课。

    权重：按时距反比 —— 越接近说明越是同一次连续行为。
        w = 1 / (1 + 时距分钟数 / window_min)
      相邻几分钟的接近 1.0，接近窗口上限的趋近 0.5。
    """
    rows = con.execute(
        "SELECT uid, saved_at FROM item WHERE saved_at IS NOT NULL "
        "ORDER BY saved_at").fetchall()
    if not rows:
        return 0
    win = max(window_min, 1) * 60
    # 按窗口聚类：相邻间隔超过窗口就切新批次
    groups = {}
    batch_no, batch = 0, [rows[0]]
    for i in range(len(rows) - 1):
        if rows[i + 1]["saved_at"] - rows[i]["saved_at"] > win:
            if len(batch) > 1:
                groups[batch_no] = {r["uid"]: r["saved_at"] for r in batch}
            batch_no += 1
            batch = []
        batch.append(rows[i + 1])
    if len(batch) > 1:
        groups[batch_no] = {r["uid"]: r["saved_at"] for r in batch}

    # 只保留 uid 集合给通用机制，权重函数用时距计算
    plain = {k: set(v) for k, v in groups.items()}

    # uid → saved_at 的索引（不然 weight_fn 每次都要遍历所有组去查，O(组数) 次）
    when = {}
    for v in groups.values():
        when.update(v)

    def weight_fn(_gkey, a, b):
        ta, tb = when.get(a, 0), when.get(b, 0)
        d = abs(ta - tb) / 60.0
        return round(1.0 / (1.0 + d / max(window_min, 1)), 4)

    return build_shared(con, "same_batch", plain, weight_fn=weight_fn,
                        max_pairs_per_group=max_per_batch)


def build_same_author(con, max_per_group: int = 30) -> int:
    """同 UP 主连边（薄包装：策略在 _groups_same_author）

    截断优先级 = saved_at（新近的优先）——
    一个大 UP 的第 31 个视频是否值得连边，取决于它是新的还是旧的。
    单组上限由 max_per_group 反解（C(30,2)=435 对）。
    """
    order = _item_order(con)
    return build_shared(con, "same_author", _groups_same_author(con),
                        priority_fn=lambda u, _g: order.get(u, 0),
                        max_pairs_per_group=max_per_group * (max_per_group - 1) // 2,
                        max_total=40000)


def build_shared_topic(con, max_pairs_per_topic: int = 400,
                       max_total_edges: int = 40000) -> int:
    """共享主题词连边（薄包装：策略在 _groups_shared_topic）

    权重：Jaccard 变体 —— 两条目共同主题数 / 各自主题数的几何均值。
    截断优先级：**该条目的主题总数**（主题多的更可能是该主题的「中心节点」，
    而主题少的可能只是「顺带提了一句」）。

    为什么权重和优先级要分开：
      权重决定边的强弱（两两关系），优先级决定超限时谁被留下（个体代表性）。
      用权重当优先级是错的 —— 权重是 pair 级的，这里要的是 node 级的。
    """
    groups = _groups_shared_topic(con)
    topic_sets = {r["item_uid"]: set(json.loads(r["content"]))
                  for r in con.execute("SELECT item_uid, content FROM derived WHERE kind='topics'")}

    def w(_gkey, a, b):
        sa, sb = topic_sets.get(a) or set(), topic_sets.get(b) or set()
        if not sa or not sb:
            return 1.0
        common = len(sa & sb)
        denom = math.sqrt(len(sa) * len(sb))
        return common / denom if denom else 1.0

    def prio(uid, _gkey):
        return len(topic_sets.get(uid) or ())

    return build_shared(con, "shared_topic", groups, weight_fn=w, priority_fn=prio,
                        max_pairs_per_group=max_pairs_per_topic,
                        max_total=max_total_edges)


def build_shared_tag(con, max_pairs_per_tag: int = 200,
                     max_total_edges: int = 40000) -> int:
    """共有 tag 连边（薄包装：策略在 _groups_shared_tag）

    topic 是 LLM 从内容提炼的（语义相似），tag 是外部赋予的（来源同一），
    两者都值得连 —— 机制相同，只有分组来源不同。
    截断优先级 = saved_at（同 same_author 的理由）。
    """
    order = _item_order(con)
    return build_shared(con, "shared_tag", _groups_shared_tag(con),
                        priority_fn=lambda u, _g: order.get(u, 0),
                        max_pairs_per_group=max_pairs_per_tag,
                        max_total=max_total_edges)


# ─────────────── 保留：旧 build_shared_topic 的实现已在上面被替代 ───────────────
def build_wikilink(con, vault: str, subdir: str = "B站") -> int:
    """从 Obsidian 笔记读 [[双链]]

    笔记文件名格式是「标题 [BV号].md」，所以从链接文本里抽 BV 号即可定位条目。
    """
    con.execute("DELETE FROM edge WHERE kind='wikilink'")
    root = Path(vault) / subdir
    if not root.exists():
        return 0

    # 文件名 → item_uid
    name2uid = {}
    for r in con.execute("SELECT uid, item_id, title FROM item"):
        name2uid[f"{r['title']} [{r['item_id']}]"] = r["uid"]
        name2uid[r["item_id"]] = r["uid"]

    bv_re = re.compile(r"(BV[0-9A-Za-z]{10})")
    link_re = re.compile(r"\[\[([^\]|]+)(?:\|[^\]]+)?\]\]")
    ts = now_sec()
    n = 0
    for md in root.rglob("*.md"):
        text = md.read_text(encoding="utf-8", errors="replace")
        src_uid = None
        m = re.search(r'^uid:\s*"?([^"\n]+)"?', text, re.M)
        if m:
            src_uid = m.group(1).strip()
        if not src_uid:
            continue
        for lm in link_re.finditer(text):
            target = lm.group(1).strip()
            dst_uid = name2uid.get(target)
            if not dst_uid:
                b = bv_re.search(target)
                if b:
                    dst_uid = name2uid.get(b.group(1))
            if dst_uid and dst_uid != src_uid:
                con.execute(
                    "INSERT OR REPLACE INTO edge(src,dst,kind,weight,note,updated_at) "
                    "VALUES(?,?,?,?,?,?)", (src_uid, dst_uid, "wikilink", 1.0, None, ts))
                n += 1
    con.commit()
    return n


def build_all(vault: str = None, verbose: bool = True) -> dict:
    con = connect(DB)
    con.row_factory = sqlite3.Row
    ensure_table(con)
    out = {}
    t0 = time.time()
    out["same_author"] = build_same_author(con)
    if verbose:
        print(f"  same_author   {out['same_author']} 条")
    out["shared_topic"] = build_shared_topic(con)
    if verbose:
        print(f"  shared_topic  {out['shared_topic']} 条")
    if vault:
        out["wikilink"] = build_wikilink(con, vault)
        if verbose:
            print(f"  wikilink      {out['wikilink']} 条")
    out["total"] = sum(v for k, v in out.items() if k != "total")
    out["seconds"] = round(time.time() - t0, 2)
    con.close()
    return out


# ─────────────── 查询 ───────────────
def neighbors(con, uid: str, kinds: list[str] = None, limit: int = 20,
              require_content: bool = True) -> list[dict]:
    """直接邻居，按权重排序

    require_content=True（默认）排除「空壳邻居」—— 一侧没有内容块的条目。
    为什么这是必要的：图谱是【内容的派生物】，但边一旦写入就不再检查内容。
    实测 28/840 条边的一侧内容为 0（抓取失败或未导入），遍历时会返回
    这些「点进去什么都没有」的邻居 —— 噪声。

    这个修正来自自反馈：拿一个讲 GraphRAG 的视频当实验对象，它和它的
    评论提出的第一条工程痛点就是「图谱不会随文档更新同步删除」。
    对应到本项目，表现正是这类空壳边。

    注意默认过滤 ≠ 删除：边本身是客观关联（如同一 UP），内容抓回来
    它就有用了。所以这里是「遍历时以内容为准」，而 graph_health.py
    负责显式清理真正无效的（悬空）边。
    """
    sql = ("SELECT e.dst,e.kind,e.weight,e.note,i.title,l.tier "
           "FROM edge e LEFT JOIN item i ON i.uid=e.dst "
           "LEFT JOIN lifecycle l ON l.item_uid=e.dst WHERE e.src=?")
    args = [uid]
    if kinds:
        sql += f" AND e.kind IN ({','.join('?' * len(kinds))})"
        args += kinds
    if require_content:
        sql += (" AND EXISTS(SELECT 1 FROM content_block cb WHERE cb.item_uid=e.dst)")
    sql += " ORDER BY e.weight DESC LIMIT ?"
    args.append(limit)
    return [dict(r) for r in con.execute(sql, args)]


def expand(con, uid: str, hops: int = 2, limit_per_hop: int = 10,
           kinds: list[str] = None, decay: float = 0.6) -> dict:
    """多跳扩展（BFS），近跳优先

    分数沿跳数衰减（默认 ×0.6/跳）：一跳邻居权重不打折，二跳乘 0.6。
    这样既能发现间接关联，又不会让远端结果盖过直接关联。
    """
    seen = {uid}
    frontier = [(uid, 1.0)]
    levels = []
    for hop in range(1, hops + 1):
        nxt, scored = [], {}
        for node, score in frontier:
            for nb in neighbors(con, node, kinds, limit_per_hop):
                if nb["dst"] in seen:
                    continue
                s = score * nb["weight"] * (decay ** (hop - 1))
                if s > scored.get(nb["dst"], 0):
                    scored[nb["dst"]] = s
                    nxt.append(nb["dst"])
        ordered = sorted(scored.items(), key=lambda x: -x[1])[:limit_per_hop * 2]
        lvl = []
        for d, s in ordered:
            if d in seen:
                continue
            seen.add(d)
            r = con.execute(
                "SELECT i.uid,i.title,i.author_name,l.tier FROM item i "
                "LEFT JOIN lifecycle l ON l.item_uid=i.uid WHERE i.uid=?", (d,)).fetchone()
            if r:
                lvl.append({"item_uid": r["uid"], "title": r["title"],
                            "author": r["author_name"], "tier": r["tier"],
                            "score": round(s, 4)})
        levels.append({"hop": hop, "items": lvl})
        frontier = [(d, s) for d, s in ordered if d in seen][:limit_per_hop]
        if not frontier:
            break
    return {"start": uid, "hops": hops, "levels": levels,
            "discovered": len(seen) - 1}


def stats(con) -> dict:
    ensure_table(con)
    out = {"by_kind": {}, "nodes": 0, "edges": 0, "isolated": 0}
    for r in con.execute("SELECT kind, COUNT(*) FROM edge GROUP BY kind ORDER BY -COUNT(*)"):
        out["by_kind"][r[0]] = r[1]
    out["edges"] = con.execute("SELECT COUNT(*) FROM edge").fetchone()[0]
    out["nodes"] = con.execute("SELECT COUNT(DISTINCT src) FROM edge").fetchone()[0]
    total_items = con.execute("SELECT COUNT(*) FROM item").fetchone()[0]
    out["isolated"] = total_items - out["nodes"] if out["nodes"] else total_items
    return out


def main():
    import argparse
    ap = argparse.ArgumentParser(description="知识图谱边（图扩展）")
    ap.add_argument("--build", action="store_true")
    ap.add_argument("--vault", help="Obsidian vault 路径（用于读双链）")
    ap.add_argument("--subdir", default="B站")
    ap.add_argument("--expand", metavar="UID")
    ap.add_argument("--hops", type=int, default=2)
    ap.add_argument("--stats", action="store_true")
    a = ap.parse_args()

    con = connect(DB)
    con.row_factory = sqlite3.Row

    if a.build:
        vault = a.vault
        if vault is None:
            # 不递归扫家目录：KB_VAULT 环境变量优先，否则浅扫常见位置
            from paths import find_vault
            vault = find_vault()
        if vault is None:
            print("  找不到 Obsidian vault。用 KB_VAULT 环境变量或 --vault 指定；"
                  "不指定则只建「同UP/共享主题」这两类边。")
        print("  建边中…")
        print("  " + json.dumps(build_all(vault, a.subdir if vault else None),
                                 ensure_ascii=False))
        print("  " + json.dumps(stats(con), ensure_ascii=False, indent=1))
    elif a.expand:
        r = expand(con, a.expand, hops=a.hops)
        print(f"  从 {a.expand} 扩展 {a.hops} 跳，发现 {r['discovered']} 个条目")
        for lv in r["levels"]:
            print(f"\n  ── 第 {lv['hop']} 跳 ──")
            for it in lv["items"][:8]:
                print(f"    {it['score']:.3f}  [{it['tier'] or '?'}] {str(it['title'])[:46]}")
    elif a.stats:
        print(json.dumps(stats(con), ensure_ascii=False, indent=1))
    else:
        ap.print_help()
    con.close()


if __name__ == "__main__":
    main()
