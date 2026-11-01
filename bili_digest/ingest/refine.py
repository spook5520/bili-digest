#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
refine —— 提炼流水线（cache → knowledge 的自动流转）

对应需求原话：「有的数据可建立缓存可后续积压整理继续提炼或者丢弃」

之前的缺陷：
  lifecycle 只做了「分级」（该不该留），没有「提炼」（如何处理）。
  cache 状态的条目永远停在 cache，没有向上的通道。

流水线（每步都可断点，失败不阻塞后续条目）：
  1. 挑选     从 cache 里按收藏时间/热度排出待处理队列
  2. 采集     抓内容（复用 bili_digest，已抓过的跳过）
  3. 入库     导入 knowledge.db（content_block）
  4. 提炼     LLM 生成 summary/key_points/topics/insights（extract.py）
  5. 重评     带新内容重新评分 → 达阈值则升 knowledge，无价值则降 discarded
  6. 索引     增量建索引（FTS + 向量）

设计取舍：
  · 抓取受节流约束，所以默认 --limit 小批量，避免触发风控
  · 提炼是 LLM 调用（有成本），所以先抓后提炼，避免为无内容条目花钱
  · 每步写 job_log，中断后可从日志看出进度
"""

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


import json
import random
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from bili_digest.paths import DB, DIGEST_DIR, bili_uid

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent
# 仓库根 —— 分目录后 HERE 是子目录，凡是需要「以项目为工作目录」的地方用 ROOT。
# 判据：子进程的 cwd、需要相对项目根解析的路径。
ROOT = paths.HERE   # 包化后 HERE 的祖先深度变了，用 paths.HERE 而不是数 parent

from bili_digest.schema.core_schema import (KIND_META, connect, log_job, now_sec, upsert_item)
from bili_digest.quality.lifecycle import DISCARD_THRESHOLD, KEEP_THRESHOLD, sweep

PY = sys.executable


class FetchThrottle:
    """refine 专用的跨视频抓取节流

    ── 实测标定（不是拍脑袋）──
    一个视频约 10+ 个请求（meta 1 + 字幕 1~2 + 弹幕 3~5 分段 + 评论 2~3 分页 + 广告 1），
    而 B站风控按「请求密度」而非「视频数」计。
    实测：
      3s 间隔  → 连续抓 2~4 个视频即 412
      但单独跑任意一个数据源都能成功（风控解除后）→ 说明是累积型，不是单接口问题
    对照 bili_shelf：它的冷却策略是「每 200 个视频休 22s」，但那是分页场景
    （每页 1 个请求装 20 个视频），请求密度比这里低一个数量级，不能照搬。

    因此基线提到 15s，并保留风控翻倍与自动中止：
      基线 15s + 每 20 个 +5s（封顶 40s）
      命中风控翻倍（最多 ×8）
      连续风控达阈值直接中止，而不是把账号拖进更长封控

    代价：306 个条目约 (15+15)×306 ≈ 2.5 小时。这是必须接受的成本 ——
    硬撑换来的不是速度，是更长的封控期。
    """

    def __init__(self, base_ms: int = 15000, max_ms: int = 40000):
        self.base_ms = base_ms
        self.max_ms = max_ms
        self.n = 0
        self.risk = 0
        self.risk_streak = 0

    def gap_ms(self) -> int:
        gap = min(self.base_ms + (self.n // 20) * 5000, self.max_ms)
        gap *= (2 ** min(self.risk, 3))
        return int(gap * random.uniform(0.85, 1.15))

    def wait(self, verbose: bool = True) -> float:
        """抓取前等待；第一个不等待"""
        if self.n == 0:
            return 0.0
        gap = self.gap_ms() / 1000
        if verbose and gap >= 1:
            print(f"      等待 {gap:.1f}s（第 {self.n} 个，风控级别 {self.risk}）")
        time.sleep(gap)
        return gap

    def note(self, ok: bool, msg: str) -> None:
        self.n += 1
        is_risk = (not ok) and ("412" in str(msg) or "风控" in str(msg))
        if is_risk:
            self.risk = min(self.risk + 1, 3)
            self.risk_streak += 1
        elif ok:
            self.risk = max(0, self.risk - 1)
            self.risk_streak = 0

    def should_abort(self, threshold: int = 4) -> bool:
        """连续风控过多就停手，避免把账号拖进更长的封控"""
        return self.risk_streak >= threshold

    def status(self) -> str:
        return f"已抓 {self.n} 个，风控级别 {self.risk}，连续风控 {self.risk_streak}"


def _raw_complete(path, sources: str) -> bool:
    """raw.sqlite 是否算「已抓完」—— 优先看抓取端留下的完成标记

    ★ 判据的演化（两轮实测各暴露一种误判）：
      第一版：只判「文件是否存在」
        → 抓残的档（表建好、meta 有、内容表全空）被判「已抓」，永远不补。
          实测某条抓残档：raw.sqlite 32KB、meta 15 行、四张内容表 0 行。
      第二版：判「要求的内容源是否有数据」
        → 误伤「本来就没字幕」的视频。实测某条 3470 块弹幕评论的条目（
          无字幕）在 sources=meta,sub 下被判不完整 → 会无限重抓。

    两者都不成立的根因是：从结果【看不出意图】——
    「内容表为空」既可能是「抓失败」，也可能是「本来就没有」。
    所以让抓取端把意图写下来：save_sqlite 现在会写 meta['_done_sources']，
    记录【本次跑完了、抓的是哪几路】。

    判定顺序：
      ① 有 _done_sources → 抓完了（内容多少是事实，不是失败）→ 完整
      ② 没有标记（旧档）→ 退回内容判据，但只用【保守】规则：
         要求了内容源却【所有内容表都空】且【只有 meta】→ 判为抓残
         （单项缺失不判，避免误伤「没字幕但有弹幕」这类正常情形）
    """
    import sqlite3 as _s
    if not path.exists():
        return False
    try:
        con = _s.connect(str(path))
        # ① 优先看完成标记
        try:
            r = con.execute("SELECT v FROM meta WHERE k='_done_sources'").fetchone()
            if r and (r[0] or "").strip():
                con.close()
                return True
        except _s.OperationalError:
            pass
        # ② 旧档：退回保守的内容判据
        content_tables = ("subtitle", "danmaku", "reply", "ad")
        wanted = any(s.strip() in ("sub", "dm", "reply", "ad")
                     for s in (sources or "").split(","))
        if not wanted:
            con.close()
            return True
        have_any = False
        for t in content_tables:
            try:
                if con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] > 0:
                    have_any = True
                    break
            except _s.OperationalError:
                pass
        con.close()
    except Exception:
        return False
    return have_any


def step_fetch(bvid: str, timeout: int = 300,
               sources: str = "meta,sub,dm,reply,ad",
               force: bool = False) -> tuple[bool, str]:
    """调 bili_digest 抓内容。已有 raw.sqlite 且内容完整则跳过（除非 force）。

    sources 决定请求数，直接决定风控压力：
      全量 meta,sub,dm,reply,ad  ≈ 8~12 请求/视频 → 连续 2~4 个就 412
      精简 meta,sub              ≈ 2~3 请求/视频  → 风控压力降约 4 倍
    LLM 提炼主要依赖字幕（信息密度最高），所以首轮覆盖用精简模式，
    弹幕/评论只对已进 knowledge 档的条目按需补抓。

    force=True 用于补抓：早期抓取用的源不含 dm/reply，raw.sqlite 里
    本来就没有那些数据，不重抓就永远补不上。

    ★「已存在」的判断已改为【内容完整】（见 _raw_complete）——
      只判文件存在会让抓残的档永久卡住（实测某条抓残档）。
    """
    raw = DIGEST_DIR / bvid / "raw.sqlite"
    if raw.exists() and not force:
        if _raw_complete(raw, sources):
            return True, "已存在"
        # 抓残了 → 当作要重抓，但仍留备份（残档里可能已有 meta 可用）
        bak = raw.with_suffix(".sqlite.bak")
        try:
            import shutil
            shutil.copy2(raw, bak)
        except OSError:
            pass
        force = True
    if raw.exists() and force:
        # 重抓前备份：raw.sqlite 是采集结果，覆盖不可逆
        bak = raw.with_suffix(".sqlite.bak")
        try:
            import shutil
            shutil.copy2(raw, bak)
        except OSError:
            pass
    cmd = [PY, "-m", "bili_digest.ingest.fetcher", bvid,
           f"--sources={sources}", "--strip-ad"]
    try:
        # ★ cwd 必须是【仓库根】，不是 HERE。
        #
        # 为什么：fetcher.py 的输出根目录基于 cwd 解析，而模块分目录后
        # HERE 变成了 ingest/ —— 于是输出漂移到 ingest/bili-digest-out/，
        # 而 step_import 找的是根目录那份 DIGEST_DIR，报「raw.sqlite 不存在」。
        # 实测：一批 8 条全部采集成功、入库全失败、库外多了 8 个目录。
        #
        # 这类问题是分目录的典型副作用：**移动文件会让「相对的相对」失效** ——
        # HERE 从"根"变成"子目录"，而依赖它做 cwd 的代码语义静默改变。
        r = subprocess.run(cmd, cwd=str(ROOT), capture_output=True,
                           timeout=timeout)
        if r.returncode == 0:
            return True, "ok（重抓）" if force else "ok"
        err = (r.stderr or r.stdout or b"").decode("utf-8", "replace")
        return False, err.strip().splitlines()[-1][:100] if err.strip() else "失败"
    except subprocess.TimeoutExpired:
        return False, "超时"
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:60]}"


def step_import(con, bvid: str) -> dict:
    """把 raw.sqlite 导入 knowledge.db"""
    import importlib
    from bili_digest.adapters import adapters
    importlib.reload(adapters)
    raw = DIGEST_DIR / bvid / "raw.sqlite"
    if not raw.exists():
        return {"error": "raw.sqlite 不存在"}
    return adapters.import_digest(con, raw)


def step_judge(con, uid: str, verbose: bool = False):
    """判定并更新 lifecycle（**不调 LLM**）

    独立成一步，因为判定与提炼是两件事：
      · 判定只看素材量与类型证据，纯本地计算
      · 提炼要花 LLM 调用
    分开后「已有提炼但判定没过」的条目可以只补判定，不重复花钱。

    写回 lifecycle 的 content_kind（多值，用 + 连接）与 extractable
    （NULL 未抓取 / 1 可提炼 / 0 素材不足）。
    """
    from bili_digest.distill import classify

    v = classify.classify_item(con, uid)
    ex_val = None if v.extractable is None else (1 if v.extractable else 0)
    try:
        con.execute("UPDATE lifecycle SET content_kind=?, extractable=? "
                    "WHERE item_uid=?", ("+".join(v.content_kinds), ex_val, uid))
    except sqlite3.OperationalError:
        pass          # 列不存在（未迁移）时忽略
    if verbose:
        print(f"      判定 {'+'.join(v.content_kinds)} · {v.reason}")
    return v


def step_extract(con, uid: str, verbose: bool = False,
                 force: bool = False) -> bool:
    """提炼单条（先判定素材够不够）

    三个结论独立：
      content_kinds  内容类型（可多值，仅作元数据）
      extractable    素材够不够提炼
      retain         是否保留（恒为真 —— 收藏即保留信号）

    extractable=0 时不调 LLM，但内容照常留在库里并可检索 ——
    「总结」与「保留」是两件事。
    """
    v = step_judge(con, uid, verbose)
    if v.extractable is False:
        if verbose:
            print(f"      不提炼：{v.reason}")
        return False

    from bili_digest.distill import extract
    try:
        extract.ensure_table(con)
        res = extract.extract_item(con, uid, force=force, verbose=False)
        return bool(res)
    except Exception as e:
        print(f"      提炼失败 {type(e).__name__}: {str(e)[:60]}")
        return False


def step_segment(verbose=False) -> dict:
    """增量切字幕段

    为什么必须放在索引之前：
      新抓的字幕只有「行」没有「段」。实测有 6 条有字幕但无段落
      —— 它们是 seg_boundary 跑完之后才抓的，没经过分段处理。
      不切段的后果：分区检索的 seg 分区缺这些内容，
      而且字幕行（连续语流）本身判别力弱（R@1 67.3%）。
    """
    try:
        from bili_digest.distill import seg_boundary as sb
        r = sb.build(incremental=True, verbose=False)
        return {"segments": r["segments"], "items": r["items"]}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {str(e)[:70]}"}


def step_index(verbose=False) -> dict:
    """增量建索引

    顺序（不能反）：派生物入检索 → FTS → 向量。

    为什么必须先 sync_derived：提炼结果存在 derived 表（JSON），
    要先渲染成 content_block（可检索的内容块），索引才有东西可建。
    此前这里只有 build_fts + build_vec，缺了 sync 这一步 ——
    于是 `batch_refine` 跑完的提炼结果【只进 derived、不进 content_block】，
    检索不到。实测全库曾缺 14 条，这是其中一部分的直接原因
    （另一部分来自 kb.py derive，已在 extract_item 末尾补上）。
    """
    try:
        from bili_digest.tools import build_kb_index as bi
        con = connect(DB)
        con.row_factory = sqlite3.Row
        derived_added = 0
        # 只同步「有 derived 但还没渲染进 content_block」的条目。
        # 此前传的是 None（=全库），对 1258 条逐个重渲染 —— 而这里需要补的
        # 通常只有刚提炼的那几条。docstring 说「增量建索引」，实现也该是增量的。
        try:
            from bili_digest.ingest.migrate_unify_content import sync_derived
            pending = [r[0] for r in con.execute(
                "SELECT DISTINCT d.item_uid FROM derived d "
                "WHERE NOT EXISTS(SELECT 1 FROM content_block cb "
                "                 WHERE cb.item_uid = d.item_uid)")]
            for u in pending:
                added = sync_derived(con, u, verbose=False)
                derived_added += sum(added.values()) if added else 0
        except Exception as e:
            print(f"    [!] 派生物入检索失败：{type(e).__name__}: {str(e)[:50]}")
        mode, n_fts = bi.build_fts(con, verbose=False, incremental=True)
        # 向量增量：不 rebuild，只补新增
        r = bi.build_vec(con, verbose=False, rebuild=False)

        # ── 结构新鲜度：内容变了，依赖它的结构该重建 ──
        #
        # 为什么接在这里：这条链已经是「抓完 → 提炼完 → 补索引」，
        # 而 edge / community 也是「依赖内容的派生结构」—— 此前没有任何地方
        # 在内容变化后重建它们。实测后果：边建于 53 小时前，而内容一直在进，
        # 于是 shared_topic 只有 192 条（理论上可连 34857），59% 的节点孤立。
        #
        # 只在「确实陈旧且增量够多」时重建（graph/refresh.py 内有判据），
        # 失败也不该让整个收尾挂掉 —— 它只是收尾的最后一步。
        struct = {}
        try:
            from bili_digest.graph import refresh
            struct = refresh.refresh(con, verbose=False)
        except Exception as e:
            struct = {"error": f"{type(e).__name__}: {str(e)[:60]}"}
        con.close()
        return {"fts": n_fts, "derived_added": derived_added,
                "struct": struct, **r}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {str(e)[:70]}"}


def queue_preview(con, limit: int = 10, order: str = "empty") -> dict:
    """抓取队列的**只读预览** —— 不改排序，只把「为什么是这几条」显示出来

    ★ 为什么是预览而不是新队列（实测依据，2026-11-01）：
      538 个空壳里，标题命中开放问题（agenda 判据 overlap>=2）的是 **0 条** ——
      问题池 3 条讲的都是技术方向，而空壳标题里一个相关词都没有。
      也就是说「按你关心的问题排抓取队列」在这批数据上零区分度；
      而 value 序（已有的相关排序）自己就会报「候选全是空壳，标题不可信，先抓了再看」。
      时长维度 empty 序已经做了（180~1800 秒优先 + 时长升序），
      新增一个队列只会重复它。

      真正的缺口是**可判断性**：empty 序挑出前 10 条，人看不出「为什么是它们」。
      所以这里只把依据算出来显示，排序仍然只有 pick_queue 一处实现（单一真相源）。
    """
    rows = pick_queue(con, limit, order=order)
    out = []
    for r in rows:
        uid = r["uid"]
        nb = con.execute("SELECT COUNT(*) FROM content_block WHERE item_uid=?",
                         (uid,)).fetchone()[0]
        same_up = con.execute("""
            SELECT COUNT(*) FROM item j WHERE j.author_uid=(
              SELECT author_uid FROM item WHERE uid=?) AND j.uid<>?
              AND EXISTS(SELECT 1 FROM content_block b WHERE b.item_uid=j.uid)
            """, (uid, uid)).fetchone()[0]
        dur = r["duration_sec"] or 0
        out.append({
            "uid": uid, "title": r["title"] or "", "duration_sec": dur,
            "blocks": nb,
            "in_band": 180 <= dur <= 1800,
            "same_up": same_up,
        })
    return {"order": order, "items": out,
            "n_queue": len(out),
            "est_sec": round(len(out) * 20, 1)}


def pick_queue(con, limit: int, order: str = "saved",
               respect_block: bool = True) -> list[dict]:
    """挑待提炼的条目（cache 且无 derived 记录）

    respect_block=True 时剔除命中屏蔽库的条目：
    屏蔽是硬过滤，不参与打分，也不该消耗抓取配额与 LLM 调用。

    同时剔除「已判定不值得提炼」的条目（content_kind 属硬跳过类）：
    它们不会产出 derived 记录，若不排除就会被反复选中、反复抓取。
    注意只排除【确定】不值得的（worth_digesting is False），
    unknown 仍进队列 —— 内容抓完后可能判定为值得。
    """
    # ★ hot 要同时认两个键：'play' 与 'view'。
    #
    # 同一语义（播放量）在 extras 里有两个键名，因为有两个写入方：
    #   import_collections  写 'play'   （从 shelf.db 导入时）—— 实测 1125 条
    #   adapters/抓取        写 'view'   （抓到统计后）      —— 实测  133 条
    # 而这里原先只读 'view'，于是【992 条读不到、静默退化为 0】——
    # hot 排序对绝大多数条目等于没排序。
    #
    # 为什么在读取侧兼容而不是统一写入：历史数据已经那样了，
    # 改写入只能救新条目，救不了库里已有的。读取侧兼容才是一次修好。
    #
    # ★ empty：按「块数升序 + 时长降序」排 —— 补空壳，且优先补长的。
    #
    # 背景（盘家底时发现的真事）：库里 1269 个条目里 722 个（57%）一个块都没有，
    #   连 meta 都没有，于是在检索里完全不可见，只占着「1269 条」这个数字。
    #   用户问一件事，我可能答「库里没有」，而实际上其中有，只是没抓。
    #
    # ★ 这里我写过一版错的理由，留作记录：
    #   我原以为「hot 序永远排不到空壳，因为它们没播放量、被 COALESCE 压到 0」，
    #   并据此说 hot 是个结构性盲区。**查数据后不成立**：
    #     722 个空壳里 720 个【有】view/play（抓元信息时记了），只有 2 个没有。
    #   所以 hot 序对空壳基本都有效。我没有验证就写了那个论证。
    #
    #   而 empty 序仍然值得留着，理由换成真实的：它提供的是【另一个维度】——
    #     hot   补【最热门的】空壳
    #     empty 补【最长的】空壳（长视频信息密度通常更高，补一条更值）
    #   empty 同时把「块数」放在第一位，所以对那两个没播放量的空壳也有效。
    order_sql = {
        "saved": "COALESCE(i.saved_at,0) DESC",
        "hot": ("COALESCE(json_extract(i.extras,'$.view'),"
                "json_extract(i.extras,'$.play'),0) DESC"),
        "short": "COALESCE(i.duration_sec,999999) ASC",
        # ★ empty 的时长排序：中等时长优先，而不是最长的优先。
        #
        # 第一版写的是「块数升序 + 时长降序」，实测挑出来的前五条是
        # 48.2 小时 / 10.4 小时 / 6.4 小时 / 4.6 小时 / 3.7 小时 —— 全是抓不动的合集。
        # 而 722 个空壳的真实分布是：
        #   <3 分 291 · 3~15 分 339 · 15~30 分 46 · 30~60 分 23 · >2 小时 8
        # 主体在 3~15 分（339 条），按单条 20 秒估，<3分+3~15分 共 630 条约 3.5 小时。
        #
        # 所以按「180~1800 秒优先，其余随时长升序」排：
        #   先补性价比最高的那一大群，超长的自然沉到后面。
        "empty": ("(SELECT COUNT(*) FROM content_block b WHERE b.item_uid = i.uid) ASC,"
                  " CASE WHEN COALESCE(i.duration_sec,0) BETWEEN 180 AND 1800"
                  " THEN 0 ELSE 1 END ASC,"
                  " COALESCE(i.duration_sec,999999) ASC"),
        # ★ value：按「与开放问题的相关性」再按热度。
        #
        # 前四种排序全是【客观属性】（收藏时间 / 播放量 / 时长 / 块数），
        # 没有一条来自「我关心什么」。而库里那期批判「第二大脑」的视频说得很清楚：
        # 只按客观属性囤，和留在原处没区别；要有【已定义的问题】当筛子。
        #
        # 相关性的判断在 Python 里做（分词交集，SQL 表达不了），
        # 所以这条走下面的特殊路径：先按热度取一批，再用 agenda 打分重排。
        "value": ("COALESCE(json_extract(i.extras,'$.view'),"
                  "json_extract(i.extras,'$.play'),0) DESC"),
    }.get(order, "COALESCE(i.saved_at,0) DESC")

    # 队列排除「已判定素材不足」的条目（extractable = 0）。
    # 为什么要排除：它们不会产出 derived 记录，不排除就会被反复选中、反复抓取。
    # 不要排除 NULL（尚未抓取）—— 抓取后才判得准。
    skip_sql = " AND (l.extractable IS NULL OR l.extractable <> 0)"
    params = []

    # 多取一些，过滤后再截断到 limit
    fetch_n = limit * 3 if respect_block else limit
    rows = con.execute(f"""
        SELECT i.uid, i.item_id, i.title, i.duration_sec
        FROM item i
        JOIN lifecycle l ON l.item_uid = i.uid
        LEFT JOIN derived d ON d.item_uid = i.uid AND d.kind='summary'
        WHERE l.tier = 'cache' AND d.id IS NULL{skip_sql}
        ORDER BY {order_sql}
        LIMIT ?
    """, (*params, fetch_n)).fetchall()

    # value 序：先按热度取一批，再用「与开放问题的相关性」重排。
    # 只对候选集重排，成本是几百次分词交集，零 token。
    if order == "value" and rows:
        try:
            from bili_digest.quality import agenda as _ag
            qs = _ag.open_questions(con)
            if qs:
                _qtok = [(qid, q, _ag._tokens(q)) for qid, q in qs]
                scored = []
                for r in rows:
                    toks = _ag._tokens(r["title"] or "")
                    best = max((len(t & toks) for _i, _q, t in _qtok), default=0)
                    scored.append((best, r))
                scored.sort(key=lambda x: -x[0])     # 稳定排序，同分保持热度序
                rows = [r for _s, r in scored]
                hit = sum(1 for s, _r in scored if s >= 2)
                if hit:
                    print(f"  value 序：{hit} 条与开放问题相关，排在最前")
                else:
                    # 静默退化最危险：用户以为按「我关心的事」排了，其实是热度序。
                    #
                    # 还要说清【为什么】没有相关的 —— 实测踩到：登记了「安卓逆向 hook
                    # 怎么做」，value 序仍报「候选 15 条里没有相关」，因为候选是空壳，
                    # 而空壳的标题往往与它真正的内容无关（标题像娱乐向，讲的却是
                    # 技术内容）。value 序只看标题，所以这种情况必然发生。
                    #
                    # 区分两种情形，给的下一步完全不同：
                    #   · 候选里有已提炼的条目 → 是这个方向库里确实没有待抓内容
                    #   · 候选全是空壳         → 标题不可信，先把它们抓了再看
                    _with_sum = con.execute(
                        "SELECT COUNT(*) FROM item i WHERE i.uid IN (%s) AND "
                        "EXISTS(SELECT 1 FROM derived d WHERE d.item_uid=i.uid)"
                        % ",".join("?" * len(rows)),
                        [r["uid"] for r in rows]).fetchone()[0]
                    print(f"  value 序：候选 {len(rows)} 条里没有与开放问题相关的"
                          f"（问题池 {len(qs)} 条）—— 已退化为热度序")
                    if _with_sum == 0:
                        print("    候选全是空壳，标题往往与真正的内容无关 —— "
                              "先把这批抓了（含内容后再对照才准）")
                    else:
                        print(f"    候选里 {_with_sum} 条已有提炼，说明这个方向"
                              f"库里确实没有待抓内容 —— 要么去 discover 搜新的，"
                              f"要么先在 kb question 里细化问题")
            else:
                print("  value 序：问题池为空 —— 退化为热度序。"
                      "先 kb question --add 登记几个长期问题")
        except Exception as e:
            print(f"  [!] value 排序失败（退回热度序）: {type(e).__name__}: {str(e)[:50]}")

    if respect_block and rows:
        try:
            from bili_digest.distill import block_plus
            keep, blocked = block_plus.filter_queue(con, rows)
            if blocked:
                print(f"  屏蔽库剔除 {len(blocked)} 条："
                      f"{[b['reason'] for b in blocked[:3]]}")
            rows = keep[:limit]
        except Exception as e:
            print(f"  [!] 屏蔽过滤失败（继续）: {type(e).__name__}: {str(e)[:50]}")
    return rows[:limit]


def refine(limit: int = 5, order: str = "saved", do_extract: bool = True,
           do_index: bool = True, dry: bool = False,
           sources: str = "meta,sub,dm,reply,ad",
           throttle: "FetchThrottle | None" = None) -> dict:
    con = connect(DB)
    con.row_factory = sqlite3.Row

    queue = pick_queue(con, limit, order)
    if not queue:
        print("  没有待提炼的 cache 条目（可能都处理过了）")
        con.close()
        return {"total": 0}

    print(f"  队列 {len(queue)} 条（order={order}）")
    if dry:
        for i, r in enumerate(queue, 1):
            m, s = divmod(r["duration_sec"] or 0, 60)
            print(f"    [{i}] {r['item_id']:<14} {m:>3}:{s:02d}  {str(r['title'])[:44]}")
        con.close()
        return {"total": len(queue), "dry": True}

    # imported_bvs 逐条记「哪几条真的进了库」—— 批处理需要它来区分
    # 「这批成功了」和「这批跑过但一条没进来」，否则 done 会假性增长（实测 403 条假 done）。
    st = {"total": len(queue), "fetched": 0, "imported": 0, "imported_bvs": [],
          "extracted": 0, "promoted": 0, "discarded": 0, "failed": 0}
    th = throttle or FetchThrottle()

    from bili_digest.quality import budget as _bg

    for i, r in enumerate(queue, 1):
        bvid, uid = r["item_id"], r["uid"]
        print(f"\n  [{i}/{len(queue)}] {bvid}  {str(r['title'])[:42]}")

        # 自主动作预算 —— 链式动作（抓取 → 切段 → 索引）只在这个入口记一次账。
        #
        # 为什么拦入口而不是每个下游：下游没有独立的授权语义，它们只是同一次
        # 动作的阶段；每段都扣会让额度随实现细节漂移 —— 同样抓 40 条，
        # 切不切段、索引几次会得到不同成本，预算值就失去可比性。
        # 下游该管的是「规模」（全量重建走 rebuilds 维度，由 selfheal 与
        # kb index 各自的入口负责），不是「这次动作是否被授权」。
        try:
            _bg.check(con, actor="refine", step="refine:fetch",
                      llm=1 if do_extract else 0)
        except _bg.BudgetStop as e:
            print(f"  [预算] 停在 {bvid}：{str(e).splitlines()[0]}")
            st["blocked"] = str(e).splitlines()[0]
            break

        # 0) 跨视频节流：bili_digest 内部只限速单视频内的请求，
        #    不加这一层会连续触发 412（实测第 4 个就开始失败）
        th.wait()

        # 1) 采集
        ok, msg = step_fetch(bvid, sources=sources)
        th.note(ok, msg)
        if not ok:
            print(f"      采集失败: {msg}")
            st["failed"] += 1
            log_job(con, bili_uid(bvid), "refine:fetch", "fail", msg,
                    actor="refine", rows=0, reversible=True)
            con.commit()
            if th.should_abort():
                print(f"\n  [!] 连续风控 {th.risk_streak} 次，中止本轮以免封控加重"
                      f"（{th.status()}）")
                st["aborted"] = True
                break
            continue
        st["fetched"] += 1
        print(f"      采集 ok（{msg}）")

        # 2) 入库
        r2 = step_import(con, bvid)
        if r2.get("error") or r2.get("skipped"):
            print(f"      入库跳过: {r2}")
            st["failed"] += 1
            continue
        st["imported"] += 1
        st["imported_bvs"].append(bvid)
        n_blocks = sum(v for v in (r2.get("blocks") or {}).values()
                       if isinstance(v, int)) if isinstance(r2.get("blocks"), dict) else 0
        print(f"      入库 {n_blocks} 块")

        # 3) 提炼（先判断值不值得 —— 音乐/娱乐/超短内容跳过 LLM）
        #    为什么要先判断：对一首歌跑 LLM 提炼是纯浪费（token + 时间），
        #    产出的 summary 也没使用价值。但内容本身照常入库与检索 ——
        #    「值不值得提炼」与「值不值得收藏」是两个不同的问题。
        if do_extract:
            if step_extract(con, uid):
                st["extracted"] += 1
                print(f"      提炼 ok")
            else:
                print(f"      提炼跳过")

        # 4) 重评（带新内容）
        con.commit()
        log_job(con, bili_uid(bvid), "refine", "ok", f"blocks={n_blocks}",
                actor="refine", rows=n_blocks, reversible=True)

    # 被预算拦下时，整条链都不该继续：抓取、切段、索引是同一次动作的三段，
    # 只拦第一段而让后两段照跑，等于「停了」这件事没发生 —— 实测过这个失误：
    # 拦住 fetch 之后，do_index 仍会把全库切段 + 建索引跑一遍。
    if st.get("blocked"):
        print("\n  [预算] 已停在抓取阶段：本轮不切段、不建索引、不重评")
        con.close()
        return st

    # 5) 全库重评 + 索引
    print()
    r = sweep(con, apply=True)
    for t, n in sorted(r["by_tier"].items(), key=lambda x: -x[1]):
        print(f"    分级 {t:<12} {n}")
        if t == "knowledge":
            st["promoted"] = n
        elif t == "discarded":
            st["discarded"] = n

    if do_index:
        # 顺序要紧：新抓的字幕只有「行」没有「段」，必须先切段再建索引
        # （实测有 6 条因为漏了这一步而永久停在「有字幕无段落」状态）
        print("  切字幕段…")
        sr = step_segment()
        print(f"    {sr}")
        print("  建索引…")
        ir = step_index()
        print(f"    {ir}")

    con.close()
    return st


def add_cli_args(p, with_db: bool = False):
    """参数定义（单一来源）

    kb.py 与 refine.py 共用，避免两处各写一遍导致参数漂移 ——
    实际发生过：kb.py refine 缺 --sources / --base-gap，
    而这两个正是抓取风控修复的关键参数。
    """
    p.add_argument("--limit", type=int, default=5)
    p.add_argument("--order", default="saved", choices=["saved", "hot", "short"],
                   help="队列排序：saved=收藏时间 / hot=播放量 / short=时长")
    p.add_argument("--sources", default="meta,sub,dm,reply,ad",
                   help="抓取哪些数据源。精简为 meta,sub,reply 可把请求数从 8~12 降到 4~5，"
                        "风控压力降约一半（LLM 提炼主要靠字幕，评论是判别力第二高的内容源）")
    p.add_argument("--base-gap", type=int, default=None,
                   help="抓取间隔毫秒；缺省按 sources 自动（精简 5s / 全量 15s）")
    p.add_argument("--no-extract", action="store_true")
    p.add_argument("--no-index", action="store_true")
    p.add_argument("--dry", action="store_true", help="只列队列，不执行")
    return p


def _throttle_for(a) -> "FetchThrottle | None":
    """按参数决定节流：精简数据源时请求数少得多，间隔可以缩短
    （15s 基线是按全量的 8~12 请求/视频标定的）"""
    if getattr(a, "base_gap", None) is not None:
        return FetchThrottle(base_ms=a.base_gap)
    src = (getattr(a, "sources", "") or "").strip()
    # 精简模式：meta,sub,reply ≈ 4~5 请求/视频（比全量少一半）
    lean = {"meta,sub,reply", "meta,sub", "sub", "meta", "meta,reply"}
    if src in lean:
        return FetchThrottle(base_ms=5000, max_ms=15000)
    return None


def run(a, con=None) -> dict:
    """共用入口：从 argparse 结果跑一次提炼"""
    return refine(limit=a.limit, order=a.order,
                  do_extract=not a.no_extract, do_index=not a.no_index,
                  dry=a.dry, sources=a.sources,
                  throttle=_throttle_for(a))


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="提炼流水线（cache → knowledge）")
    add_cli_args(ap)
    a = ap.parse_args()

    t0 = time.time()
    st = run(a)
    print(f"\n  完成: {json.dumps(st, ensure_ascii=False)}")
    print(f"  耗时 {time.time()-t0:.1f}s")
