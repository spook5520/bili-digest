#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
retrieve —— 统一检索入口：按「意图粒度」找内容

概念层的问题（见 docs-概念审计.md 问题 2）：
  用户会问三类问题，但只有一种检索路径（块级）：
    ① 「哪句话说了 X」          → 块级   ✓
    ② 「哪个视频讲了 X」        → 条目级 ✗ 原需人工归并块级结果
    ③ 「收藏里关于 X 的有哪些」  → 主题级 ✗

降维后：粒度不是「不同的检索器」，而是「召回后如何聚合」的差别。
  block  直接返回
  item   group by item_uid，每条目取最高分块作证据 + 附上该条目的 summary
  topic  按 derived.topics 聚类后归组

依赖：summary 可检索（migrate_unify_content.py 已完成此事）。
"""

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


import sqlite3
import sys
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent

GRANULARITIES = ("block", "item", "topic")

# ── 一个被实测否掉的尝试：低命中兜底 ──
#
# 曾经在这里加过一个机制：查询的 query_vec_sim 低于阈值时，
# 用几组不同参数再召回一次，与首轮求并集。想法来自 eval_retrieval.collect_pool
# —— 评估里用多路入池「避免只用一路造成的 pooling 偏差」。
#
# ★ 实测无效，已撤除。原因值得记：
#    兜底确实触发了（改写档里 3 条低于 0.65 的查询），
#    但「多召回 0 条」，R@10 与 MRR 一点没变。
#
#    因为多路并集【扩的是候选池，不是排序】—— 换参数跑出来的 top-60
#    与主路 top-60 高度重叠，新出现的都在 60 条之后，进不了 top-10。
#
#    也就是说：我把「评估用的池化」当成了「生产的召回提升」。
#    评估要的是覆盖（不漏判某个块），生产要的是排序（谁排前面）——
#    这是两个目标，混用无效。
#
# 若将来要真正提升低相似度查询的效果，该动的是【排序】而不是召回面：
# 例如对低相似度查询换用不同的融合权重，或引入别的相关性信号。
FALLBACK_VARIANTS = ()

# 各粒度的默认召回宽度：条目级需要更宽的块级召回，
# 因为同一条目可能有多个相关块，要覆盖到才能正确排序
#
# ★ item=60 的标定（2026-11-24 实测，补上此前「无依据」的缺口）：
#   取 25 条 query_log 真实查询，模拟 item 粒度（块级召回 recall_k → 聚合去重 → top10），
#   扫 recall_k ∈ {30,60,120,256}：
#     rk=30        金标 top1 14/25 · top10 23/25 · 只 48% 能凑满 10 个条目
#     rk=60/120/256 金标 top1 14/25 · top10 23/25 · 全部能凑满 10 个条目
#   → 60 已在平台段：既够凑满 top-10，也不损失金标命中，60→256 零增益。
#   所以别再往上加（只会变慢）；要提低相似度查询的效果，该动排序而非召回面
#   （与上面 FALLBACK_VARIANTS 那段注释同一个结论）。
#   topic 于 2026-11-25 标定：12 条查询 / 扫 {60,120,256,512} / 量「聚合出的组数」——
#      candidate_k  组数  首组条目  耗时ms
#      60           135   169      1266
#      120          256   291      1027
#      256          358   417      1036
#      512          363   396      1096
#   120 只覆盖 512 能覆盖的 70.5%，256 覆盖 98.6%，而两者耗时差只有 9ms
#   （1027 → 1036）—— 那 9ms 就是全部代价。
#   **所以从 120 调到 256**：买回 29 个百分点的话题覆盖，花的是一次可忽略的扫描。
#   原值 120 是「未标定」的占位，不是量出来的。
#
#   判据的限制：topic 档没有 gold（造 topic 级查询集要 LLM 生成 + 人工判，
#   成本远超「标定一个整数」），所以量的是【覆盖曲线】而非 nDCG。
#   覆盖是 nDCG 的必要条件：没覆盖到的话题不可能被排对。
RECALL_K = {"block": None, "item": 60, "topic": 256}


def describe_age(published_at, now=None) -> dict:
    """把发布时间变成「几月几号 + 距今多久」

    为什么需要：此前检索结果只带标题和链接，用户看不到「什么时候」。
    而很多判断依赖时间：这是不是热点（新的）、这个说法后来被推翻没有（旧的）、
    这个 UP 那阵子在讲什么。
    数据一直在 item.published_at 里（1269/1269 都有），只是结果里没带出来。

    返回 {"date": "2026-10-14", "age_days": 2, "age": "2 天前"}
    """
    import datetime as _dt
    s = str(published_at or "").strip()
    if not s:
        return {"date": None, "age_days": None, "age": "时间未知"}
    dt = None
    if s.isdigit():
        try:
            v = int(s)
            if v > 10 ** 12:
                v //= 1000
            dt = _dt.datetime.fromtimestamp(v)
        except Exception:
            dt = None
    if dt is None:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
            try:
                dt = _dt.datetime.strptime(s[:19], fmt)
                break
            except Exception:
                continue
    if dt is None:
        return {"date": s[:10], "age_days": None, "age": s[:10]}
    now = now or _dt.datetime.now()
    days = max(0, (now - dt).days)
    if days == 0:
        age = "今天"
    elif days == 1:
        age = "昨天"
    elif days < 30:
        age = "%d 天前" % days
    elif days < 365:
        age = "%d 个月前" % (days // 30)
    else:
        age = "%.1f 年前" % (days / 365)
    return {"date": dt.strftime("%Y-%m-%d"), "age_days": days, "age": age}


def _rrf_items(variant_hits: list, k: int = 60) -> list:
    """RRF 融合多路结果（按 item_uid 计分）—— 多查询变体合并用

    为什么不用简单并集：实测同一份改写，并集+截断得到【零差 40 条】
    （第一个变体先占满 top-k，新候选全被切掉）；
    换成 RRF 后 R@10 67.5% → 82.5%。**合并方式决定成败。**
    """
    scores = {}
    for hits in variant_hits:
        for rank, h in enumerate(hits, 1):
            u = h.get("item_uid")
            if not u:
                continue
            scores[u] = scores.get(u, 0.0) + 1.0 / (k + rank)
    return [u for u, _s in sorted(scores.items(), key=lambda x: -x[1])]


def _block_hits(con, vi, question, top_k, **kw):
    from bili_digest.retrieve import rag_core as rc
    return rc.hybrid(con, vi, question, top_k=top_k, **kw)


def _partitioned_hits(con, vi, model, question, top_k, **kw):
    from bili_digest.retrieve import partitioned_search as ps
    return ps.search(con, vi, model, question, top_k, **kw)


def retrieve(con, vi, question: str, granularity: str = "block",
             top_k: int = 8, mode: str = "hybrid", model=None,
             termify: bool = None, alias: bool = None, **kw) -> list[dict]:
    """统一检索入口

    con/vi      数据库连接与向量索引
    granularity block | item | topic
    mode        hybrid | partitioned（决定块级召回用哪条链路）
    **kw        透传给底层检索（since / until / kinds / item_filter ...）
    """
    if granularity not in GRANULARITIES:
        raise ValueError(f"granularity 必须是 {GRANULARITIES} 之一，收到 {granularity!r}")

    # ★ max_per_item 是本层【自己】的参数（条目多样性配额，见下方 block 分支），
    # 不能让它漏进 **kw 传给 hybrid —— hybrid 不认识它会直接 TypeError。
    # 实测踩到：retrieve(..., max_per_item=1) 抛
    #   TypeError: hybrid() got an unexpected keyword argument 'max_per_item'
    # 而默认路径（不显式传）不崩，所以这个 bug 只在「用户想调这个参数」时出现。
    # ★ 默认 0 = 关闭配额。
    #
    # 曾一度默认 2（依据「条目口径」的 R@10 95.5%→98.5%），但用【真实改写查询 + 块级 gold】
    # 复测后推翻（120 条，gold 是查询所源自的那条 summary 块）：
    #   配额2   块命中 103/120  MRR 0.7069  条目多样性 6.5
    #   配额关  块命中 114/120  MRR 0.7302  条目多样性 4.8
    # 也就是配额把块命中踢掉 11 条、MRR 掉 0.0233。
    #
    # 根因：block 粒度的诉求是「定位到对的哪一句」，不是「看到更多视频」。
    # 同一个视频的第二、三句被踢出去的，往往正是目标句。多样性是 item 粒度的事。
    _max_per_item = kw.pop("max_per_item", 0)
    # ★ 同一类问题：include_audience_blocks 也是本层自己的参数（block 分支用它
    #   决定要不要排除 comment/danmaku）。修 max_per_item 时【只修了那一个】，
    #   于是这个参数继续漏进 **kw —— 实测传 include_audience_blocks=True 时抛
    #     TypeError: hybrid() got an unexpected keyword argument 'include_audience_blocks'
    #   本层自定义参数须在入口用 kw.pop 摘除，否则 `**kw` 会把它透传给 hybrid。
    _include_aud = kw.pop("include_audience_blocks", False)

    recall = RECALL_K.get(granularity) or top_k

    # ── 低命中兜底：把「评估里已验证的多路入池」接到生产 ──
    #
    # 背景：真回忆式查询（"我记得有个讲 XX 的"）本项目的 R@10 只有 75%
    # （改写档实测，见 rewrite_eval）。而项目在【评估】里早就在用多路入池
    # —— eval_retrieval.collect_pool 的注释写着「避免只用一路造成的
    # pooling 偏差」—— 但那条路只服务于评估，生产链路只跑一次 hybrid。
    #
    # 实测依据（query_log 73 条真实查询）：命中 0 条的 3 次、命中 2 条的 21 次。
    # 也就是近三分之一的查询落在「几乎没召回」的区间。
    #
    # 做法：首轮不足时，换几组【互不相同的召回面】再取一次，按 block/item 去重求并集：
    #   kw_weight=0.5   打开关键词二部图那一路（FTS 与向量之外的第二条语义边）
    #   candidate_k=256 扩大每路候选池（RRF 只能重排已召回的，池子大才有得排）
    # 为什么只做兜底而不默认开：永远多路会让每次查询的编排开销翻几倍，
    # 而多数查询首轮就取满了，兜底用不上。
    def recalls(n):
        if mode == "partitioned":
            if model is None:
                raise ValueError("mode='partitioned' 需要传入 model")
            raw = _partitioned_hits(con, vi, model, question, n, **kw)
            # partitioned_search.search 会把一份「统计信息」混在 hits 里返回
            # （形如 {"_dropped_partitions": [('short', 0.644), ...]}）——
            # 它记录哪些分区因相似度太低被丢弃，不是检索结果。
            #
            # 不过滤的后果：_aggregate_by_item 访问 h["item_uid"] 直接 KeyError。
            # 这个 bug 潜伏至今，因为 kb.py 默认 granularity=block（不走聚合）、
            # 而 item/topic 粒度 + partitioned 的组合此前没人试过
            # （观测工具 obs_selfrecall 第一次跑就撞上了，异常率 92%）。
            #
            # 统一入口该保证「返回的都是 hit」，所以在这里滤掉。
            return [h for h in raw if "item_uid" in h]
        return _block_hits(con, vi, question, n, **kw)

    # ── 查询术语化扩召回（实测有效，R@10 +15.0pt）──
    #
    # 做法：把口语查询译成术语化表达（termify），每个变体各召回一次，
    #       再用 RRF 融合 —— 不是简单并集。
    #
    # 为什么必须是 RRF：同一份改写，用「并集 + 截断」得到零差 40 条，
    # 因为第一个变体（原句）先占满 top-k，后来的新候选全被切掉。
    # 这与「多路召回」那次失败的形状相同：**并集不改排序**。
    # 配上 RRF 后 R@10 从 67.5% 升到 82.5%（p=0.007，BH 校正后仍显著）。
    #
    # 为什么默认关：每个变体要一次 LLM 调用；
    # 而多数查询首轮就够好（68% 的目标本来就在 top-10）。
    # 开启方式：环境变量 KB_TERMIFY=1，或在调用处显式传参。
    import os as _os_
    from bili_digest.retrieve import rag_core as rc  # 下面融合要用 RRF_K；不 import 会 NameError，
    #
    # termify 可显式传参，也可用环境变量 KB_TERMIFY=1 全局开。
    #
    # 该不该开：实测（改写档 N=60）R@10 65.0% → 88.3%（+23.3pt）、
    # MRR 0.5414 → 0.6841（+0.1426，p=0.0041，观测差刚过可检测下限 0.1406）。
    # 而**分档看没有差别** —— 低相似度档增益 0.1391、高相似度档 0.1462，
    # 所以「查得到就不必改写」这个假设不成立，别拿相似度当开关。
    #
    # 代价：每条查询一次 LLM 调用（实测约 1.5 秒/条），
    # 而 MCP 稳态检索是 11ms —— 差两个数量级。
    # 所以按场景选：CLI 深查可开，交互式快速检索该关。
    if termify is None:
        _TERMIFY = (_os_.environ.get("KB_TERMIFY") or "").strip() not in ("", "0", "false")
    else:
        _TERMIFY = bool(termify)

    # 语料内别名扩展：术语 → 它在文中实际怎么写（检索增强生成 → RAG）。
    # 与 termify 同族但反方向；走同一条多变体 RRF 融合，不另造机制。
    # 默认关：它的证据来自挖矿（有噪声），要显式开启并先看效果。
    if alias is None:
        _ALIAS = (_os_.environ.get("KB_ALIAS") or "").strip() not in ("", "0", "false")
    else:
        _ALIAS = bool(alias)

    def recalls_with_fallback(n):
        out = recalls(n)
        if _TERMIFY or _ALIAS:
            try:
                variants = [question]
                if _TERMIFY:
                    from bili_digest.retrieve import termify
                    variants = list(termify.termify(question, n=3))
                if _ALIAS:
                    from bili_digest.retrieve import aliases
                    variants = variants + [a for a in aliases.expand(question)
                                           if a not in variants]
                if len(variants) > 1:
                    per = [recalls(n)]
                    for v in variants[1:]:
                        try:
                            per.append(_block_hits(con, vi, v, n, **kw))
                        except Exception:
                            continue
                    if len(per) > 1:
                        # ★ 只按 uid 的 RRF 分数【重排】，不改变数据形状。
                        #
                        # 第一版写成「每个 uid 只留一个块」（by_uid + 列表推导），
                        # 而 recalls() 在 item 粒度下返回的是【块列表】——
                        # 下游 _aggregate_by_item 需要完整块集，压扁后它拿到的是
                        # 每条目一个块，且顺序由 uid 分数决定，于是返回一堆无关条目。
                        # 实测：改写本身把目标从「未进 60」提到「第 1 名」，
                        # 而接入后 retrieve 返回的 5 条全不相干 —— 就是这个压扁造成的。
                        # ★ 每路内先按 uid 去重、只取该 uid 在【这一路的最优名次】。
                        #
                        # 第一版是逐块累加，于是「块多的条目」占便宜：
                        # 一个条目若有 5 个块命中，分数就是目标的 5 倍，
                        # 而目标（块本来就少）被压到第 10 名 —— 实测正是这样。
                        # RRF 的原意是「按各路的名次融合」，同一条目在同一路里
                        # 只该算一次（它在这一路被排到第几）。
                        uid_score = {}
                        for hits in per:
                            best = {}
                            for rank, h in enumerate(hits, 1):
                                u = h.get("item_uid")
                                if u and u not in best:
                                    best[u] = rank      # 该 uid 在本路的最好名次
                            for u, rank in best.items():
                                uid_score[u] = uid_score.get(u, 0.0) \
                                    + 1.0 / (getattr(rc, "RRF_K", 60) + rank)
                        if uid_score:
                            out = sorted(out + [h for hits in per[1:] for h in hits],
                                         key=lambda h: -uid_score.get(h.get("item_uid"), 0))
            except Exception as _e:
                # 扩召回失败不该影响主结果，但【必须可见】——
                # 静默的 pass 会让「机制没生效」和「机制无效」看起来一样。
                # （实测踩到：接入后指标零变化，查了半天才发现是这里吞了一个
                #   TypeError，而不是机制本身无效。）
                if (_os_.environ.get("KB_TERMIFY_DEBUG") or "").strip() not in ("", "0"):
                    import traceback
                    print("  [termify] 扩召回失败：%s: %s" % (type(_e).__name__, str(_e)[:80]))
                    traceback.print_exc()
            return out
        seen = {(h.get("block_id"), h.get("item_uid")) for h in out}
        for extra in FALLBACK_VARIANTS:
            kw2 = dict(kw)
            kw2.update(extra)
            try:
                # 兜底固定走块级（多路入池的意义在块级召回），
                # 而不是重走上面那条按 mode 分支的 recalls —— 后者在
                # partitioned 模式下需要 model，且它的输出已被分区归一化过，
                # 与首轮的结果不同源、不好合并。
                for h in _block_hits(con, vi, question, n, **kw2):
                    key = (h.get("block_id"), h.get("item_uid"))
                    if key not in seen:
                        seen.add(key)
                        out.append(h)
            except Exception:
                continue        # 兜底失败不该影响主结果
        return out

    if granularity == "block":
        # ★ 默认排除「观众反应」类块（comment / danmaku）。
        #
        # 实测（400 条查询，block 粒度）：
        #   现状（含全部）        R@10 96.2%  top-1 80.8%  MRR 0.8642
        #   去掉 danmaku         R@10 96.2%  top-1 80.8%  MRR 0.8642  （400 条逐条不变）
        #   去掉 danmaku+comment  R@10 96.0%  top-1 86.5%  MRR 0.9008  （好 43 / 坏 12）
        #
        # 原因：comment 占了 block 粒度 top-10 的 76%，把真正讲内容的
        # subtitle_seg / summary 挤出去了。而「comment 命中率高」不等于「正确」——
        # 它只在「观众怎么评价」这类查询上有用，内容类查询上是纯噪音。
        #
        # ★ 但只在【block 粒度】这么做。item 粒度反过来是需要的：
        #   那里 comment 帮助定位「哪条视频有这类评论」，去掉后 top-1 会从
        #   97.0% 掉到 87.3%（300 条实测）。两个粒径用途不同，不能一刀切。
        #
        # 要恢复原行为（或搜观众反应）就传 kinds=... 或 include_audience_blocks=True。
        # 池子要足够大：配额会丢弃部分块，池太小会凑不满 top_k。
        # 实测池 100 与池 300 效果完全相同（R@10 98.5% / MRR 0.9130），所以取 100。
        _n = max(top_k * 10, 100)
        _hits = recalls_with_fallback(_n)
        if not _include_aud and not kw.get("kinds"):
            _hits = [h for h in _hits
                     if h.get("kind") not in ("comment", "danmaku")]

        # ★ 条目多样性配额：同一视频最多占 max_per_item 个名额。
        #
        # 为什么要（实测 200 条查询，block 粒度）：
        #   配置              R@10   top-1   MRR      条目多样性   耗时
        #   池10 无配额        95.5%   87.0%   0.9037   3.5/10     97 ms
        #   池100 配额2       98.5%   87.0%   0.9130   6.9/10     96 ms
        #   池100 配额1       99.0%   87.0%   0.9191   8.6/10     96 ms
        #
        # 「条目多样性 3.5/10」意思是：平铺的 top-10 里只有 3.5 个不同视频，
        # 用户看 10 条其实只看到三四个。根因是段落级检索会【局部化】——
        # 一个视频有多句都沾边，就把整屏占满了（Dense Hierarchical Retrieval,
        # arXiv 2110.15439 讲的正是这个：段落表示缺宏观语义，需要条目级校准）。
        #
        # ★ 配额【不动 top-1】（所有配置都是 87.0%）——它只把重复视频的位置
        #   让给新视频，所以是净收益。代价为零（磁盘页已在缓存里，96 vs 97 ms）。
        #
        # 默认 2：保留「同一视频多句话」的能力（有人问「这视频讲了哪几句」）。
        # 传 max_per_item=1 可拉到 R@10 99.0% / 多样性 8.6；传 0 关闭配额。
        _mpp = _max_per_item
        if _mpp and _mpp > 0:
            _cnt, _keep = {}, []
            for _h in _hits:
                _u = _h.get("item_uid")
                if _cnt.get(_u, 0) >= _mpp:
                    continue
                _cnt[_u] = _cnt.get(_u, 0) + 1
                _keep.append(_h)
                if len(_keep) >= top_k:
                    break
            _hits = _keep
        return _hits[:top_k]

    hits = recalls_with_fallback(recall)
    if not hits:
        return []

    if granularity == "item":
        return _aggregate_by_item(con, hits, top_k, question=question)
    return _aggregate_by_topic(con, hits, top_k)


# 晚交互重排的深度（只重排前这么多条，再截断到 top_k）
LATEON_DEPTH = 30


def _score_of(h) -> float:
    """兼容两种链路的分数字段名"""
    return float(h.get("score", h.get("part_score", 0.0)) or 0.0)


# evidence 块的类型优先级 —— 数字越大越该当「证据」。
#
# 为什么需要它：item 粒度的 evidence 是用户「点进去看」的那一块。
# 纯按分数选，实测连续给出 kind=comment（「我的电脑黑屏了」「有没有安卓8的下载地址」），
# 因为评论条数是正文的几倍到几十倍，语义分也不低。
# 这个次序来自「这块能不能回答一个问题」：
#   正文段 > 提炼摘要 > 要点/洞察 > 标题 > 观众讨论
#
# ★ 这张表和 rag_core.KIND_WEIGHT 是【两张表、两个环节】，不合并、不互相派生。
#
#   同一件事（评论该不该降权），两张表答案相反，而且两个意图都对：
#     KIND_WEIGHT.comment        = 0.85  排序用（连续系数 0.45~1.0）
#                                问的是「这条评论该不该排进结果」→ 该，它是旁证
#     _EVIDENCE_PRIORITY.comment = 0     选 evidence 用（序数 0~5）
#                                问的是「能不能拿它当这期的证据」→ 不能，那是别人说的
#
#   为什么不能合并：强行派生 priority = round(kw*5) 会让 comment 变 4、与 summary 同级，
#   直接破坏上一行那个次序。
#
#   **所以改 KIND_WEIGHT 的 0.85 不会影响这里，改这里也不会影响排序。知道对方存在就够了。**
_EVIDENCE_PRIORITY = {
    "subtitle_seg": 5, "subtitle": 5,
    "summary": 4, "seg_summary": 3,
    "key_points": 2, "insights": 2,
    "meta": 1,
    "comment": 0, "danmaku": 0, "audience": 0, "annotation": 1,
}


def _aggregate_by_item(con, hits, top_k, question: str = "") -> list[dict]:
    """条目级聚合：同一条目取最高分块作证据，并附该条目的 summary

    设计要点：条目级的排序用「该条目最高分块」的分数 —— 这是保守选择，
    因为「多个中等分块」是否该超过「一个高分块」取决于意图，而当前没有
    依据判断；取最高分是「最相关的一块有多相关」，语义明确。
    """
    best = {}
    for h in hits:
        uid = h["item_uid"]
        s = _score_of(h)
        if uid not in best or s > best[uid]["score"]:
            # 证据块：优先保留非派生的块（原文比提炼更可核查）
            prev = best.get(uid)
            # ★ 但「最高分块」经常是 comment —— 实测（2026-11-02）：
            #   granularity=item 的 evidence 连续给出 kind=comment，
            #   于是三层导航点进去看到的是「我的电脑黑屏了」这种观众发言，
            #   不是视频讲了什么。comment 数量远多于正文块（84~155 条/条），
            #   语义检索给它打分也不低，纯按分数选必然选到它。
            #   所以加一层 kind 优先级：只有【同优先级】才比分数。
            if prev is not None:
                _pr = _EVIDENCE_PRIORITY.get(prev["evidence"].get("kind"), 0)
                _ph = _EVIDENCE_PRIORITY.get(h.get("kind"), 0)
                if _ph > _pr:
                    best[uid] = {"score": s, "evidence": h,
                                 "all_kinds": prev["all_kinds"] | {h["kind"]}}
                    continue
                if _ph < _pr:
                    best[uid]["all_kinds"].add(h["kind"])
                    best[uid]["score"] = max(prev["score"], s)
                    continue
            # 两处都要用 _origin_of 现算，不能读字段 ——
            # hybrid 返回的 hit 里【没有】origin_hint（那是下面构造 evidence 时
            # 才加上的）。此前这里读的正是该字段，于是只要同意条目的第二个块
            # 进来就 KeyError；而在本条改动之前，item 粒度能走到这个分支的
            # 路径很少（obs_selfrecall 用 top_k=5，基本不触发），所以一直没暴露。
            if prev is not None \
                    and _origin_of(con, prev["evidence"]) == "captured" \
                    and _origin_of(con, h) == "derived":
                best[uid]["score"] = max(prev["score"], s)
                continue
            best[uid] = {"score": s, "evidence": h,
                         "all_kinds": {h["kind"]}}
        else:
            best[uid]["all_kinds"].add(h["kind"])

    ranked = sorted(best.items(), key=lambda kv: -kv[1]["score"])

    # ── 晚交互重排（可选，缓存不存在时是 no-op）──
    #
    # 为什么插在【截断之前】：截断后只能在 top_k 内部调换，第 11 名永远上不来。
    # 实测里翻转只有 1 条、其余 33 条都是 top-10 内的名次前移 —— 那是截断过早的后果，
    # 不是晚交互能力的天花板。
    #
    # 为什么只重排前 RERANK_DEPTH 条而不是全部候选（candidate_k=128）：
    # 实测 20 条 48 ms、约线性，128 条会到 ~300 ms，对交互场景太慢。
    # 取 30 条是「延迟仍 < 100 ms」与「有足够深度把第 11~30 名拉上来」的折中，
    # 而这个 30 没有做过扫描标定 —— 若以后延迟预算变了，改这一个常数即可。
    if question and len(ranked) > 1:
        try:
            from bili_digest.retrieve import lateon as _lo
            _head = ranked[:LATEON_DEPTH]
            _order = _lo.rerank(con, question, [u for u, _i in _head])
            if _order and _order != [u for u, _i in _head]:
                _pos = {u: i for i, u in enumerate(_order)}
                _head.sort(key=lambda kv: _pos.get(kv[0], len(_pos)))
                ranked = _head + ranked[LATEON_DEPTH:]
        except Exception:
            pass          # 重排是增强项，任何失败都不该影响检索

    ranked = ranked[:top_k]

    # ── 批量预取：把这轮循环里的 O(k) 次 SQL 降成 O(1) 次 ──
    #
    # 改前实测（top_k=10，一次查询 171 条 SQL）：每轮做 4 次单条查询
    #   SELECT ... FROM item WHERE uid=?                     k 次
    #   SELECT text FROM content_block ... kind='summary'    k 次
    #   _origin_of → SELECT origin FROM content_block WHERE id=?  k 次
    #   coverage.of_item → SELECT kind,COUNT ... GROUP BY       k 次
    # 另加 n_hits = sum(1 for h in hits if h["item_uid"]==uid)，对每个 uid
    # 扫一遍 hits —— |hits|=candidate_k=128 时是 1280 次比较。
    #
    # 代价界：改前 T(k) = O(k·SQL + k·|hits|)，改后 T(k) = O(SQL + |hits| + k log k)。
    # top_k=100 时前者是 400 次查询，后者仍是 5 次。
    _uids = [u for u, _i in ranked]
    _ph = ",".join("?" * len(_uids)) if _uids else "NULL"
    _items = {}
    _sums = {}
    _covs = {}
    if _uids:
        for r in con.execute(
                "SELECT uid,title,url,item_id,author_name,saved_at,published_at,"
                "duration_sec FROM item WHERE uid IN (" + _ph + ")", _uids):
            _items[r[0]] = r
        for r in con.execute(
                "SELECT item_uid, text FROM content_block "
                "WHERE item_uid IN (" + _ph + ") AND kind='summary' "
                "ORDER BY id", _uids):
            _sums.setdefault(r[0], r[1])      # ORDER BY id → 先到的是最小 id
        try:
            from bili_digest.quality import kb_cov as _covb
            for r in con.execute(
                    "SELECT item_uid, kind, COUNT(*) FROM content_block "
                    "WHERE item_uid IN (" + _ph + ") GROUP BY item_uid, kind", _uids):
                _covs.setdefault(r[0], {})[r[1]] = r[2]
        except Exception:
            _covs = {}
    # n_hits 一次算完：改前是 k × |hits| 次比较
    _nhits = {}
    for _h in hits:
        _nhits[_h["item_uid"]] = _nhits.get(_h["item_uid"], 0) + 1

    # coverage 也在这里一次算完（原本每轮调一次 of_item = 1 次 SQL，
    # 无字幕条目还要额外 2 次）。判断逻辑与 coverage.of_item 保持一致。
    _covd = {}
    for _u, _kinds in _covs.items():
        _n = sum(_kinds.values())
        _sub = bool(_kinds.get("subtitle") or _kinds.get("subtitle_seg"))
        _dm = bool(_kinds.get("danmaku"))
        _cm = bool(_kinds.get("comment"))
        _sum2 = bool(_kinds.get("summary"))
        if _n == 0:
            _lvl = "empty"
        elif _sub:
            _lvl = "full"
        elif _dm or _cm:
            _lvl = "partial"
        else:
            _lvl = "meta_only"
        _gaps = []
        if not _sub:
            _gaps.append("无字幕")
        if not _sum2:
            _gaps.append("无提炼")
        if not _dm and not _cm:
            _gaps.append("无弹幕评论")
        _covd[_u] = {"level": _lvl, "gap": "、".join(_gaps), "need_asr": (not _sub) and _n > 0}

    # 无字幕条目的 offset 上限：一次批量查（原本每条一次 MAX，随 k 增长）
    _need_asr = [u for u, c in _covd.items() if c.get("need_asr")]
    _MAXOFF = {}
    if _need_asr:
        _aph = ",".join("?" * len(_need_asr))
        try:
            for _r in con.execute(
                    "SELECT item_uid, MAX(offset_sec) FROM content_block "
                    "WHERE item_uid IN (" + _aph + ") GROUP BY item_uid", _need_asr):
                _MAXOFF[_r[0]] = _r[1]
        except Exception:
            _MAXOFF = {}

    # evidence 的 origin 必须预取：_origin_of 每次 1 次 SQL，而它出现在循环里。
    # 实测证据：消掉前三个 N+1 之后重测 top_k 扫描，SQL 数 5→50 时仍是 131→201，
    # 说明还有 O(k) 的查询没找出来 —— 就是这一处。
    _ORIGIN_CACHE = {}
    _bids = [info["evidence"].get("block_id") or info["evidence"].get("id")
             for _u, info in ranked]
    _bids = [b for b in _bids if b is not None]
    if _bids:
        _bph = ",".join("?" * len(_bids))
        try:
            for _r in con.execute(
                    "SELECT id, origin FROM content_block WHERE id IN (" + _bph + ")", _bids):
                _ORIGIN_CACHE[_r[0]] = _r[1] or "captured"
        except Exception:
            _ORIGIN_CACHE = {}

    out = []
    for uid, info in ranked:
        ev = info["evidence"]
        # 时间要在取出 item 之后才算（它依赖 published_at）
        _age = {"age_days": None, "age": "时间未知", "date": None}
        item = _items.get(uid)
        _age = describe_age(item[6] if item else None)
        _sumtxt = _sums.get(uid)
        out.append({
            "granularity": "item",
            "item_uid": uid,
            "item_id": item[3] if item else None,
            "title": item[1] if item else None,
            "url": item[2] if item else None,
            "author_name": item[4] if item else None,
            # 时间三件套 —— 此前结果里一个都没有，而数据一直在库里
            "published_at": item[6] if item else None,
            "age_days": _age["age_days"],
            "age": _age["age"],
            "date": _age["date"],
            "score": round(info["score"], 4),
            "evidence": {
                "kind": ev["kind"], "text": ev["text"],
                # block_id 是【item → block 上溯的唯一句柄】：
                # 没有它，item 粒度的返回只能看不能跳 —— 拿到 evidence 却
                # 调不了 kb_expand(block_id)。三层导航断在这里。
                "block_id": ev.get("block_id") or ev.get("id"),
                "offset_sec": ev.get("offset_sec"),
                "origin_hint": _ORIGIN_CACHE.get(ev.get("block_id") or ev.get("id"))
                               or _origin_of(con, ev),
            },
            "matched_kinds": sorted(info["all_kinds"]),
            "summary": _sumtxt,
            "n_hits": _nhits.get(uid, 0),
        })
        # 覆盖信息跟着结果走 —— 这样「库里没有」能分清是三种情况里的哪一种：
        #   ① 真没有   ② 有这条但只抓到标题   ③ 有弹幕评论但没字幕（说了什么不知道）
        # 纯元数据、零 token，只读块类型。
        _c = _covd.get(uid)
        if _c is not None:
            out[-1]["coverage"] = _c["level"]
            out[-1]["coverage_note"] = _c["gap"]
            # 没字幕的条目才需要 asr_hint。
            # ★ 原本这里调 coverage.of_item，那是 3 次 SQL（kind,COUNT / duration_sec /
            #   MAX offset）。实测 top_k=50 时它产生 15×3 = 45 次查询，是当时
            #   剩余随 k 增长的唯一来源 —— 而其中 duration_sec 我在 _items 里已经取过了。
            #   改成：kinds 用已预取的 _covs，duration 用 _items[7]，只有
            #   MAX(offset_sec) 走一次批量查询（一次覆盖全部无字幕条目）。
            if _c["need_asr"]:
                try:
                    from bili_digest.quality import kb_cov as _cov
                    # 用已预取的数据算出与 of_item 一致的结果，只补 offset 上限
                    _dur = (_items[uid][7] if _items.get(uid) else 0) or 0
                    _mx = _MAXOFF.get(uid)
                    _hint = _cov.asr_hint_from(_dur, _mx)
                    if _hint:
                        out[-1]["asr_hint"] = _hint
                except Exception:
                    pass
    # 把查询级的信号透传下去。
    # hybrid 把 query_vec_sim 挂在【首条】上（它描述的是整个查询，
    # 不是某一条结果），而上面按条目重组后那条就没了 ——
    # 于是 item 粒度的调用方拿不到它。
    # 实测踩到：低命中兜底想用它做判据，结果读到全是 None，兜底永不触发。
    for h in hits:
        if "query_vec_sim" in h:
            out[0] = dict(out[0], query_vec_sim=h["query_vec_sim"])
            break
    return out


def _origin_of(con, h) -> str:
    """查该块的 origin（captured / derived）"""
    if "origin" in h and h.get("origin"):
        return h["origin"]
    r = con.execute("SELECT origin FROM content_block WHERE id=?",
                    (h.get("block_id") or h.get("id"),)).fetchone()
    if r is None:
        return "captured"
    try:
        return r["origin"] or "captured"
    except (TypeError, IndexError):
        return r[0] or "captured"


def _aggregate_by_topic(con, hits, top_k) -> list[dict]:
    """主题级聚合：按 derived.topics 把命中的条目归组

    主题来自 LLM 提炼（每条目 3~6 个）。命中条目落到多个主题时，
    取「该主题下命中条目数最多」的那个作为归属 —— 这是主题的主要指向。
    """
    import json as _json
    uids = list({h["item_uid"] for h in hits})
    if not uids:
        return []
    ph = ",".join("?" * len(uids))
    topics_of = {}
    for r in con.execute(
            f"SELECT item_uid, content FROM derived WHERE kind='topics' "
            f"AND item_uid IN ({ph})", uids):
        try:
            topics_of[r["item_uid"]] = list(_json.loads(r["content"]))
        except (ValueError, TypeError):
            continue

    # 每个命中条目的最高分（用于给主题打分）
    best_by_item = {}
    for h in hits:
        s = _score_of(h)
        if h["item_uid"] not in best_by_item or s > best_by_item[h["item_uid"]][0]:
            best_by_item[h["item_uid"]] = (s, h)

    groups = {}
    for uid, (s, h) in best_by_item.items():
        ts = topics_of.get(uid) or []
        # 无主题的条目不参与主题级 —— 「（无主题）」既无信息量，
        # 又会因条目数凑巧较多而排到前面（实测过：4 个无关条目
        # 「逆天」「反向提醒」霸占首位，压过真正的「Frida」）
        for t in ts:
            g = groups.setdefault(t, {"topic": t, "items": [], "score": 0.0})
            g["items"].append({"item_uid": uid, "score": round(s, 4),
                               "evidence": h["text"][:80]})
            g["score"] = max(g["score"], s)

    # 排序以「分数」为主、「条目数」为辅：
    # 主题级的意义是「这个主题下有多少相关内容」，而分数反映相关性。
    # 只看条目数会让大而泛的主题压过小而准的主题。
    out = []
    for g in sorted(groups.values(), key=lambda x: (-x["score"], -len(x["items"]))):
        g["items"].sort(key=lambda x: -x["score"])
        g["n_items"] = len(g["items"])
        g["score"] = round(g["score"], 4)
        g["granularity"] = "topic"
        out.append(g)
    return out[:top_k]


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="统一检索入口（按粒度）")
    ap.add_argument("query")
    ap.add_argument("--granularity", "-g", default="block",
                    choices=GRANULARITIES)
    ap.add_argument("--top-k", type=int, default=8)
    ap.add_argument("--mode", default="hybrid", choices=("hybrid", "partitioned"))
    ap.add_argument("--since")
    a = ap.parse_args()

    import sqlite3
    from bili_digest.paths import DB, VEC, EMBED_MODEL
    from bili_digest.retrieve import rag_core as rc
    con = sqlite3.connect(str(DB))
    con.row_factory = sqlite3.Row

    model = None
    if a.mode == "partitioned":
        from bili_digest.retrieve import partitioned_search as ps
        vi = ps._load_index()
        from fastembed import TextEmbedding
        model = TextEmbedding(model_name=EMBED_MODEL,
                              cache_dir=str(paths.MODELS_DIR))
    else:
        vi = rc.VectorIndex(str(VEC))

    kw = {}
    if a.since:
        kw["since"] = a.since
    res = retrieve(con, vi, a.query, granularity=a.granularity,
                   top_k=a.top_k, mode=a.mode, model=model, **kw)

    print(f"  「{a.query}」  粒度={a.granularity}  链路={a.mode}\n")
    for i, r in enumerate(res, 1):
        if a.granularity == "block":
            print(f"  [{i}] {_score_of(r):.3f} [{r['kind']}] {r['text'][:56]}")
        elif a.granularity == "item":
            print(f"  [{i}] {r['score']:.3f} 《{str(r['title'])[:36]}》"
                  f"  命中 {r['n_hits']} 块 {r['matched_kinds']}")
            ev = r["evidence"]
            print(f"        证据[{ev['kind']}/{ev['origin_hint']}] {ev['text'][:52]}")
            if r["summary"]:
                print(f"        摘要: {r['summary'][:56]}")
        else:
            print(f"  [{i}] {r['score']:.3f} 「{r['topic']}」"
                  f"  {r['n_items']} 个条目")
            for it in r["items"][:3]:
                print(f"        {it['score']:.3f} {it['evidence'][:52]}")
    con.close()


if __name__ == "__main__":
    main()
