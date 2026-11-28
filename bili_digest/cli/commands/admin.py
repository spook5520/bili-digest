#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""管理类命令：建库 / 屏蔽 / 分级 / 提问 / 采纳 / 批注 / 索引 / 权重"""

import argparse
import json
import sqlite3
import sys
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass


# 必须先导入 paths：模块分目录后，是它把 8 个子目录挂上 sys.path 的。
# 少了这一行，下面的 `import core_schema` 之类的短名导入会解析不到
# （实测报 ModuleNotFoundError: No module named 'core_schema'）。
from bili_digest import paths  # noqa: F401  （导入即生效，不需要它的名字）

from bili_digest.schema import core_schema as cs
from bili_digest.quality import lifecycle as lc
from bili_digest.retrieve import rag_core as rc
from bili_digest.paths import source_key, bili_uid
from bili_digest import paths as cs_paths
from bili_digest.schema.core_schema import (BLOCK_KINDS, TIER_CACHE, TIER_KNOWLEDGE,
                         TIER_RAW, connect)

DEFAULT_DB = str(cs_paths.DB)
DEFAULT_VEC = str(cs_paths.VEC)

from bili_digest.cli.helpers import db_of, _as_uid


def cmd_why(a) -> None:
    """解释某条为什么是这个分级 —— 因子分解 + 关键维度

    为什么需要：score_from_prefetch 一直返回 factors（每个因子乘权重后的贡献），
    但没有任何命令暴露它 —— 分级结果看得见，原因看不见。Scorer 上那个
    top_factors()（贡献最大的 n 个）零调用，是同一个缺口的另一半。
    """
    from bili_digest.quality import lifecycle as lc
    con = db_of(a)
    uid = _as_uid(a.uid)
    # 用 score_from_prefetch 而不是 score_item —— 后者是旧的逐条实现，不返回 factors。
    # lifecycle 里两套打分并存（旧的单条查、新的批量预取），只有新的带因子分解。
    item = con.execute("SELECT * FROM item WHERE uid=?", (uid,)).fetchone()
    if not item:
        print("  没有这条：%s" % uid)
        con.close()
        return
    _d = {k: item[k] for k in item.keys()}
    try:
        s = lc.score_from_prefetch(_d, lc._prefetch(con), lc.load_blocklist(con))
    except Exception:
        s = lc.score_item(con, uid)
    if not s:
        print("  没有这条：%s" % uid)
        con.close()
        return
    # tier 在 lifecycle 表上，不在 item —— 两表 join
    row = con.execute(
        "SELECT l.tier, i.title FROM item i "
        "LEFT JOIN lifecycle l ON l.item_uid=i.uid WHERE i.uid=?", (uid,)).fetchone()
    print("  %s" % ((row["title"] or "")[:60] if row else ""))
    print("  分级 %-10s 得分 %.4f" % (row["tier"] if row else "?", s["score"]))
    print()
    print("  %-14s %8s %8s %8s" % ("因子", "权重", "取值", "贡献"))
    for name, w, v, c in sorted(s.get("factors") or [], key=lambda x: -abs(x[3])):
        print("  %-14s %8.4f %8.4f %+8.4f" % (name, w, v, c))
    print()
    for k in ("density", "quality", "freshness", "source", "cps", "ttl"):
        if k in s:
            print("  %-12s %s" % (k, s[k]))
    if s.get("blocked"):
        print("  屏蔽：%s" % s.get("block_reason"))
    con.close()

def cmd_harvest(a) -> None:
    """从产出结构反推缺口（选题 / 孤立笔记 / 批注覆盖）

    与 kb health 的分工：health 查「已抓的数据一致不一致」，
    harvest 查「这个知识库的形状对不对」—— 后者只有产出侧看得见。
    """
    from bili_digest.quality import harvest as _hv
    from bili_digest.cli import exit_codes as EC
    con = db_of(a)
    gaps = _hv.gaps(con, thin_topic=a.thin)
    for ln in _hv.render(gaps):
        print(ln)
    # harvest 只有「有建议 / 没有」两态，没有 FAIL；用 3 而不是 1，
    # 因为 1 已经被「命令没跑成」占用（见 cli/exit_codes.py）
    return EC.WARN if gaps else EC.OK

def cmd_bases(a) -> None:
    """生成 Obsidian Bases 视图（表格 + 图谱）

    与 kb moc 的分工：MOC 是【写死的导航页】（主题 → 成员，人读）；
    Bases 是【可查询的数据视图】（按属性筛选/分组/着色，机器算）。
    两者不冲突 —— 前者给结构，后者给筛法。
    """
    from bili_digest.output import bases as _b
    p = _b.write(a.vault, a.name)
    print("  已写入 %s" % p)
    print("  表格视图 Obsidian 内置即可用；图谱视图需社区插件 Base Graph")

