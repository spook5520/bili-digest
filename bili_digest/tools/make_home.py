"""生成 _vault/_首页.md —— 打开 vault 就能看到东西，不需要先想起要搜什么

依据：Bergman 2021（n=250）—— 84% 的书签从未被重访，
而重访的 16% 里【只有 4% 是通过书签菜单到达的】，其余靠常驻可见的书签栏。
「Out of sight really is out of mind.」

本项目的访问路径几乎全是 kb_search —— 那属于「书签菜单」那一类，需要先想起。
这个首页是那个「常驻书签栏」。
"""
import sys


def main(out: str = "_vault/_首页.md") -> int:
    import sqlite3
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB

    con = connect(DB)
    con.row_factory = sqlite3.Row
    L = ["---", "type: home", "---", "", "# B站收藏知识库", ""]

    tot = con.execute("SELECT COUNT(*) FROM item WHERE platform='bilibili'").fetchone()[0]
    blk = con.execute("SELECT COUNT(*) FROM content_block").fetchone()[0]
    tx = con.execute(
        "SELECT COUNT(DISTINCT item_uid) FROM content_block "
        "WHERE kind IN ('subtitle','subtitle_seg')").fetchone()[0]
    L.append("> %d 条视频 · %d 个内容块 · %d 条有正文（%.0f%%）"
             % (tot, blk, tx, 100 * tx / max(1, tot)))
    L.append("")

    L += ["## 最近入库", ""]
    for r in con.execute(
            "SELECT title, item_id FROM item WHERE platform='bilibili' "
            "ORDER BY saved_at DESC LIMIT 6"):
        L.append("- [[%s]] · %s" % ((r["title"] or "")[:36], r["item_id"]))
    L.append("")

    L += ["## 你问得最多的", ""]
    rows = con.execute(
        "SELECT question, COUNT(*) n FROM query_log "
        "WHERE actor='unknown' OR actor IS NULL "
        "GROUP BY question ORDER BY n DESC LIMIT 6").fetchall()
    if rows:
        for r in rows:
            L.append("- %s · %d 次" % ((r["question"] or "")[:32], r["n"]))
    else:
        L.append("- （还没有查询记录）")
    L.append("")

    L += ["## 随便看看", ""]
    r = con.execute(
        "SELECT i.title, i.item_id FROM item i WHERE i.platform='bilibili' "
        "AND EXISTS(SELECT 1 FROM content_block cb WHERE cb.item_uid=i.uid "
        "AND cb.kind IN ('subtitle','subtitle_seg')) "
        "ORDER BY RANDOM() LIMIT 1").fetchone()
    if r:
        L.append("**%s** · %s" % ((r["title"] or "")[:40], r["item_id"]))
        L.append("")
        pk = con.execute(
            "SELECT text, offset_sec FROM content_block WHERE item_uid=? "
            "AND kind='subtitle_seg' ORDER BY LENGTH(text) DESC LIMIT 1",
            ("bilibili:" + r["item_id"],)).fetchone()
        if pk:
            m, s = divmod(int(pk["offset_sec"] or 0), 60)
            L.append("> `%02d:%02d` %s" % (m, s, " ".join((pk["text"] or "").split())[:100]))
    L.append("")

    # ★ 「同一件事的多期」（2026-11-04）—— Louvain 唯一做得到、而 MOC 做不到的事。
    #
    #   68 个 2~4 成员的社区里，61 个（90%）组内有 same_author / same_batch 边 ——
    #   那是「讲同一件事的 2~4 期」。而 MOC 按 topic 归、不看内容相似，结构上做不到。
    #
    #   实测样本（真好的）：
    #     某软件 vN 更新概览 + 该软件的第三方应用商店
    #     Keynote 做平面动画 + 6 个 Mac 使用技巧
    #     传送门2 搭网站 + 传送门必须弯曲重力 + 山脉生成器
    #
    #   ★ 判据必须严：第一版「组内有任一对同 UP 边」就收，5 组里只有 1 组真的好
    #     （3 条组里可能只有 2 条相关）。改成「组内【每一对】都要有强边」。
    L += ["## 同一件事的多期（Louvain 找到的）", ""]
    _strong_sql = ("SELECT 1 FROM edge WHERE kind IN ('same_author','same_batch') "
                   "AND ((src=? AND dst=?) OR (src=? AND dst=?)) LIMIT 1")
    _shown = 0
    for _p in con.execute("SELECT comm_id, COUNT(*) n FROM community "
                          "GROUP BY comm_id HAVING n BETWEEN 2 AND 3"):
        mem = [r["item_uid"] for r in con.execute(
            "SELECT item_uid FROM community WHERE comm_id=?", (_p["comm_id"],))]
        if len(mem) < 2:
            continue
        if not all(con.execute(_strong_sql, (a, b, b, a)).fetchone()
                   for i, a in enumerate(mem) for b in mem[i + 1:]):
            continue
        ts = []
        for u in mem[:3]:
            r = con.execute("SELECT title FROM item WHERE uid=?", (u,)).fetchone()
            if r and r["title"]:
                ts.append("[[%s]]" % r["title"][:30])
        if len(ts) >= 2:
            L.append("- " + " · ".join(ts))
            _shown += 1
        if _shown >= 5:
            break
    if _shown:
        L += ["", "*按「内容相似」聚出来的，不是按主题词 —— MOC 按 topic 归，做不到这件事。*"]
    L.append("")

    L += ["## 入口", "",
          "- [[_全部标签]] · 1701 个主题全在这里（MOC 只收成员 >= 3 的 101 个）",
          "- 笔记在 `B站/` 下，MOC 在 `_主题/` 下", ""]
    L += ["---", "",
          "*这个页面由 `bili_digest/tools/make_home.py` 生成。*",
          "*它的作用是让「打开 vault 就看到东西」成立 —— Bergman 2021 实测："
          "84% 的书签从未被重访，而重访的 16% 里只有 4% 是通过书签菜单到达的。*"]

    con.close()
    # 顺带把 Graph view 的显示配置也写上 —— 让「一条命令重建整份 vault 的可见层」成立。
    # 它不依赖 DB，但和首页同属「打开 vault 就能看到的东西」，放一起最省事。
    try:
        graph_config("_vault")
    except Exception:
        pass

    with open(out, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(L) + "\n")
    print("生成 %s · %d 行" % (out, len(L)))
    return 0




