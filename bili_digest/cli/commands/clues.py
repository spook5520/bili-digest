"""clues —— 「我缺什么」：内容里提到但库里没有的 BV

这是本项目唯一能回答「我缺什么」的入口。
现有 19 个工具全是「我有什么」或「B站还有什么」，没有一个回答得了「我漏了什么」。

文献定位：这是图书馆学的 **collection gap analysis**（馆藏缺口分析），
不是 link prediction（那要先有 BV↔BV 的图），也不是 Swanson 的
undiscovered public knowledge（那是跨领域推理）。
文献自己点出的软肋：「Collection development is often **a series of educated guesses**」
—— 所以这里的输出是「候选 + 它为什么被提到」，不是「你缺这个」。

★ 判据按【来源分层】，不是按【被提到几次】。
  实测（2026-11-02，216084 块 / 555 个不同 BV）：
    「被 >= 3 个条目提到」只剩 1 个 —— 门槛用错了维度。
    因为 UP 的引用天然是单次的：一部翻唱引一个原曲、一期教程引一个配套课。
    「多次提到」只在观众刷屏时才满足，而那恰恰是最差的信号（推广、灌水）。
  按来源分：meta 130 个 · key_points 24 · summary 11 · comment 436 个。

  第 1 层 meta         UP 在简介/标题里主动引用的 —— 原曲、配套课、前置视频
  第 2 层 summary/key_points  提炼时提到的
  第 3 层 comment      观众发的 —— 需人工扫，且要能看出「疑似推广/灌水」

这正是文献里 citation context classification 说的：
引用不是布尔量，「在哪引、为什么引」决定它值多少。
同一条 BV 出现在 meta 和出现在评论区，信息量差一个数量级。
"""
import re
import sqlite3
import sys
from collections import defaultdict

BV_RE = re.compile(r"BV[0-9A-Za-z]{10}")

_TIER = {
    "meta": (1, "UP 主动引用"),
    "summary": (2, "提炼时提到"),
    "key_points": (2, "提炼时提到"),
    "insights": (2, "提炼时提到"),
    "seg_summary": (2, "提炼时提到"),
}

# 配套标志词 —— 用来从「同 UP 的另一期」里分出「配套课程/前置资料」。
#
# 实测代价（2026-11-02，抽 10 个第 1 层候选逐个 fetch 元数据）：
#   真该收（配套课程 / 原曲）     3 个  30%
#   看情况（同 UP 另一期，主题相关）5 个  50%
#   噪音（GB 素材 / 鬼畜）        2 个  20%
#   **同 UP 占 7/10 = 70%** —— 所以 clues 报的大多不是「外部缺口」，
#   而是「你收了这个 UP 的一期，没收他的其他期」。
#
# 但那 3 个「该收」的恰好也是同 UP 的（入门课引用的配套课），
# 所以不能一刀砍掉同 UP，要按标志词再分：
_PAIRED = ("配套", "资料", "上篇", "下篇", "前置", "课程", "完整版",
           "全集", "字幕版", "中字", "原曲", "本家", "原作", "出处")