def cmd_selfheal(a) -> None:
    """自愈：发现 → 动作 → 执行 → 验证（MAPE 的 Plan + Execute）

    为什么不并进 health：health 只读不写（秒级、随时可跑），自愈会改数据。
    分开能让「看状态」与「动数据」两件事各有明确的心理预期。
    """
    from bili_digest.quality import selfheal as _sh
    # 只调 run() —— 流程与 python -m bili_digest.quality.selfheal 完全同一份实现
    rc = _sh.run(dry=getattr(a, "dry", False),
                 allow_llm=getattr(a, "allow_llm", False),
                 yes=getattr(a, "yes", False))
    if rc:
        raise SystemExit(rc)

def cmd_moc(a) -> None:
    """为主题生成 MOC 枢纽笔记（Obsidian Graph View 的星形中心）

    视频笔记之间互链形成的是「点对点」的网；真正的知识网络是
    「视频 → 主题 → 另一个视频」。要让 Graph View 出现后一种形状，
    必须有主题节点 —— 就是 MOC。
    """
    from bili_digest.output import obsidian_out as oo
    con = db_of(a)
    # ★ 先从 derived.topics 重建 topic_member（2026-11-04 加）。
    #
    #   为什么必须：write_moc 从 topic_member 读成员，而那张表是
    #   derived.topics 的【副本】—— 新提炼的条目不会自动进去。
    #
    #   实测踩到：刚提炼了 23 个孤岛，derived 有 topics 了，
    #   而 topic_member 里它们是 0 —— 于是 moc 跑完孤岛一个没少（224）。
    #   手动 rebuild_entity 之后 -> 4155 行（+159）-> 孤岛 224 -> 207。
    #
    #   那又是「同一事实两处表示，只有一处被维护」：derived.topics 是源，
    #   topic_member 是派生物，而派生物没有在生成它的命令里被重建。
    try:
        from bili_digest.distill import topics as _tp
        _r = _tp.rebuild_entity(con)
        print("  topic_member 重建：%d 条成员（%d 个主题）" % (_r["members"], _r["topics"]))
    except Exception as _e:
        print("  [!] topic_member 重建失败：%s: %s" % (type(_e).__name__, _e))
    r = oo.write_moc(con, a.vault, min_members=a.min_members)
    print(f"  生成 {r['written']} 个主题笔记（成员 >= {a.min_members}）→ {a.vault}/_主题/")
    for t, c in list(r["topics"].items())[:12]:
        print(f"    {t:<20} {c} 条")
    if r["written"]:
        print()
        print("视频笔记的「主题」段会链到这些节点 —— 用 kb note 重新导出即可生效")


def cmd_init(a) -> None:
    con = db_of(a)
    mode = cs.ensure_fts(con)
    print(f"  已建库 {a.db}")
    print(f"  schema v{cs.SCHEMA_VERSION}  FTS 方案 {mode}"
          f"（jieba {'可用' if cs.has_jieba() else '缺失，已退到 trigram'}）")
    con.close()


def cmd_block(a) -> None:
    con = db_of(a)
    if a.action == "add":
        cs.add_block_rule(con, a.kind, a.value, a.label, a.reason)
        con.commit()
        print(f"  已加屏蔽 {a.kind}:{a.value}"
              f"{' (' + a.label + ')' if a.label else ''}")
        print("  提示：跑 `kb.py retier --apply` 让已入库内容也生效")
    elif a.action == "rm":
        cur = con.execute("DELETE FROM blocklist WHERE kind=? AND value=?",
                          (a.kind, a.value))
        con.commit()
        print(f"  已删 {cur.rowcount} 条规则")
    elif a.action == "list":
        rules = cs.load_blocklist(con)
        for kind in BLOCK_KINDS:
            items = rules[kind]
            if items:
                print(f"  [{kind}] {len(items)} 条")
                for e in items[:20]:
                    print(f"      {e['value']}"
                          f"{'  ' + e['label'] if e['label'] else ''}")
    con.close()


def cmd_retier(a) -> None:
    con = db_of(a)
    r = lc.sweep(con, apply=a.apply)
    print(f"  扫描 {r['total']} 条")
    for t, n in sorted(r["by_tier"].items(), key=lambda x: -x[1]):
        print(f"    {t:<12} {n}")
    if a.expire:
        e = lc.expire(con, apply=a.apply)
        print(f"  TTL 到期 {e['expired']}  容量淘汰 {e['evicted']}  "
              f"事后屏蔽 {e['blocked_knowledge']}")
    print("  演练模式；加 --apply 生效" if not a.apply else "  已生效")
    con.close()