def graph_config(vault: str = "_vault") -> int:
    """把 Graph view 的显示配置写进 .obsidian/graph.json

    为什么需要这个函数：_vault/ 在 .gitignore 里（笔记是本地产物），
    所以 graph.json 的配置【只在本机】—— 换台机器重导一遍，
    图谱就回到默认的「一团灰点」，而没人会记得当初调过什么。

    配的是什么、为什么：
      colorGroups         MOC 金色 / 笔记灰色 —— 101 个 MOC 本来就是图谱骨架，
                          只是默认同色所以看不出来。这是唯一能做视觉分层的官方手段。
      showOrphans         false —— 248 个「入度 0」的节点在图上是飘着的点，没有信息。
      showArrow           已经是 false（Obsidian 默认）
      textFadeMultiplier  已经是 0（只显示大节点的名字）

    ⚠ 限制：Obsidian 运行时会在退出时把内存状态写回这个文件。
    所以要在【Obsidian 关闭时】跑，或者跑完重开一次。
    """
    import json
    from pathlib import Path as _P
    p = _P(vault) / ".obsidian" / "graph.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    g = {}
    if p.exists():
        try:
            g = json.loads(p.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            g = {}
    # ★ color 是 {a, rgb}，rgb 是【整数】（三个 8-bit 分量打包）：
    #     rgb = (r << 16) | (g << 8) | b
    #   而【不是】 {a, r, g, b} 三分量 —— 那个写法 Obsidian 不认，会静默不生效。
    #   依据：obsidian-typings 的 GraphColorAttributes 类型定义。
    def _rgb(r, g, b):
        return (r << 16) | (g << 8) | b
    # ★ 按 evidence_basis 上色，而不是按 MOC / 笔记（2026-11-04 改）。
    #
    #   为什么改：search 已经排除了 MOC（默认只显示笔记层），
    #   而那两层配色里有一半是给 MOC 的 —— 它压根不显示，配色永远不生效。
    #
    #   而「按 evidence_basis 上色」才是【有信息的分层】：
    #     mixed          有正文也有评论      -> 绿（摘要有原话支撑）
    #     comment-only   只有评论            -> 灰（摘要从观众评论推的）
    #     none           什么素材都没有      -> 红（空壳）
    #   一眼看出「哪一片的摘要不可靠」—— 比「哪个是 MOC」有用得多。
    g["colorGroups"] = [
        {"query": '[evidence_basis:mixed]',
         "color": {"a": 1, "rgb": _rgb(80, 180, 120)}},
        {"query": '[evidence_basis:comment-only]',
         "color": {"a": 1, "rgb": _rgb(140, 145, 155)}},
        {"query": '[evidence_basis:none]',
         "color": {"a": 1, "rgb": _rgb(210, 90, 90)}},
    ]
    g["collapse-color-groups"] = False
    g["showOrphans"] = False
    g.setdefault("showArrow", False)
    g.setdefault("textFadeMultiplier", 0)

    # ★ 默认只显示笔记层（2026-11-04，依据实测）。
    #
    #   四条实测把「图谱难看」定位得很清楚：
    #     连通分量       2 个，最大 1373（99.9%）  -> 没有孤岛把视野切开
    #     聚类系数       0.189（社交网络常 0.5+）  -> 不是「几个清晰社群」，是「一片均匀的网」
    #     度偏度         11.14                    -> 重尾：几个巨大中心 + 一堆单腿悬挂
    #     2 跳邻居       P50 76 · P90 419 · 均值 166
    #
    #   而 Obsidian 的局部图谱默认就是 2 跳 —— 166 个点画在 1000px 画布上，
    #   每点约 60px²，**那是物理上画不下，调参数解决不了**。
    #
    #   排除 MOC 之后：
    #                  边     1跳 P50   2跳 P50   2跳 P90
    #     含 MOC      4642      5         76        419
    #     排除 MOC    2097      3         12         20
    #   -> 2 跳 P50 从 76 降到 12（减 84%），P90 从 419 降到 20（减 95%）
    #
    #   而「只留相关笔记」这一层唯一健康：偏度 1.22（近正态），
    #   对比现状 11.14 / 只留主题 11.56。
    #   注意「只留主题」聚类系数是 0.0000 —— 它不是网络是星形，
    #   看着干净但只告诉你「属于哪类」，不告诉你「哪些笔记相似」。
    g["search"] = "-path:_主题"

    # 拉开距离：250 -> 400。它直接减少交叉、稀释中心区 ——
    # 而你这张图的问题是「中心密集 + 边缘悬挂」，不是「节点太多」。
    g["linkDistance"] = 400
    p.write_text(json.dumps(g, ensure_ascii=False, indent=2), encoding="utf-8")
    print("写入 %s" % p)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "_vault/_首页.md"))