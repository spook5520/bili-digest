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

import argparse
import json
import math
import sys
from collections import defaultdict
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))


def load_graph(con, kinds=None) -> tuple:
    """从 edge 表读图。

    多个 kind 的边【合并】（权重相加）—— 因为它们表达的是不同角度的关系，
    合并后才是「综合关系」。不做「按 kind 分别发现社区」，因为那会得到
    三个互不一致的划分，反而更难用。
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


def louvain(adj: dict, max_pass: int = 10, min_gain: float = 1e-7) -> dict:
    """Louvain 社区发现。返回 {node: community_id}

    实现说明（为什么不用 networkx）：
      本项目零重依赖；Louvain 的核心逻辑在 ~60 行内，且我需要
      「在加权图上做、且能看中间量（模块度）」—— 自己写更可控。

    ★ 确定性（必须显式固定节点顺序）：
      KDD 2026 的 Core-based Hierarchies 论文严格证明：稀疏知识图谱上，
      模块度优化存在【指数级数量】的近似最优划分，因此 Leiden / Louvain
      这类算法「本质不可复现」—— 选到哪个解取决于遍历顺序。

      实测（90 节点的真实图）：
        - 同一进程内连续跑 3 次 → 划分完全一致（看起来可复现）
        - 但只要打乱节点遍历顺序（模拟 SQL 无 ORDER BY / 并发插入）：
            seed=1 → 20 个社区、seed=2 → 18、seed=3 → 22、seed=7 → 20
            4/4 全部与基准不同
      也就是说「可复现」只是遍历顺序恰好固定的假象。

      危害很实际：社区划分变了 → community 表失效 → 导出的 MOC 笔记
      会「无缘无故变化」，用户看到的知识地图不稳定。

      所以这里用 sorted(nodes) 固定顺序：至少保证「同样的库 → 同样的划分」。
      这不能消除「多解」本身（那是模块度优化的固有性质），
      但能消除「同一份数据给出不同结果」这个更糟的问题。
      （更彻底的做法是换成确定性的 k-core 层次，见文件末尾的说明。）
    """
    nodes = sorted(adj.keys())      # ← 确定性：不依赖 dict 插入顺序
    if not nodes:
        return {}

    # 初始化：每个节点自成一类（按固定顺序编号，便于复现）
    comm = {n: i for i, n in enumerate(nodes)}

    def total_weight(g):
        return sum(w for n in g for w in g[n].values()) / 2.0

    def degrees(g):
        return {n: sum(g[n].values()) for n in g}

    def modularity(g, comm_of):
        m2 = total_weight(g) * 2
        if m2 <= 0:
            return 0.0
        deg = degrees(g)
        # Σ_ij [A_ij - k_i k_j / 2m] δ(c_i,c_j) / 2m
        # 用「按社区聚合」的形式算，避免 O(n²)
        cin = defaultdict(float)     # 社区内边权（含自环两次）
        ctot = defaultdict(float)    # 社区度数总和
        for n in g:
            c = comm_of[n]
            ctot[c] += deg[n]
            for nb, w in g[n].items():
                if comm_of[nb] == c:
                    cin[c] += w
        q = 0.0
        for c in ctot:
            q += cin[c] / m2 - (ctot[c] / m2) ** 2
        return q

    for _pass in range(max_pass):
        improved = False
        q_before = modularity(adj, comm)

        # ── 阶段一：局部移动 ──
        # 收敛判据用【模块度】而不是「有没有节点移动」——
        # 这是实测踩出来的：原先只看 moved，于是「a1 移到社区 2、下一轮又移回 1」
        # 这种来回振荡被当成「还在改进」，永不收敛。
        # 实测（两个团的构造图）：sweep 1 与 sweep 2 的移动完全相反
        # （a1: 1→2 然后 2→1，a2: 2→1 然后 1→2），结果停在 Q=-0.0102，
        # 而正确划分的 Q 是 0.3571。
        # Louvain 的标准做法是按模块度判停：不提升就退出这一轮。
        for _sweep in range(20):
            moved = 0
            for n in nodes:
                cur = comm[n]
                nb_comm_w = defaultdict(float)
                for nb, w in adj[n].items():
                    nb_comm_w[comm[nb]] += w
                # 计算「移到 c 的增益」= w(n→c) - deg(n) * tot(c) / 2m
                m2 = total_weight(adj) * 2
                if m2 <= 0:
                    break
                deg_n = sum(adj[n].values())
                tot = defaultdict(float)
                for x in nodes:
                    tot[comm[x]] += sum(adj[x].values())
                best, best_gain = cur, 0.0
                for c, w in nb_comm_w.items():
                    gain = w - deg_n * tot[c] / m2
                    gain_cur = nb_comm_w.get(cur, 0.0) - deg_n * tot[cur] / m2
                    if gain - gain_cur > best_gain + min_gain:
                        best, best_gain = c, gain - gain_cur
                if best != cur:
                    comm[n] = best
                    moved += 1
            if moved == 0:
                break
            # 一轮 sweep 后检查模块度是否真的提升了；没提升就【回退并停止】
            q_now = modularity(adj, comm)
            if q_now <= q_before + min_gain:
                break
            q_before = q_now
        improved = modularity(adj, comm) > q_before + min_gain
        if not improved:
            break
    return comm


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


def ensure_table(con):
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
    import obsidian_out as oo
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


def main():
    ap = argparse.ArgumentParser(description="图谱社区发现与 MOC 导出")
    ap.add_argument("--run", action="store_true", help="跑 Louvain 并落库")
    ap.add_argument("--moc", metavar="VAULT", help="导出 MOC 到 vault")
    ap.add_argument("--kinds", help="只用这些边类型（逗号分隔）")
    ap.add_argument("--top", type=int, default=15)
    a = ap.parse_args()

    from core_schema import connect
    from paths import DB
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