def cmd_question(a) -> None:
    """待验证问题的池子 —— 由 `kb.py synth --questions` 产出，人来标记已解决

    为什么该有独立入口（一次博弈论审视的结论）：
      审视「哪些机制输入为零」时发现 open_question 一直是空的。
      查原因：annotate.py 的注释写着「由 synthesize --questions 产出」，
      但 synthesize 实际只写 synthesis 表 —— 承诺的路径没接上，成了死表。
      三种「零输入」的原因不同，解法也不同：
        open_question  【没有入口】→ 补入口（本条）
        blocklist      有入口但没用 → 那是选择，不是缺陷
        mark           刚建 → 等积累
    """
    con = db_of(a)
    from bili_digest.distill import annotate
    annotate.ensure_table(con)

    if getattr(a, "from_log", False):
        # ★ 问题池的第三个来源：人反复在问什么。
        #
        # 前两个来源都有局限：人手想（想不全）、LLM 从已有材料推（问不出
        # 「我该抓什么」，因为它只看得见已抓到的）。而 query_log 里躺着
        # 真实的使用痕迹 —— 实测 140 次查询里「安卓逆向 hook」问了 35 次、
        # 「Frida」14 次、「Frida hook 怎么用」13 次。
        from bili_digest.quality import agenda as _ag
        items = _ag.suggest_from_log(con, min_times=getattr(a, "min_times", 3))
        for ln in _ag.render_suggest(items):
            print(ln)
        con.close()
        return

    if getattr(a, "add", None):
        # ★ 手动登记长期问题 —— 这是「输出决定输入」的入口。
        #
        # 此前 open_question 只能由 synth --questions 由 LLM 从材料里推。
        # 但费曼那套「12 个最爱问题」的主语是【人】：脑中常备 12 个最想解决的
        # 问题，捕捉时拿它们对照。LLM 从已有材料推出来的问题，恰恰回答不了
        # 「我该抓什么」—— 因为它只看得见已经抓到的东西。
        #
        # 来源：库内一期批判「第二大脑」概念的视频（讲《Building a Second Brain》
        # 那本书）的提炼。它的核心论点是：只把「以后可能有用」的东西存下来，
        # 而没有对应的具体项目，那和留在原处没有区别。它给的解法是费曼的
        # 「常备若干个最想解决的问题」。
        cur = con.execute(
            "INSERT INTO open_question(item_uid, question, how, status, created_at) "
            "VALUES(NULL, ?, '用户登记（长期问题）', 'open', ?)",
            (a.add.strip(), int(__import__("time").time())))
        con.commit()
        print(f"  ✓ 已登记问题 #{cur.lastrowid}：{a.add.strip()[:60]}")
        print("    之后 kb ingest 收尾会拿新抓的内容对照它")
        con.close()
        return

    if a.resolve or a.drop:
        qid = a.resolve or a.drop
        st = "answered" if a.resolve else "dropped"
        cur = con.execute("UPDATE open_question SET status=? WHERE id=?", (st, qid))
        con.commit()
        if cur.rowcount:
            print(f"  ✓ 问题 #{qid} → {st}")
        else:
            print(f"  没有 #{qid}")
        con.close()
        return

    rows = con.execute("""SELECT id,question,how,status,created_at FROM open_question
                          ORDER BY CASE status WHEN 'open' THEN 0 ELSE 1 END, id""").fetchall()
    if not rows:
        print("  问题池是空的。先跑 kb.py synth --questions 产出一批待验证问题。")
        con.close()
        return
    open_n = sum(1 for r in rows if r["status"] == "open")
    print(f"  待验证问题 {len(rows)} 个（未解决 {open_n}）\n")
    for r in rows:
        mark = {"open": "·", "answered": "✓", "dropped": "×"}.get(r["status"], "?")
        print(f"  {mark} #{r['id']:<4} {r['question'][:76]}")
        if a.verbose and r["how"]:
            print(f"        为什么现有材料答不了: {r['how'][:70]}")
    print(f"\n  标记已解决: kb.py question --resolve <id>")
    print(f"  放弃:       kb.py question --drop <id>")
    con.close()


def cmd_mark(a) -> None:
    """给条目打/去「重要」标记 —— marked 维度（权重 0.20）的写入路径"""
    from bili_digest.quality import lifecycle as lc
    con = db_of(a)
    uid = _as_uid(a.uid)
    row = con.execute("SELECT item_id,title FROM item WHERE uid=?", (uid,)).fetchone()
    if not row:
        print(f"  库里没有 {uid}")
        con.close()
        return
    before = lc.score_item(con, uid)["score"]
    lc.set_mark(con, uid, a.name, not a.off)
    after = lc.score_item(con, uid)["score"]
    act = "取消" if a.off else "打上"
    print(f"  {act}「{a.name}」标记: {row['item_id']}  {str(row['title'])[:40]}")
    print(f"  分数 {before:.3f} → {after:.3f}（{after - before:+.3f}）")
    print(f"  提示：跑 kb.py retier --apply 才会写进 lifecycle 表")
    con.close()


