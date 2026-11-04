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

    # 顺带把 Graph view 的显示配置也写上 —— 让「一条命令重建整份 vault 的可见层」成立。
    # ★ 在 con.close() 之前调（2026-11-04）：社区着色要查 community 表，
    #   而此前 con 已经关了 —— 于是 colorGroups 只会写出 MOC + 灰两组，
    #   图谱看起来仍是单色。
    # ★ 不要 except: pass（2026-11-04）。
    #
    #   实测踩到：这里原本是 `except Exception: pass`，于是 graph_config 抛了什么
    #   完全看不见 —— graph.json 停在上一版（3 组 evidence_basis 配色），
    #   而我以为「跑过 make_home 就更新了」。
    #   **那是静默失败的又一次：异常被吞掉，产物看起来「还在」。**
    try:
        _n = graph_config("_vault", con=con)
        print(f"  图谱配置：{_n} 组颜色 → _vault/.obsidian/graph.json")
    except Exception as _e:
        print(f"  [!] 图谱配置失败：{type(_e).__name__}: {_e}")
        raise
    con.close()

    with open(out, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(L) + "\n")
    print("生成 %s · %d 行" % (out, len(L)))
    return 0




def graph_config(vault: str = "_vault", con=None) -> int:
    """把 Graph view 的显示配置写进 .obsidian/graph.json

    为什么需要这个函数：_vault/ 在 .gitignore 里（笔记是本地产物），
    所以 graph.json 的配置【只在本机】—— 换台机器重导一遍，
    图谱就回到默认的「一团灰点」，而没人会记得当初调过什么。

    ★ 2026-11-04 重写。此前两个设定让图谱失去结构：

      search="-path:_主题"   把 101 个 MOC 排除了 —— 而 MOC 是图谱的枢纽。
                             Obsidian 的节点大小按【连线数】算，MOC 本来会自然变大，
                             但被排除后图上只剩 1,282 个叶子节点，
                             于是看起来是「一堆孤立的点」。

      colorGroups 按 evidence_basis  —— 那表达的是【证据类型】不是【知识结构】。
                             而它只有 4 个值，其中 comment-only(540) + none(313)
                             = 67% 是灰和红，于是图谱看上去就是双色。

    现在：
      search              只排 _全部标签（纯索引页，没有语义）
      colorGroups         MOC 一色 + 前 8 个社区各一色 + 其余灰
                          社区来自 community 表（104 个簇，前 8 个覆盖 41%），
                          而 rep_terms 是人可读的（「科普」「效率工具」「安卓逆向」）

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
    def _rgb(r, gn, b):
        return (r << 16) | (gn << 8) | b

    PALETTE = [_rgb(0x3b, 0x82, 0xf6),   # 蓝
               _rgb(0x10, 0xb9, 0x81),   # 青绿
               _rgb(0xf5, 0x9e, 0x0b),   # 琥珀
               _rgb(0xef, 0x44, 0x44),   # 红（社区用，不是 error 语义）
               _rgb(0x8b, 0x5c, 0xf6),   # 紫
               _rgb(0x06, 0xb6, 0xd4),   # 天蓝
               _rgb(0x84, 0xcc, 0x16),   # 黄绿
               _rgb(0xf9, 0x72, 0xb6)]   # 粉

    groups = []
    # ① MOC 一色 —— 它是骨架，要能从一堆叶子里一眼认出来
    groups.append({"query": "path:_主题",
                   "color": {"a": 1, "rgb": _rgb(0xd4, 0xa0, 0x17)}})

    # ② 前 8 个社区各一色
    labels = []
    if con is not None:
        try:
            rows = list(con.execute(
                "SELECT comm_id, MAX(size) sz, MAX(rep_terms) rt FROM community "
                "WHERE size >= 20 GROUP BY comm_id ORDER BY sz DESC LIMIT 8"))
        except Exception:
            rows = []
        for i, (cid, sz, rt) in enumerate(rows):
            try:
                terms = json.loads(rt or "[]")
            except Exception:
                terms = []
            labels.append((cid, terms[0] if terms else "", sz))
            groups.append({"query": "[community:%s]" % cid,
                           "color": {"a": 1, "rgb": PALETTE[i % len(PALETTE)]}})

    # ③ 其余淡灰
    groups.append({"query": "", "color": {"a": 1, "rgb": _rgb(0x6b, 0x72, 0x80)}})

    g["colorGroups"] = groups
    # 只排 _全部标签（纯索引页，1,200 行链接会把图谱糊成蜘蛛网）
    g["search"] = "-path:_全部标签"
    # 显示孤立点 —— 334 个 size=1 的条目正是「收了但没连上任何主题」的信号，
    # 藏起来等于把它抹掉。它们该被看见，因为那是【该补什么】的线索。
    g["showOrphans"] = True
    g.setdefault("showArrow", False)
    g.setdefault("textFadeMultiplier", 0)
    g.setdefault("nodeSizeMultiplier", 1.0)
    g.setdefault("lineSizeMultiplier", 1.0)
    g.setdefault("linkDistance", 250)

    p.write_text(json.dumps(g, ensure_ascii=False, indent=2), encoding="utf-8")
    for cid, lab, sz in labels:
        print("    社区 %-4s %-14s %3d 条" % (cid, lab, sz))
    return len(groups)


def graph_config_layer(vault: str = "_vault", layer: str = "net") -> int:
    """切 Graph View 的【层】—— net（网状）/ tree（层级）/ both

    为什么需要两套（2026-11-04 实测）：

      本项目图谱的度数：
        MOC 节点（101 个）   中位 7 · 均值 26.9 · P90 75 · max 238
        笔记节点（1266 个）  中位 4 · 均值 5.0  · P90 9  · max 17
      **差 5.4 倍（均值）/ 14 倍（P90）** —— 层级【已经存在】，它是 hub-and-spoke。

      边类型：MOC-笔记 2,313（53%）· 笔记-笔记 2,011（46%）· MOC-MOC 202（5%）
      **53:46 那已经是混合结构** —— 不需要新建机制，需要的是让两层各自可读。

      问题：Obsidian 全局图所有节点同大同粗，于是「连 26.9 条的 MOC」与
      「连 4 条的笔记」画在同一画布上 —— 视线被 5 个巨枢纽吸走，笔记层糊成背景。
      **那不是结构不好，是一个视图承担了两种阅读任务。**

    三档：
      net   search=-path:"_主题"   只看网状（1,266 笔记 + 2,011 边，平均度约 3.2）
      tree  search=path:"_主题"    只看层级（101 MOC + 202 条 MOC-MOC 边）
      both  不筛（两层压平，就是现在的样子）

    ⚠ 要在 Obsidian 关闭时跑，否则它退出时会把内存状态写回。
    """
    import json
    from pathlib import Path as _P
    p = _P(vault) / ".obsidian" / "graph.json"
    if not p.exists():
        return 0
    try:
        g = json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return 0
    _S = {
        "net": '-path:"_主题" -path:_全部标签',
        "tree": 'path:"_主题"',
        "both": "-path:_全部标签",
    }
    if layer not in _S:
        raise SystemExit("layer 只能是 net / tree / both")
    g["search"] = _S[layer]
    # ★ 密度三参数（2026-11-04 加）。
    #
    #   实测这份 graph.json 是 repelStrength=20 / scale=0.1635 / showOrphans=True ——
    #   **scale 0.16 意味着整个图被缩到 16%，42 万个像素都挤在一个小圈里。**
    #   那不是「节点多」，是「缩太小 + 斥力太弱」。
    #
    #   而 Obsidian 的 repelStrength 范围是 0~100（默认 10），
    #   对本库 1,403 个节点该给 60；scale 该回到 0.5 以上；孤岛默认不画。
    g["repelStrength"] = 60
    g["scale"] = 0.6
    g["showOrphans"] = False
    # local graph：实测 2 跳在本库是 P50 92 / P90 431 个节点，没法读；1 跳约 6.75 个
    g["localJumps"] = 1
    p.write_text(json.dumps(g, ensure_ascii=False, indent=2), encoding="utf-8")
    print("  图谱视图 -> %s（search=%s）" % (layer, g["search"]))
    return 1

