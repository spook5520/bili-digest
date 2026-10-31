#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""harvest —— 从产出反推缺口：产出启发项目，而不是只被项目生成

为什么单独一层
    现有的分析都在看【库】：health 查一致性、flywheel 查失败模式、
    eval 查检索质量。它们回答「已抓到的这些，处理得好不好」。

    但还有一类问题只有【产出】才看得见：

      某个主题只有 3 个成员        → 这个方向内容太薄，值得专门去抓
      某条笔记没有任何双链          → 它在图里是孤点，进不了任何路径
      某主题下空壳占比过半          → 视频收了但没内容，白占位
      只有极少数笔记有手写批注      → 人没在用，说明产出没进入日常

    这些不是「数据坏了」，也不是「检索不准」，而是
    **「这个知识库的形状不对」** —— 只能从 MOC / 图谱 / 覆盖度的结构里看出来。

    同类项目的做法是让 AI 每天主动刷一轮去找内容（dsh-bili-scroll 的
    「每天替你刷一轮」）。那条路烧 token，本项目不走；但它的闭环思路可以借：
    **让产出告诉我们该补哪里**，而不是让 AI 漫无目的地找。

判据
    全部基于库内已有数据（topic_member / edge / lifecycle / annotation），
    零 token。产出文件本身不读 —— 它们随时可从库重建，读库更可靠。