def cmd_pick(a) -> None:
    """记一次「采纳」—— 检索后哪条真的有用。

    这是本项目唯一的【真实反馈信号】：它同时说明「这条对」与
    「它排在第几名」。（此前只记了问了什么、命中几条，没记哪条被用了，
    导致「评分好不好」「排序对不对」都只能靠抽样看标题来判断。）
    """
    from bili_digest.quality import obs
    con = db_of(a)
    obs.ensure_pick_table(con)

    if a.list:
        rows = con.execute("SELECT * FROM pick_log ORDER BY id DESC LIMIT 30").fetchall()
        if not rows:
            print("  还没有采纳记录。用法：先 kb.py search \"...\"，再看结果，"
                  "然后 kb.py pick <第几条>")
            con.close()
            return
        print(f"  最近 {len(rows)} 条采纳:")
        for r in rows:
            it = con.execute("SELECT item_id, title FROM item WHERE uid=?",
                             (r["item_uid"],)).fetchone()
            print(f"    #{r['rank']:<2} {r['item_uid'].split(':')[-1]:<14} "
                  f"{str(it['title'])[:36] if it else '(条目已不在)'}"
                  f"{'  · ' + r['note'] if r['note'] else ''}")
        # 排名分布 —— 这是「排序质量」的直接证据
        dist = {}
        for r in con.execute("SELECT rank, COUNT(*) n FROM pick_log "
                             "WHERE rank IS NOT NULL GROUP BY rank ORDER BY rank"):
            dist[r["rank"]] = r["n"]
        if dist:
            tot = sum(dist.values())
            top1 = dist.get(1, 0)
            print("  排名分布: " + " · ".join(f"{k}位×{v}" for k, v in dist.items()))
            print(f"  top1 占比 {top1/tot*100:.0f}%（越高说明排序越准）")
        con.close()
        return

    if a.uid:
        # 直接指定条目（跳过「第几条」）
        uid = _as_uid(a.uid)
        it = con.execute("SELECT item_id,title FROM item WHERE uid=?", (uid,)).fetchone()
        if not it:
            print(f"  库里没有 {uid}")
            con.close()
            return
        lq = obs.last_query(con)
        ok = obs.log_pick(con, 0, uid, query_id=lq["id"] if lq else None,
                          question=lq["question"] if lq else None, note=a.note)
        print(f"  {'✓' if ok else '✗'} 采纳 {it['item_id']}  {str(it['title'])[:44]}")
        con.close()
        return

    if not a.rank:
        print("  用法: kb.py pick <第几条>   或   kb.py pick --uid BVxxxx  或  kb.py pick --list")
        con.close()
        return

    lq = obs.last_query(con)
    if not lq:
        print("  还没有检索记录 —— 先跑一次 kb.py search")
        con.close()
        return

    # 从【存下来的命中】里取第 rank 条 —— 不再重跑查询。
    #
    # 为什么不能重跑（这是设计上的一个错误，实测才发现）：
    #   重跑的 top_k / granularity 未必与用户当时看的一致，于是「第 N 条」
    #   可能是另一个块。实测：search 显示第 2 条是某条讲 FRIDA hook 的字幕，
    #   而重跑后 pick 2 记成了另一个条目，并且 pick 2 与 pick 4 指向同一条。
    #   采纳记录的意义就在于「用户确实看到的哪一条」，重跑会破坏这个语义。
    stored = None
    try:
        if lq.get("hits_json"):
            stored = json.loads(lq["hits_json"])
    except Exception:
        stored = None

    if not stored:
        print("  最近那次查询没有存下命中（可能是旧版本记的）—— 重新 search 一次再来")
        con.close()
        return
    if len(stored) < a.rank:
        print(f"  最近查询「{lq['question']}」当时只列出 {len(stored)} 条，"
              f"没有第 {a.rank} 条")
        con.close()
        return
    h = stored[a.rank - 1]
    uid = h.get("uid")
    ok = obs.log_pick(con, a.rank, uid, query_id=lq["id"], question=lq["question"],
                      block_id=h.get("block_id"), note=a.note)
    it = con.execute("SELECT item_id,title FROM item WHERE uid=?", (uid,)).fetchone()
    print(f"  {'✓' if ok else '✗'} 采纳最近查询「{lq['question']}」的第 {a.rank} 条")
    print(f"     {str(it['title'])[:52] if it else uid}")
    print(f"     {str(h.get('text'))[:70]}")
    con.close()


