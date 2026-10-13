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

import json
import random
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from paths import DB, DIGEST_DIR, bili_uid

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))

from core_schema import (KIND_META, connect, log_job, now_sec, upsert_item)
from lifecycle import DISCARD_THRESHOLD, KEEP_THRESHOLD, sweep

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
    cmd = [PY, str(HERE / "bili_digest.py"), bvid,
           f"--sources={sources}", "--strip-ad"]
    try:
        r = subprocess.run(cmd, cwd=str(HERE), capture_output=True,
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
    import adapters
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
    import classify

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

    import extract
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
        import seg_boundary as sb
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
        import build_kb_index as bi
        con = connect(DB)
        con.row_factory = sqlite3.Row
        derived_added = 0
        try:
            from migrate_unify_content import sync_derived
            added = sync_derived(con, None, verbose=False)
            derived_added = sum(added.values()) if added else 0
        except Exception as e:
            print(f"    [!] 派生物入检索失败：{type(e).__name__}: {str(e)[:50]}")
        mode, n_fts = bi.build_fts(con, verbose=False)
        # 向量增量：不 rebuild，只补新增
        r = bi.build_vec(con, verbose=False, rebuild=False)
        con.close()
        return {"fts": n_fts, "derived_added": derived_added, **r}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {str(e)[:70]}"}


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
    order_sql = {
        "saved": "COALESCE(i.saved_at,0) DESC",
        "hot": "COALESCE(json_extract(i.extras,'$.view'),0) DESC",
        "short": "COALESCE(i.duration_sec,999999) ASC",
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

    if respect_block and rows:
        try:
            import block_plus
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

    st = {"total": len(queue), "fetched": 0, "imported": 0,
          "extracted": 0, "promoted": 0, "discarded": 0, "failed": 0}
    th = throttle or FetchThrottle()

    for i, r in enumerate(queue, 1):
        bvid, uid = r["item_id"], r["uid"]
        print(f"\n  [{i}/{len(queue)}] {bvid}  {str(r['title'])[:42]}")

        # 0) 跨视频节流：bili_digest 内部只限速单视频内的请求，
        #    不加这一层会连续触发 412（实测第 4 个就开始失败）
        th.wait()

        # 1) 采集
        ok, msg = step_fetch(bvid, sources=sources)
        th.note(ok, msg)
        if not ok:
            print(f"      采集失败: {msg}")
            st["failed"] += 1
            log_job(con, bili_uid(bvid), "refine:fetch", "fail", msg)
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
        log_job(con, bili_uid(bvid), "refine", "ok", f"blocks={n_blocks}")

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