def cmd_clues(a) -> None:
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB

    con = connect(DB)
    con.row_factory = sqlite3.Row

    limit = getattr(a, "limit", 40)
    tier = getattr(a, "tier", 0)      # 0 = 全部

    have = {r[0] for r in con.execute(
        "SELECT item_id FROM item WHERE platform='bilibili' AND item_id IS NOT NULL")}

    # bv -> {(item_uid, kind)}：同一 BV 在同一块里出现多次只算一次
    seen = defaultdict(set)
    scanned = 0
    for r in con.execute("SELECT item_uid, kind, text FROM content_block "
                         "WHERE text LIKE '%BV%'"):
        scanned += 1
        uid, kind = r[0], (r[1] or "?")
        for bv in set(BV_RE.findall(r[2] or "")):
            seen[bv].add((uid, kind))

    missing = {bv: v for bv, v in seen.items() if bv not in have}

    # ★ --export：把候选导出成可执行队列（2026-11-04 加）。
    #
    #   为什么：clues 一直给「要看它是什么：python -m bili_digest fetch BVxxx」，
    #   而第 1 层有 134 个候选 —— 手工复制 134 次不现实，于是这条「预测主动」
    #   的能力停在「给建议」这一步，从没变成「给队列」。
    #
    #   导出而非直接抓，是【可撤销】原则：导出一个文件，人看一眼再决定，
    #   而不是让一条命令直接对 134 个 BV 发起请求。
    _exp = getattr(a, "export", None)
    if _exp:
        _rows = []
        for _bv, _hits in sorted(missing.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            _ks = {k for _u, k in _hits}
            _t = 1 if "meta" in _ks else (
                2 if (_ks & {"key_points", "summary", "insights"}) else 3)
            if tier and _t != tier:
                continue
            _rows.append(_bv)
        with open(_exp, "w", encoding="utf-8", newline="\n") as _f:
            _f.write("\n".join(_rows) + "\n")
        print("导出 %d 个候选 BV -> %s" % (len(_rows), _exp))
        print("下一步（分批 30~40 个 —— Windows 命令行上限 8191 字符）：")
        print("  python -m bili_digest fetch " + " ".join(_rows[:5]) + " ...")
        con.close()
        return

    # 分层
    # 拿每个「提到它的条目」的标题，判两件事：是不是配套、是不是同 UP
    titles = {}
    for r in con.execute("SELECT uid, title, author_name FROM item"):
        titles[r[0]] = ((r[1] or ""), (r[2] or ""))

    # 库内已有的 UP（用来判「同 UP」）
    src_authors = {}

    tiers = defaultdict(list)
    for bv, pairs in missing.items():
        best = min((_TIER.get(k, (3, "观众/其它"))[0] for _, k in pairs), default=3)
        n_items = len({u for u, _ in pairs})
        tiers[best].append((bv, n_items, pairs))

    print("扫了 %d 块 · 出现 %d 个不同 BV · **不在库 %d 个**"
          % (scanned, len(seen), len(missing)))
    print()
    print("按来源分层（越靠上越可能是真缺口）：")
    for t in (1, 2, 3):
        if tiers[t]:
            label = {1: "meta — UP 主动引用", 2: "提炼时提到", 3: "观众/其它"}[t]
            print("   第 %d 层 %-22s %4d 个" % (t, label, len(tiers[t])))
    print()

    # ★ 同分时按 BV 排（2026-11-28）。只有 -y[1] 一个键时，同分的项保持 dict 插入顺序，
    #   而插入顺序取决于 content_block 的扫描顺序 —— 没有 ORDER BY，SQLite 每次可能不同。
    #   实测连跑三次 clues，前 5 条的第 5 位在 BV1v7Z3YVEC6 / BV1iifDYtEsP 之间摇摆，
    #   前 4 条顺序也在变。discover 按 maxItems=5 截断后算签名，集合一变签名就变，
    #   于是每 6 小时报一次几乎相同的候选。BV 是天然唯一键，用它把顺序钉死。
    show = [(t, x) for t in (1, 2, 3) if (tier in (0, t)) for x in sorted(tiers[t], key=lambda y: (-y[1], y[0]))]
    if not show:
        print("  这一层没有候选。")
        con.close()
        return

    cur = None
    for t, (bv, n_items, pairs) in show[:limit]:
        if t != cur:
            cur = t
            label = {1: "第 1 层 · UP 主动引用（最可能是真缺口）",
                     2: "第 2 层 · 提炼时提到", 3: "第 3 层 · 观众/其它（需人工扫，可能推广/灌水）"}[t]
            print("── %s ──" % label)
        kinds = "/".join(sorted({k for _, k in pairs}))
        src_uid = next(iter({u for u, _ in pairs}))
        src_title, src_author = titles.get(src_uid, ("", ""))
        # 不做自动「配套/同主题」标注 —— 试过，不成立：
        #   判据本想用「源条目标题里的标志词」（配套/上篇/前置…），
        #   但源标题本身往往没有这些字（「《春风来》翻唱」引的是原曲，标题里没「原曲」；
        #   「行为经济学-北大光华」引的是配套课，标题里没「配套」）。
        #   实测结果：所有候选都被标成「同主题另一期」，等于没分。
        #   所以改成「直接把源标题给人看」，由人判关系 —— 这比一个错的自动标签有用。
        print("  %s  %d 个条目提到 · 来源 %s" % (bv, n_items, kinds))
        if src_title:
            print("      被提到时所在的条目：%s" % src_title[:44])
        # 方向提示：源条目的标题若像「教程/入门/指南」，它引的很可能是配套或前置
        if src_title and any(w in src_title for w in ("教程", "入门", "指南", "第", "系列")):
            print("      （源是教程类 —— 它引的多半是配套课或前置资料，优先看）")
        print("      要看它是什么：python -m bili_digest fetch %s" % bv)

    print()
    print("这不是「B站上有、你没有」（那是 kb discover），")
    print("而是「**你自己的收藏指向了它、但你从没收藏**」。")
    print("输出是候选 + 来源，不是判决 —— 其中有一部分是你故意不收的。")
    con.close()