def cmd_note(a) -> None:
    from bili_digest.output import obsidian_out as oo
    con = db_of(a)
    if a.list:
        # lifecycle 的主键列是 item_uid（不是 uid）
        for r in con.execute(
                "SELECT i.uid,i.title,l.tier FROM item i "
                "LEFT JOIN lifecycle l ON l.item_uid=i.uid "
                "WHERE COALESCE(l.tier,?) IN (?,?) ORDER BY i.saved_at DESC LIMIT ?",
                (TIER_CACHE, TIER_KNOWLEDGE, TIER_RAW, a.limit)):
            print(f"  {r['tier'] or '?':<10} {r['uid']:<24} {(r['title'] or '')[:44]}")
        con.close()
        return
    if not a.vault:
        raise SystemExit("需要 --vault 指定 Obsidian vault 路径")
    uids = a.uid or []
    if getattr(a, "derived_only", False):
        # 按「有没有提炼结果」圈定，而不是按 lifecycle 档位。
        # 实测 868 篇 summary 全在 knowledge(414) + raw(454)，恰好都落在
        # --all 的默认档位里；但档位会随 retier 漂移，用 derived 本身当判据
        # 才是稳定的 —— 重导的目的就是把已有的提炼结果补回 vault。
        uids = [r[0] for r in con.execute(
            "SELECT DISTINCT item_uid FROM derived WHERE kind='summary' "
            "AND content IS NOT NULL AND content != '' ORDER BY item_uid")]
    elif a.all:
        # 注意列名是 item_uid（lifecycle 表），不是 uid ——
        # 这条分支此前没被跑过（没人用 --all 导出过笔记），错误一直藏着
        #
        # 档位不该是硬门槛（见 README 的「评分的定位」），所以这里留口子：
        # 默认仍是 knowledge + raw（vault 是给人看的视图，一次从 79 篇变 353 篇
        # 会失焦），但 --tier 可指定、--all-tiers 可全导。
        if getattr(a, "all_tiers", False):
            tiers = (TIER_CACHE, TIER_KNOWLEDGE, TIER_RAW, "discarded")
        elif getattr(a, "tier", None):
            tiers = tuple(t.strip() for t in a.tier.split(",") if t.strip())
        else:
            tiers = (TIER_KNOWLEDGE, TIER_RAW)
        ph = ",".join("?" * len(tiers))
        uids = [r[0] for r in con.execute(
            f"SELECT item_uid FROM lifecycle WHERE tier IN ({ph})", tiers)]
    if not uids:
        raise SystemExit("没指定 --uid 也没有可输出的条目")
    # ★ 批量导出时先算一遍「互为推荐」的配对（2026-11-04）。
    #
    #   为什么需要：实测「## 相关笔记」的 3695 条链接里只有 868 条是双向的（23.5%），
    #   单向 2827 条。而 Obsidian 图谱【默认不显示箭头】—— 单向和双向在图上都是
    #   一条线，于是每个节点凭空多出邻居：图上有 3695 条，语义上只 868 条成立。
    #   **那不是 bug**（近邻检索本来就是「A 的最近邻里有 B，B 的不一定有 A」），
    #   但把它渲染成图上的线就是噪声。
    #
    #   单篇 --uid 模式不付这个成本（一次算 1271 篇要 25 秒），退回原逻辑。
    _bidir = {}
    if len(uids) > 1:
        try:
            _bidir = oo.related_bidirectional(con, vault=a.vault)
        except Exception:
            _bidir = {}
    _dry = bool(getattr(a, "dry", False))
    _tally = {"write": 0, "skip": 0, "dry": 0, "error": 0}
    for uid in uids:
        try:
            if _bidir:
                rel = oo.suggest_related(con, uid, vault=a.vault) or {}
                _allow = set(_bidir.get(uid) or ())
                # ★ 双向优先 + 总数上限 6（2026-11-04，由 2 提到 6）
                #
                #   为什么不全留双向：实测只有 669/1271 个 uid 有双向邻居 ——
                #   全留会让 602 篇（47%）失去整个「相关笔记」段，那是过度。
                #
                #   为什么原来是 2：为了让 Graph View 别太糊 ——
                #   边从 3695 降到约 2400（减 35%）。
                #
                #   ★ 为什么现在改成 6：
                #   用户原话「不应该 moc，通用格式。每个都要互相关联」。
                #   而实测每篇平均只有 2.55 条相关笔记 —— 那撑不起「互相关联」。
                #   上限 2 让 810 篇停在 3 条（2 + 1 个反向），
                #   而 MOC 制造的星形（2,313 条分类边）远比笔记间的网（2,011 条）密 ——
                #   结果整张图是「101 个中心 + 一圈卫星」。
                #
                #   6 条/篇 ≈ 7,000 条边 / 1,296 节点 = 平均度 10.8 —— 合理密度，
                #   而「太糊」那个问题该用 Obsidian 的 repelStrength / linkStrength 调，
                #   不该靠砍关联来换清晰。
                #
                #   排序：双向的排前面（它们在图上确实是一条真关系），
                #   不足 6 条时用单向补（宁可有一条弱链接，也不要空段）。
                _two, _one = [], []
                for k in ("语义相关", "同一 UP", "共享主题"):
                    for x in (rel.get(k) or []):
                        if not isinstance(x, str) or not x:
                            continue
                        if x in _allow:
                            _two.append(x)
                        else:
                            _one.append(x)
                _seen2 = set()
                _picked2 = []
                for x in _two + _one:
                    if x in _seen2:
                        continue
                    _seen2.add(x)
                    _picked2.append(x)
                    if len(_picked2) >= 6:
                        break
                rel = {"相关": _picked2} if _picked2 else {}
            else:
                rel = oo.suggest_related(con, uid, vault=a.vault)
            # 取 LLM 提炼结果（含证据编号）一并写入笔记。
            # 用 oo.collect_derived 而不是在这里再取一遍 —— 两条入口
            # （本命令与 obsidian_out 的 CLI）各写一遍时，CLI 那条漏了整件事。
            d = oo.collect_derived(con, uid)
            _st = {}
            p = oo.write_note(con, uid, a.vault, a.subdir, related=rel,
                              summary=d.get("summary"),
                              key_points=d.get("key_points"),
                              insights=d.get("insights"),
                              topics=d.get("topics"),
                              evidence_ids=d.get("evidence_ids"),
                              dry=_dry, stats=_st)
            _act = _st.get("action", "write")
            _tally[_act] = _tally.get(_act, 0) + 1
            if not _dry:
                lc.touch(con, uid)
            if _dry:
                print(f"  [{'会改' if _st.get('changed') else '不变'}] {p.name}")
            elif _act != "skip":
                print(f"  {p.name}")
        except SystemExit as e:
            _tally["error"] += 1
            print(f"  {uid}: {e}")
    print(f"  —— 共 {len(uids)} 篇：写 {_tally['write']} · 不变 {_tally['skip']}"
          f" · dry {_tally['dry']} · 失败 {_tally['error']}")
    con.commit()
    con.close()