"""

import sys
from collections import defaultdict

from bili_digest import paths
from bili_digest.paths import DB


def _tok_any(text: str) -> set:
    """把主题名分词（与问题池比对用）—— 走 agenda 的同一个分词器"""
    try:
        from bili_digest.quality.agenda import _tokens
        return _tokens(text or "")
    except Exception:
        return set(text or "")


def gaps(con, thin_topic: int = 5, min_empty_ratio: float = 0.5) -> list:
    """从结构里找缺口，返回 [{kind, what, why, hint}]"""
    out = []

    # ⓪ 先看「有没有资格谈补内容」
    #
    # 这条是踩出来的：harvest 报「R星 只差 1 条」，我拿它去 kb discover 搜索，
    # 项目自己的护栏直接拦下 —— 592 条空壳未抓时拒绝发现新内容，
    # 提示「收集不处理是 PKM 反模式」。
    #
    # 护栏是对的。所以 harvest 的建议必须带上这个前提：手里还有一大堆积压时，
    # 「再抓新主题」不是下一步，「先把已有的抓完」才是。否则它就变成
    # 鼓励囤积的工具 —— 正好是它想解决的问题。
    try:
        total = con.execute("SELECT COUNT(*) FROM item").fetchone()[0]
        empty = con.execute(
            "SELECT COUNT(*) FROM item i WHERE NOT EXISTS("
            "  SELECT 1 FROM content_block cb WHERE cb.item_uid=i.uid)").fetchone()[0]
        if total and empty / total > 0.25:
            out.append({
                "kind": "先清积压",
                "what": "%d/%d 条还没有任何内容（%.0f%%）"
                        % (empty, total, 100.0 * empty / total),
                "why": "下面所有「该补哪个主题」的建议都建立在「已有内容处理完」之上。"
                       "积压过半时再去找新主题，就是收集不处理 —— 项目自己的 "
                       "discover 护栏也会拦（它的原话：PKM 的典型反模式）",
                "hint": "下面三条是结构观察，不是马上要做的动作",
                "action": "python -m bili_digest.ingest.batch_refine --order empty",
            })
    except Exception:
        pass

    # ① 差一点成型 —— 但只报【与问题池相关】的那些
    #
    # 第一版只按「成员数 = 阈值-2 ~ 阈值-1」筛，报了 14 个（Any Austin / GTA /
    # KernelSU / R星 / 历史考据 / 大语言模型…）。被问了一句「R星 你觉得有必要补吗」
    # 才反应过来：**那是个形式指标，不是价值指标。**
    #
    # 用户只收藏了 4 条 R星，说明他本来就不太关注这个方向；问题池里也没有相关
    # 问题。补到 5 条唯一的后果是「MOC 里多一个看起来立住的节点」—— 为了图谱
    # 好看而囤积内容，正是这个项目一直在反对的事。
    #
    # 修法：加一条硬约束 —— 该主题至少要和一个开放问题沾边（词面有交集），
    # 或者该主题下已有内容的质量明显偏高（平均块数 >= 30）。两者都不满足的，
    # 无论差几条都不报。
    try:
        # 问题池的词面集合
        qwords = set()
        try:
            from bili_digest.quality.agenda import _tokens
            for (_qid, q) in con.execute(
                    "SELECT id, question FROM open_question WHERE status='open'"):
                qwords |= _tokens(q)
        except Exception:
            pass

        rows = con.execute(
            "SELECT m.topic, COUNT(*) c, "
            "  (SELECT AVG(n) FROM (SELECT COUNT(*) n FROM content_block cb "
            "     JOIN topic_member m2 ON m2.item_uid=cb.item_uid "
            "     WHERE m2.topic=m.topic GROUP BY cb.item_uid)) avg_blocks "
            "FROM topic_member m GROUP BY m.topic HAVING c BETWEEN ? AND ? "
            "ORDER BY c DESC, m.topic",
            (max(2, thin_topic - 2), thin_topic - 1)).fetchall()

        # ★ 只认「与开放问题相关」一个理由。
        #
        # 第一版还加了「内容厚（平均块数 >= 30）」当第二个理由，结果 14 个全部
        # 命中 —— 因为任何有字幕的视频平均都有 100+ 块，30 的门槛形同虚设。
        # 更根本的是：**「内容厚」不是补内容的理由**，它说明这块已经够好了。
        # 判据写错方向，等于把噪音包装成建议。
        keep = []
        for t, c, _avg_b in rows:
            if qwords & _tok_any(t):
                keep.append((t, c, "与问题相关"))
        if keep:
            out.append({
                "kind": "值得补的主题",
                "what": "%d 个主题差 1~2 条，且【有理由】补" % len(keep),
                "why": "光「差几条」不算理由 —— 补齐只是让 MOC 好看。"
                       "这里只留两种：与开放问题沾边的，或该主题下内容本身很厚的",
                "hint": "、".join("%s(%d,%s)" % x for x in keep[:6]),
                "action": "这些主题的关键词值得去 B站搜；其余「差一条」的主题忽略即可",
            })
        elif rows:
            out.append({
                "kind": "薄主题（不建议补）",
                "what": "%d 个主题差 1~2 条，但没有一个值得补" % len(rows),
                "why": "它们与开放问题都没有交集。补到 5 条的唯一后果是"
                       "MOC 里多一个看起来立住的节点 —— 为了图谱好看而囤积内容，"
                       "正是这个项目一直在反对的事",
                "action": "忽略。想要这些方向的内容，先在 kb question --add 里登记问题",
            })
    except Exception:
        pass

    # ② 没有边的笔记：在图里是孤点
    try:
        n = con.execute(
            "SELECT COUNT(*) FROM item i WHERE NOT EXISTS("
            "  SELECT 1 FROM edge e WHERE e.src=i.uid OR e.dst=i.uid)"
        ).fetchone()[0]
        tot = con.execute("SELECT COUNT(*) FROM item").fetchone()[0]
        if n:
            out.append({
                "kind": "孤立笔记",
                "what": "%d/%d 条没有任何图谱边" % (n, tot),
                "why": "Graph View 里是孤点，既进不了主题聚类也不会被「相关笔记」带到",
                "hint": "多半是没提炼（无 topics 就进不了 shared_topic）或没同批/同 UP",
                "action": "kb derive --limit N 给它们提炼，topics 一有，边就自动接上",
            })
    except Exception:
        pass

    # ③ 主题下的空壳占比：收了视频但没内容
    try:
        rows = con.execute("""
            SELECT m.topic, COUNT(*) n,
                   SUM(CASE WHEN NOT EXISTS(SELECT 1 FROM content_block cb
                        WHERE cb.item_uid=m.item_uid) THEN 1 ELSE 0 END) e
            FROM topic_member m GROUP BY m.topic HAVING n >= 4""").fetchall()
        bad = [(t, n, e) for t, n, e in rows if n and e / n >= min_empty_ratio]
        if bad:
            bad.sort(key=lambda x: -x[2] / x[1])
            out.append({
                "kind": "主题空壳",
                "what": "%d 个主题里过半成员没有内容" % len(bad),
                "why": "标题收了、视频没抓，MOC 列出来点开是空的 —— 比没收录更差",
                "hint": "最重的：" + "、".join("%s(%d/%d)" % (t, e, n) for t, n, e in bad[:4]),
            })
    except Exception:
        pass

    # ④ 批注覆盖：人有没有在用产出
    try:
        n = con.execute("SELECT COUNT(DISTINCT item_uid) FROM annotation").fetchone()[0]
        tot = con.execute(
            "SELECT COUNT(*) FROM item WHERE EXISTS("
            "  SELECT 1 FROM content_block cb WHERE cb.item_uid=item.uid)").fetchone()[0]
        if tot and n / tot < 0.05:
            out.append({
                "kind": "批注稀薄",
                "what": "%d/%d 条有手写批注（%.1f%%）" % (n, tot, 100.0 * n / tot),
                "why": "产出没进入日常 —— 人写的判断是最有价值的信号，没有它"
                       "「输出决定输入」那条闭环就转不起来",
                "hint": "kb annotate --add <uid> \"…\" 先写几条试试",
            })
    except Exception:
        pass

    return out


def render(items: list) -> list:
    if not items:
        return ["", "  ✓ 结构上看不出明显缺口", ""]
    L = ["", "  ── 产出侧缺口（结构诊断）─────────────────", ""]
    for i, x in enumerate(items, 1):
        L.append("  [%d] %s：%s" % (i, x["kind"], x["what"]))
        L.append("      为什么算缺口：%s" % x["why"])
        if x.get("hint"):
            L.append("      → %s" % x["hint"])
        if x.get("action"):
            L.append("      ▶ 可做：%s" % x["action"])
        L.append("")
    return L


def main():
    import argparse
    import sqlite3
    paths.enable_utf8_stdout()
    ap = argparse.ArgumentParser(description="从产出结构反推缺口")
    ap.add_argument("--thin", type=int, default=5, help="主题少于几条算薄（默认 5）")
    a = ap.parse_args()
    con = sqlite3.connect(str(DB))
    con.row_factory = sqlite3.Row
    for ln in render(gaps(con, thin_topic=a.thin)):
        print(ln)
    return 0


if __name__ == "__main__":
    sys.exit(main())
