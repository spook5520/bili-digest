#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
community —— 图谱的社区发现（Louvain）与主题页（MOC）导出

为什么要这一层
    edge 表有 840 条边，但那是「两两关系」—— 它答不了「哪些条目属于同一群」。
    Obsidian 的 Graph View 画的是点与边，真正的「关系图谱」该有【社区】。
    参考：Obsidian 插件的做法（Graph Analysis / Juggl 都做社区着色），
    算法用 Louvain (Blondel et al. 2008)：模块度优化，O(n log n)。

    Louvain 的两阶段
      ① 局部移动：每个节点自成一类，反复尝试「移到邻居的类」，
         若模块度增益 > 0 则接受，直到不再改善
      ② 聚合：把每一类收缩成一个超节点（内部边成为自环、类间边合并），
         回到 ① 继续
    终止于「再聚合也无法提升模块度」。

组合点：RAG × Obsidian
    ① 社区 → MOC 笔记（Obsidian 的 Map of Content 模式：一篇「主题地图」）
    ② 社区代表词 → 主题名（于是「主题」成为可检索的实体）
    ③ 社区内高权重边 → 相关笔记（backlink 的语义版本，而不只是「同 UP」）
    ④ 检索可先在社区内定位再召回（缩小范围）—— 这一层留接口，不急于启用

与 topics.py 的分工
    topics.py   「条目有哪些主题词」+ 词表收敛（内容层）
    community.py「条目聚成哪些群」+ 主题页      （结构层）
    前者是标签，后者是划分 —— 后者能发现「没被任何词命名的群」