def cmd_index(a) -> None:
    from bili_digest.retrieve import index_state as _ist
    con = db_of(a)
    # ★ 模型换代判废（2026-11-09）。只对【向量索引】生效，不碰 derived 文本：
    #   换 LLM 不会让旧摘要失效，换 embedding 会让旧向量落进另一个空间。
    #   paths.py 里那行「换模型务必重建索引」此前只是注释，没有机器拦截。
    if getattr(a, "adopt_baseline", False):
        v = _ist.mark(con)
        print(f"  已补记 embedding 基线：{v}")
        print("  【这只改记账，不重建索引】—— 仅在确认磁盘索引确由该模型生成时使用。")
        con.close()
        return
    _st = _ist.guard(con, rebuild=bool(getattr(a, "rebuild", False)))
    if _st["status"] == "stale":
        print("  [!] 检测到 embedding 换代；--rebuild 走全量重建，完成后写回新基线。")
    # --rebuild：清空重建。
    #
    # 为什么必须给一个入口（实测查出来的缺口）：
    #   usearch 索引里会累积【孤儿向量】—— 块被删了（或重新提炼覆盖）
    #   而索引里的向量还在。清理前的实测是 57756 个向量 vs 可索引 57752 个块，
    #   孤儿 6128 个（9.2%，约 12.8MB）。
    #
    #   而 check_index --fix 【不回收它们】：那个「重建」只重建 FTS
    #   与对齐 vec_state，不碰 usearch。所以在此之前整个项目
    #   【没有任何入口】能回收这些孤儿 —— 只能眼看着它涨。
    #
    #   影响不只是空间：usearch 的图结构里多了无用的连接，
    #   会轻微影响召回质量（有孤立向量时 Recall@10 = 87.7%，
    #   清理后见 check_index 的读数）。
    #
    #   rebuild 要全量编码（约 6 万块 / 11 分钟），所以要显式调用，
    #   不该塞进 fix 那种「快速修复」路径里。
    if getattr(a, "rebuild", False):
        print("  ⚠ 清空重建：会全量重新编码（6 万块约 5~7 分钟）")
        n_cb = con.execute("SELECT COUNT(*) FROM content_block").fetchone()[0]
        vi = rc.VectorIndex(a.vec, dtype=a.dtype, rebuild=True)
        r = rc.index_chunks(con, vi, rebuild=True, verbose=True)
        print(f"  重建完成：库 {n_cb} 块 → 索引 {vi.size} 条"
              f"（回收孤儿 {max(0, n_cb - vi.size) if vi.size else '?'}）")

        # ★ rebuild 同时清 FTS 里【出池】的行（2026-11-05 加）。
        #
        #   实测踩到：`--rebuild` 只重建向量，不动 block_fts ——
        #   于是 rebuild 之后向量索引 237,113 而 FTS 还是 485,344，
        #   差额正是 248,231 条 subtitle。check_index 因此永远报 ✗ 不一致。
        #   而那会让「真的漏了」和「本来就该出池」看起来一样。
        #
        #   清理本身很便宜（删行，2.7 秒），和 28 分钟的全量编码比可以忽略。
        try:
            from bili_digest.retrieve import rag_core as _rg
            _ex = sorted(set(getattr(_rg, "_EXCLUDED", set())) or {"subtitle"})
            if _ex:
                _ph = ",".join("?" * len(_ex))
                _n = con.execute(
                    "DELETE FROM block_fts WHERE rowid IN "
                    "(SELECT id FROM content_block WHERE kind IN (%s))" % _ph,
                    _ex).rowcount
                con.commit()
                _fts = con.execute("SELECT COUNT(*) FROM block_fts").fetchone()[0]
                print(f"  FTS 同步清理出池行：删 {_n} 条（{'/'.join(_ex)}）"
                      f"→ FTS {_fts} 条")
        except Exception as _e:
            print(f"  [!] FTS 清理跳过：{type(_e).__name__}: {_e}")
        # 重建【成功】之后才写基线：写早了会把一次失败的重建记成「已是新模型」。
        print(f"  embedding 基线 → {_ist.mark(con)}")
        con.close()
        return
    vi = rc.VectorIndex(a.vec, dtype=a.dtype)
    print(f"  向量后端 {vi.mode}  当前 {vi.size} 条  内存 {vi.memory_mb():.1f}MB")
    if vi.mode == "numpy":
        print("  [!] 未装 usearch，退到内存暴力扫描。")
        print("      小规模可用；到十万级请装：pip install usearch==2.9.2")
    r = rc.index_chunks(con, vi)
    print(f"  新增 {r['new']}，跳过 {r['skipped']}"
          f"{'，耗时 ' + str(r.get('elapsed')) + 's' if r.get('elapsed') else ''}")
    print(f"  索引总量 {vi.size}  内存 {vi.memory_mb():.1f}MB  → {a.vec}")
    con.close()
    # ★ 清理旧代的索引文件（2026-11-04 加）。
    #
    #   为什么需要：索引是「版本化文件名 + CURRENT 指针」（Windows 上 mmap 打开的
    #   文件在解除映射前不能改名，所以只能写新文件 + 换指针）。
    #   而「旧文件什么时候删」从没写进任何地方 —— 实测跑 3 次 index 就留下
    #   vectors.usearch(262 MB) + vectors.1793731081.usearch(364 MB) 两个死文件，
    #   加上它们的 keys.json 共 634 MB。
    #
    #   删的判据：不是 CURRENT 指向的这一代、且不是 CURRENT 本身。
    #   在 con.close() 之后删，因为此时 VectorIndex 已经释放（否则 Windows 上删不掉）。
    try:
        from pathlib import Path as _P
        _vec = _P(str(a.vec))
        _cur = _vec.with_name(_vec.stem + ".CURRENT")
        _keep = _cur.read_text(encoding="utf-8").strip() if _cur.exists() else ""
        _keep_keys = _keep[:-len(".usearch")] + ".keys.json" if _keep.endswith(".usearch") else ""
        # ★ 如果 CURRENT 指向的文件不存在，就别删任何东西（2026-11-04 加）。
        #
        #   实测踩到：CURRENT 指向 vectors.1793794814.usearch，而那个文件不见了。
        #   于是「保留 CURRENT 指的、删其它」= 「保留一个幽灵名字、把所有真实文件删光」——
        #   索引从此彻底为空，而没人报错。
        #   判据很简单：先确认要保留的东西真的在，再删别的。
        if _keep and not (_vec.parent / _keep).exists():
            print("  [!] CURRENT 指向的 %s 不存在 —— 跳过清理（否则会删光真实索引）" % _keep)
            return
        _freed = 0
        for _f in list(_vec.parent.glob("vectors*.usearch")) + \
                list(_vec.parent.glob("vectors*.keys.json")):
            if _f.name in (_keep, _keep_keys):
                continue
            try:
                _freed += _f.stat().st_size
                _f.unlink()
            except OSError:
                pass          # Windows 上被占用就跳过，下次再删
        if _freed:
            print(f"  清理旧代索引：释放 {_freed / 1048576:.0f} MB")
    except Exception:
        pass


def cmd_adapter(a) -> None:
    from bili_digest.adapters import adapters
    print("  已注册平台：")
    for name, cls in adapters.ADAPTERS.items():
        # ★ 先看类标记，再实例化（2026-11-28）：
        #   占位适配器的方法体是 NotImplementedError，但 get_adapter() 只负责
        #   构造对象，不会触发它们。旧写法靠「构造时抛 NotImplementedError」
        #   来识别占位，实际基类没有 __init__，传 cred 先抛 TypeError，
        #   于是被 except Exception 报成「需要凭证」——用户会以为配个 key 就能用。
        if not getattr(cls, "implemented", False):
            state = "占位（接口已定）"
        else:
            try:
                adapters.get_adapter(name)
                state = "可用"
            except NotImplementedError:
                state = "占位（接口已定）"
            except Exception:
                state = "需要凭证"
        print(f"    {name:<10} {state}")


def cmd_zhihu(a) -> None:
    """抓一条知乎并入库 —— 文章 / 回答 / 问题 / 专栏 / 视频。

    为什么要这个命令：ZhihuAdapter 2026-11-28 之前是占位，六个方法全抛
    NotImplementedError；补上 fetch_item / fetch_blocks 之后仍然没有调用方，
    因为 kb adapter 只报平台状态、kb fetch 是 bilibili 专用。适配器有实现
    而无人调用，等于没实现。

    用法：kb zhihu https://zhuanlan.zhihu.com/p/123456
    """
    from bili_digest.adapters.adapters import get_adapter
    from bili_digest.schema.core_schema import add_block, upsert_item

    url = getattr(a, "url", None)
    if not url:
        print("  用法：kb zhihu <知乎链接>")
        print("  支持：zhuanlan.zhihu.com/p/ · zhihu.com/answer/ · zhihu.com/question/")
        print("        zhihu.com/column/ · zhihu.com/zvideo/")
        return
    ad = get_adapter("zhihu")
    print(f"  抓取 {url}")
    item = ad.fetch_item(url)
    blocks = ad.fetch_blocks(url)
    con = db_of(a)
    uid = upsert_item(con, platform="zhihu", item_id=item["item_id"],
                      title=item.get("title"), url=item.get("url"),
                      language=item.get("language"), extras=item.get("extras"))
    written = 0
    for b in blocks:
        got = add_block(con, uid, b["kind"], b["text"],
                        offset_sec=b.get("offset_sec"), seq=b.get("seq"),
                        author=b.get("author"), weight=b.get("weight"))
        if got is not None:
            written += 1
    con.commit()
    print(f"  入库 {uid}")
    print(f"  块 {len(blocks)} 条，新写 {written} 条（重复的跳过）")
    print(f"  标题：{item.get('title')}")