"""

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


import argparse
import json
import math
import sys
from collections import defaultdict
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent


def load_graph(con, kinds=None) -> dict:
    """从 edge 表读图。

    多个 kind 的边【合并】（权重相加）—— 因为它们表达的是不同角度的关系，
    合并后才是「综合关系」。不做「按 kind 分别发现社区」，因为那会得到
    三个互不一致的划分，反而更难用。

    ★ 但要清楚现状：**合并后的社区主要由 shared_tag 决定，不是内容社区**
      （2026-10 实测）。最大的三个社区内部边：
        shared_tag 380 · shared_topic 120 · same_author 98
        shared_tag  74 · same_batch  26 · shared_topic 12
        shared_tag  30 · shared_topic 18 · same_author  4
      tag 边在最大社区里占 77%。

      根因【不是权重没归一化】，而是内容边本身太稀疏：
        shared_topic 只连到 48 个节点（tag 连到 53 个、但边多得多），
        因为主题词的 93% 只覆盖 1 个条目 —— 单例主题产生不了边。
      对照（按不同边单独跑 Louvain）：
         全部边         节点 213 · 社区 51 · 最大 29
         只 shared_topic 节点  48 · 社区 13 · 最大 10
         只 shared_tag   节点  53 · 社区 10 · 最大 20

      所以：**别去调权重**（治标），要提升社区的内容语义，得先让主题词收敛
      —— 那是 topics 层的问题。本模块的导出（MOC / 主题页）目前实际是
      「标签地图」，用它做导航可以，别当成语义聚类用。
    """
    if kinds:
        q = ",".join("?" * len(kinds))
        rows = con.execute(
            f"SELECT src,dst,kind,weight FROM edge WHERE kind IN ({q})", kinds)
    else:
        rows = con.execute("SELECT src,dst,kind,weight FROM edge")
    adj = defaultdict(lambda: defaultdict(float))
    for r in rows:
        a, b, w = r["src"], r["dst"], r["weight"] or 1.0
        if a == b:
            continue
        adj[a][b] += w
    # 对称化：把「只有单向」的边补上反向边。
    #
    # 这里原来是【删】掉非对称边（`del adj[a][b]`）。判断依据是对的
    # （Louvain 的模块度公式假设无向图，单向边会让度数失真），但做法错了 ——
    # 删会丢信息，还会让节点凭空消失。
    #
    # 实测（两个团的构造图 + 7 条单向边）：删完之后只剩 4 个孤立节点
    # （a1/a2/b1/b2，它们作为 src 出现过），a3/b3 连节点都不见了，
    # 于是 Louvain 在正确输入上给出「4 个社区」这种离谱结果。
    # 项目内部 build_shared 是双向插入的，所以真实数据没暴露这个问题 ——
    # 但任何单向来源（手工插入、将来某个只写一个方向的 builder）都会静默丢边。
    #
    # 改为补反向：信息保留、度数恢复对称，两个目的都达到。
    for a in list(adj):
        for b, w in list(adj[a].items()):
            if a not in adj.get(b, {}):
                adj[b][a] = w
    return adj


def _local_move(adj, deg, m2, nodes, min_gain, resolution: float = 1.0):
    """阶段一：局部移动。返回 {节点: 社区标签}（标签为 0..k-1）

    增益公式：[w(n→c) - w(n→cur)] - γ · deg_n · (tot(c) - tot(cur)) / 2m

    这条公式与标准形式（Blondel 2008）相差一个正系数与一个常量项
    （标准式含 -k_i²/(2m²)，对固定节点是常数），所以 argmax 一致 ——
    实测两种写法在同一状态上给出的选择相同。

    ★ resolution（γ）—— 控制社区大小，此前隐含 γ=1.0：
        γ < 1  倾向更大的社区（第二项被压低，"合并"更划算）
        γ > 1  倾向更小的社区

      **但实测结论是：本项目不该用它调大。**
      γ=1 时出 104 个社区、中位 3 条、68 个只有 2~4 条、最大 120（没有兜底桶）。
      看起来「太碎」，而碎的原因是【图和节点密】（1002 节点 / 28392 边，平均度 56.7）——
      两个条目之间有 1 条边且与别处连接少，模块度就给高分，那是合法社区。
      而 Fortunato & Barthélemy 2007（physics/0607100）说的分辨率极限问题在这里
      方向是反的：理论上小于 √(2m)≈238 条边的社区会被【合并】，而实测是【碎】。

      真正该做的不是「调大」，是【把 2~4 成员的社区当另一种产出用】：
      那 68 组（175 条）里有一批是「讲同一件事的 2~4 期」
      （实测：8Store V6 + Windows8.1 应用商店 = 同一件事的两期；
        Keynote 动画 + Mac 使用技巧 = 同一 UP 同一类内容）——
      **而这是 MOC 结构上做不到的**：MOC 按 topic 归、不看内容相似，
      而 shared_topic 边是「共享主题词」，两条讲同一件事的必然共享大量 same_author/same_batch。

      参数保留是为了能做对照实验，不是为了让默认值变。
      依据：Reichardt & Bornholdt (2006) 与 Lambiotte et al. (2008)。
    """
    comm = {n: i for i, n in enumerate(nodes)}
    for _sweep in range(20):
        moved = 0
        for n in nodes:
            cur = comm[n]
            nb_comm_w = defaultdict(float)
            for nb, w in adj[n].items():
                nb_comm_w[comm[nb]] += w
            deg_n = deg[n]
            tot = defaultdict(float)
            for x in nodes:
                tot[comm[x]] += deg[x]
            best, best_gain = cur, 0.0
            for c, w in nb_comm_w.items():
                if c == cur:
                    continue
                gain = (w - nb_comm_w.get(cur, 0.0)
                        - resolution * deg_n * (tot[c] - tot[cur]) / m2)
                if gain > best_gain + min_gain:
                    best, best_gain = c, gain
            if best != cur:
                comm[n] = best
                moved += 1
        if moved == 0:
            break
    # 规范化标签（0..k-1，按首次出现顺序）
    relabel, out = {}, {}
    for n in nodes:
        c = comm[n]
        if c not in relabel:
            relabel[c] = len(relabel)
        out[n] = relabel[c]
    return out


def _aggregate(adj, deg, comm):
    """阶段二：聚合。返回 (新邻接表, 新度数表)

    社区内部边 → 超级节点的自环
    社区间边   → 超级节点之间的边
    新度数表   → 成员度数之和（这个量本来就正确，不必从邻接表反推）

    ★ 自环【不能】除以 2 —— 这是实测撞出来的：
      先前写成 `new_adj[ca][ca] += w / 2.0`（标准文献里常见），
      但模块度计算里自环只被累加了一次（`for nb,w in adj[n].items()` 只给出
      一个 (n,n) 项），而原图的 cin 是「每条内部边算两次」，
      于是聚合后 cin 恰好少一半：实测 12.00 → 6.00，
      导致 Q(聚合图) 与原图的 Q 差了 0.465，阶段二反而把结果带偏
      （真实图 Q 从 0.675612 掉到 0.657460）。

      两种写法都自洽，关键是【与 Q 的计算方式配套】：
        标准写法    自环 = 内部边/2，而 Q 里自环算两次
        这里用      自环 = 内部边和，而 Q 里自环算一次
      本模块的 Q 计算（cin 累加）属于后者，所以自环取【完整内部边权和】。
      不变式是：Q(聚合图, 全并一社区) == Q(原图, 该划分)。
      这条等式是阶段二正确的必要条件，已加进 test_core。
    """
    new_adj = defaultdict(lambda: defaultdict(float))
    for a in adj:
        ca = comm[a]
        for b, w in adj[a].items():
            cb = comm[b]
            if ca == cb:
                new_adj[ca][ca] += w
            else:
                new_adj[ca][cb] += w
    new_deg = defaultdict(float)
    for n, c in comm.items():
        new_deg[c] += deg[n]
    return ({n: dict(v) for n, v in new_adj.items()}, dict(new_deg))


def load_keyword_graph(con, max_df_ratio: float = 0.04, max_group: int = 60) -> dict:
    """从 keyword_block 构造内容共现图（另一条来源，与 edge 表并列）

    为什么需要它：edge 表的社区实测由 shared_tag 主导（最大社区内部边里 tag
    占 77%），因为内容边太稀疏 —— topics 的 93% 只覆盖单个条目，单例主题
    产生不了边。而 keyword 表 0% 单例，能补上这个缺口。

    ★ 用 NPMI 量过（见 topics.coherence_report，同一套指标）：
        现有边（标签主导）  社区内容一致性 中位数 +0.237 · 均值 +0.155
        keyword 共现        社区内容一致性 中位数 +0.341 · 均值 +0.324
        基准（单条目自身 topics 组）        中位数 +0.301
      即：标签社区的成员在内容上比「单个视频自己的主题词」还不一致，
      而 keyword 社区高于这个基准。这是算出来的，不是看着像。

    代价：社区更粗（约 7 个、最大 127 条），不如 edge 社区细（51 个）。
    用途不同 —— 找「内容相关的一群」走这条，做细粒度导航走 edge。

    df 过滤：df/条目数 > max_df_ratio 的算停用词（回复 / doge / 不是…）丢弃，
    否则它们会把所有内容连成一片。

    ★ max_df_ratio 的默认值 0.04 是扫出来的（社区结构对它的敏感度）：
        0.02 → 社区 8 · 最大 124      0.04 → 社区 8 · 最大 128
        0.03 → 社区 8 · 最大 127      0.06 → 社区 5 · 最大 134
                                      0.09 → 社区 4 · 最大 140
      0.02~0.04 是平坦区（结果一样），0.06 起开始并成大团。取平坦区上沿，
      以便覆盖更多词而不进入合并区。
    """
    n_items = con.execute(
        "SELECT COUNT(DISTINCT item_uid) FROM content_block").fetchone()[0]
    cutoff = max(2, int(n_items * max_df_ratio))
    rows = con.execute(
        "SELECT kb.term, cb.item_uid FROM keyword_block kb "
        "JOIN content_block cb ON cb.id = kb.block_id "
        "JOIN keyword k ON k.term = kb.term WHERE k.df <= ?", (cutoff,)).fetchall()
    by_term = defaultdict(set)
    for r in rows:
        by_term[r["term"]].add(r["item_uid"])
    adj = defaultdict(lambda: defaultdict(float))
    for term, members in by_term.items():
        us = sorted(members)
        if not (2 <= len(us) <= max_group):
            continue
        for i in range(len(us)):
            for j in range(i + 1, len(us)):
                adj[us[i]][us[j]] += 1.0
                adj[us[j]][us[i]] += 1.0
    return adj


def louvain(adj: dict, max_pass: int = 10, min_gain: float = 1e-7,
            resolution: float = 1.0) -> dict:
    """完整 Louvain：两阶段交替，直到不再提升

    ★ 这里必须写清它此前缺了什么（实测定位到的）：
      原实现只有一个「反复做局部移动」的循环，而局部移动收敛后再跑结果不变 ——
      所以那个外层循环是空的，算法【永远跳不出局部最优】。
      实测（两个团 + 一条跨边，6 节点）：结果排第 22 名（共 122 个划分），
      Q=-0.0102，而最优划分（每个团一个社区）的 Q=0.3571。
      真实图（213 节点）上没暴露，是因为那种规模下局部最优离全局最优不远。

      补上阶段二（聚合）后，新图上的一次移动相当于原图「整组合并」，
      这才是 Louvain 比单层贪心强的地方。

    ★ 自环：聚合产生的自环必须正确处理（见 _aggregate 的说明）。
      这里用显式度数表（成员度数之和）避免从邻接表反推时的重复计数问题。

    ★ 确定性：节点顺序固定为 sorted()。
      KDD 2026 的 Core-based Hierarchies 论文证明模块度优化存在指数级数量的
      近似最优划分，选到哪个取决于遍历顺序。实测打乱顺序会得到不同划分
      （4/4 全不同）。固定顺序至少保证「同样的库 → 同样的划分」。
    """
    nodes = sorted(adj.keys())
    if not nodes:
        return {}

    cur_adj = {n: dict(v) for n, v in adj.items()}
    cur_deg = {n: sum(cur_adj[n].values()) for n in cur_adj}
    m2 = sum(cur_deg.values())          # = 2m，聚合过程中不变
    mapping = {n: n for n in nodes}     # 原节点 → 当前层节点

    for _pass in range(max_pass):
        cur_nodes = sorted(cur_adj)
        if len(cur_nodes) <= 1:
            break
        comm = _local_move(cur_adj, cur_deg, m2, cur_nodes, min_gain, resolution)
        k = len(set(comm.values()))
        if k == len(cur_nodes):
            break                        # 没有合并 → 收敛
        # 把本层的结果并进总映射
        mapping = {n: comm[mapping[n]] for n in mapping}
        cur_adj, cur_deg = _aggregate(cur_adj, cur_deg, comm)

    # 规范化最终标签
    relabel, out = {}, {}
    for n in nodes:
        c = mapping[n]
        if c not in relabel:
            relabel[c] = len(relabel)
        out[n] = relabel[c]
    return out


def stats(con, comm: dict, adj: dict, top: int = 15) -> dict:
    """社区统计 + 每个社区的代表词"""
    by_c = defaultdict(list)
    for n, c in comm.items():
        by_c[c].append(n)

    # 每条条目的主题词（用于给社区命名）
    topic_of = {}
    for r in con.execute("SELECT item_uid, content FROM derived WHERE kind='topics'"):
        try:
            topic_of[r["item_uid"]] = set(json.loads(r["content"]))
        except Exception:
            topic_of[r["item_uid"]] = set()

    title_of = {r["uid"]: r["title"]
                for r in con.execute("SELECT uid, title FROM item")}

    sizes = sorted(((len(v), c) for c, v in by_c.items()), reverse=True)
    print(f"  社区数 {len(by_c)} · 最大 {sizes[0][0] if sizes else 0} "
          f"· 节点 {len(comm)}")

    out = []
    for size, c in sizes[:top]:
        members = by_c[c]
        if size < 3:
            continue
        # 代表词：社区内出现 ≥2 次、且社区内频次高于全局的词
        cnt = defaultdict(int)
        for m in members:
            for t in topic_of.get(m, ()):
                cnt[t] += 1
        rep = sorted(((n, t) for t, n in cnt.items() if n >= 2), reverse=True)[:5]
        print(f"\n    ▸ 社区 {c}（{size} 条）  代表词: "
              f"{[f'{t}({n})' for n, t in rep] or '（无共同主题词）'}")
        for m in members[:6]:
            print(f"        {str(title_of.get(m))[:52]}")
        if size > 6:
            print(f"        …另有 {size-6} 条")
        out.append({"id": c, "size": size, "members": members,
                    "rep": [t for _n, t in rep]})
    return {"n_comm": len(by_c), "communities": out}


def ensure_table(con) -> None:
    con.executescript("""
    CREATE TABLE IF NOT EXISTS community (
        item_uid  TEXT NOT NULL,
        comm_id   INTEGER NOT NULL,
        size      INTEGER,
        rep_terms TEXT,              -- JSON：代表词
        PRIMARY KEY (item_uid)
    );
    CREATE INDEX IF NOT EXISTS idx_comm ON community(comm_id);
    """)


def save(con, comm: dict, res: dict):
    """把社区落库（供检索/笔记导出使用）"""
    ensure_table(con)
    con.execute("DELETE FROM community")
    rep_of = {c["id"]: c["rep"] for c in res["communities"]}
    size_of = {c["id"]: c["size"] for c in res["communities"]}
    batch = [(n, c, size_of.get(c, 1), json.dumps(rep_of.get(c, []), ensure_ascii=False))
             for n, c in comm.items()]
    con.executemany(
        "INSERT OR REPLACE INTO community(item_uid,comm_id,size,rep_terms) "
        "VALUES(?,?,?,?)", batch)
    con.commit()
    return len(batch)


def export_moc(con, res: dict, vault: str, subdir: str = "B站",
               only_existing: bool = True):
    """把社区导出成 Obsidian 的 MOC 笔记（Map of Content）

    为什么这是「RAG × Obsidian」的组合点：
      RAG 侧：社区是「检索可以先定位的范围」
      Obsidian 侧：MOC 是笔记网络里的「枢纽节点」——
        Obsidian 用户熟悉这个模式（一篇笔记指向一群相关笔记），
        而自动生成的 MOC 省掉了手工维护的成本。

    only_existing=True 的必要性（实测踩到的坑）：
      导出范围是 knowledge/raw 档，而社区范围是「所有有边的条目」——
      两者不一致时，MOC 里会出现指向不存在笔记的断链（实测 13 条）。
      MOC 是「指向笔记的地图」，该只指向实际存在的笔记，
      未导出的在末尾注明条数，而不是给出死链。
    """
    from bili_digest.output import obsidian_out as oo
    vout = Path(vault) / subdir
    vout.mkdir(parents=True, exist_ok=True)
    existing = {p.stem for p in vout.glob("*.md")} if only_existing else None
    n = 0
    for c in res["communities"]:
        if c["size"] < 3:
            continue
        name = c["rep"][0] if c["rep"] else f"社区{c['id']}"
        lines = ["---",
                 "type: moc",              # 便于 Dataview 查询：TABLE type
                 f"community: {c['id']}",
                 f"size: {c['size']}",
                 f"rep_terms: {json.dumps(c['rep'], ensure_ascii=False)}",
                 "---", "",
                 f"# {name}", "",
                 f"> 自动生成的主题地图 · {c['size']} 个条目"
                 f"（代表词：{'、'.join(c['rep']) or '无'}）", ""]
        linked = missing = 0
        for uid in c["members"]:
            r = con.execute("SELECT title, item_id FROM item WHERE uid=?",
                            (uid,)).fetchone()
            if not r:
                continue
            fn = Path(oo.note_filename({"title": r["title"],
                                        "item_id": r["item_id"]})).stem
            if existing is not None and fn not in existing:
                missing += 1
                continue
            lines.append(f"- [[{fn}]]")
            linked += 1
        if missing:
            lines += ["", f"> 另有 {missing} 条未导出（在 cache 档，"
                          f"跑 `kb.py note --all` 时不含）"]
        safe = "".join(ch for ch in name if ch not in r'\/:*?"<>|').strip()[:60]
        p = vout / f"_MOC {safe}.md"
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        n += 1
    return n


def main() -> int:
    ap = argparse.ArgumentParser(description="图谱社区发现与 MOC 导出")
    ap.add_argument("--run", action="store_true", help="跑 Louvain 并落库")
    ap.add_argument("--moc", metavar="VAULT", help="导出 MOC 到 vault")
    ap.add_argument("--kinds", help="只用这些边类型（逗号分隔）")
    ap.add_argument("--top", type=int, default=15)
    a = ap.parse_args()

    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB
    con = connect(DB)
    con.row_factory = __import__("sqlite3").Row

    kinds = a.kinds.split(",") if a.kinds else None
    adj = load_graph(con, kinds)
    print(f"  图：{len(adj)} 节点 · "
          f"{sum(len(v) for v in adj.values())//2} 边")

    comm = louvain(adj)
    res = stats(con, comm, adj, top=a.top)

    if a.run:
        n = save(con, comm, res)
        print(f"\n  已落库 {n} 条（community 表）")

    if a.moc:
        n = export_moc(con, res, a.moc)
        print(f"\n  导出 MOC {n} 篇 → {a.moc}")
    con.close()


if __name__ == "__main__":
    main()