def cmd_blocksuggest(a) -> None:
    """屏蔽增强（block_plus.py）—— 逻辑与参数都委托，本函数只负责建连接"""
    from bili_digest.distill import block_plus as bp
    con = db_of(a)
    con.row_factory = sqlite3.Row
    try:
        bp.run(a, con)
    finally:
        con.close()


def cmd_lateon(a) -> None:
    """晚交互重排缓存：构建 / 查看状态

    只在被显式调用时才构建 —— 模型 1.25 GB，不能让它成为「默认要下」的东西。
    构建后 retrieve 的 item 粒度会自动用它（见 retrieve/lateon.py）。
    """
    from bili_digest.retrieve import lateon as lo
    con = db_of(a)
    try:
        if getattr(a, "build", False):
            r = lo.build(con, force=getattr(a, "force", False))
            if r.get("built"):
                print("  ✓ 已构建：%d 条 · %.1f 秒 · %.1f MB" % (
                    r["items"], r["seconds"], r["mb"]))
            else:
                print("  · 缓存已是最新（%s）" % r.get("reason", ""))
            return 0
        ok = lo.available(con)
        print("  缓存：%s" % (paths.LATEON_CACHE if paths.LATEON_CACHE.is_file() else "（无）"))
        print("  状态：%s" % ("可用（指纹匹配）" if ok else "不可用（未构建或已过期）"))
        if not ok:
            print("  构建：python kb.py lateon --build")
        return 0
    finally:
        con.close()


def cmd_weights(a) -> None:
    """源权重（source_weight.py）—— 逻辑委托"""
    from bili_digest.quality import source_weight as sw
    con = db_of(a)
    con.row_factory = sqlite3.Row
    try:
        sw.run(a, con)
    finally:
        con.close()


def cmd_annotate(a) -> None:
    """我的思考（annotate.py）—— 逻辑委托"""
    from bili_digest.distill import annotate as an
    con = db_of(a)
    con.row_factory = sqlite3.Row
    try:
        an.run(a, con)
    finally:
        con.close()
