#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
batch_refine —— 可长时间安全运行的批量提炼

为什么需要它（而不是直接 refine --limit 300）：
  · 269 条要跑 40+ 分钟，中途必然被打断（关终端、重启、睡觉）
  · 现在中断后重跑要从头算队列，看不出「跑到哪了」
  · B站风控是累积的：一轮跑太久会触发 412

本脚本解决三件事：
  1. 断点续跑    进度写 batch_state.json，重跑自动跳过已完成的
  2. 分批+冷却   每批 N 条后歇 M 秒（默认 20 条 / 90 秒），避免风控累积
  3. 实时进度    每批结束打印「已完成 / 剩余 / 预计剩余时间」

用法：
  python batch_refine.py                   跑完剩余全部（分批 + 冷却）
  python batch_refine.py --batch 10        每批 10 条
  python batch_refine.py --cooldown 120    批间冷却 120 秒
  python batch_refine.py --status          只看进度，不跑
  python batch_refine.py --reset           清空进度重新开始
"""

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


import json
import sqlite3
import sys
import time
from pathlib import Path

# 统一走 paths 的入口 —— 它除了 UTF-8 还开了【行缓冲】。
# 这两个脚本会长时间后台跑（--loop / 分批抓取），而 Python 的 stdout 在
# 非终端下是块缓冲的：不加这个，日志文件里半天看不到内容，
# 分不清「还在跑」与「已卡死」，只能靠读文件时间戳猜。
from bili_digest.paths import enable_utf8_stdout  # noqa: E402

enable_utf8_stdout()

HERE = Path(__file__).parent

from bili_digest.schema.core_schema import now_sec  # noqa: E402
from bili_digest.paths import DB  # noqa: E402

STATE = paths.HERE / "batch_state.json"
DEFAULT_BATCH = 20
DEFAULT_COOLDOWN = 90
SOURCES = "meta,sub,reply"      # 含评论：R@1 86%，仅次于弹幕；且短视频常无字幕


def load_state() -> dict:
    if STATE.exists():
        try:
            return json.loads(STATE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"done": [], "failed": [], "rounds": 0, "started_at": None}


def save_state(s: dict) -> None:
    STATE.write_text(json.dumps(s, ensure_ascii=False, indent=1), encoding="utf-8")


def pending(con, state) -> list:
    """还缺内容的条目（不看 state，直接看库里有没有块）"""
    rows = con.execute("""
        SELECT i.item_id, i.title FROM item i
        WHERE NOT EXISTS(SELECT 1 FROM content_block cb WHERE cb.item_uid=i.uid)
        ORDER BY i.saved_at DESC
    """).fetchall()
    return [(r[0], r[1]) for r in rows]


def pending_distill(con) -> dict:
    """有内容块但没提炼的条目 —— 按「材料够不够」分档

    ★ 为什么必须有这个统计（2026-11-25）：

      pending() 的判据是「【完全没有】块」，而 show_status 只报它。
      于是有一整类条目【在任何统计里都不出现】：
      抓到了字幕/评论，但 derived 表里没有它的行。

      全库实测（1296 条）：
        有 derived        868
        无 derived        428  ← 这些在 pending() 里查不到（它们有块）
          其中 有字幕       217   最该提炼（有真内容）
               仅评论       108   能提炼（从评论推）
               仅 meta       12
               完全无块      91   那才是 pending() 抓得到的

      也就是说 325 条「有材料却没提炼」的条目，此前既不算「待抓取」
      （它们有块），也不算「已完成」（它们没 derived）—— 从所有口径里消失。

      batch_refine 的跑法是「抓取 + 提炼」一体，所以补不了它们；
      要补得先有「只提炼不抓取」的入口（那是另一个改动）。
      这里先让缺口【可见】—— 看不见的缺口不会被修。
    """
    rows = con.execute("""
        SELECT i.uid,
          (SELECT COUNT(*) FROM content_block cb
             WHERE cb.item_uid=i.uid AND cb.kind IN ('subtitle','subtitle_seg')) sub,
          (SELECT COUNT(*) FROM content_block cb
             WHERE cb.item_uid=i.uid AND cb.kind IN ('comment','danmaku')) react,
          (SELECT COUNT(*) FROM content_block cb WHERE cb.item_uid=i.uid) n
        FROM item i
        WHERE NOT EXISTS (SELECT 1 FROM derived d WHERE d.item_uid = i.uid)
    """).fetchall()
    out = {"有字幕": 0, "仅评论/弹幕": 0, "仅 meta": 0, "完全无块": 0}
    for _uid, sub, react, n in rows:
        if sub:
            out["有字幕"] += 1
        elif react:
            out["仅评论/弹幕"] += 1
        elif n:
            out["仅 meta"] += 1
        else:
            out["完全无块"] += 1
    out["合计"] = len(rows)
    return out


def pending_distill_uuids(con) -> list:
    """有内容块但没 derived 的条目 uid —— 只提炼、不抓取的那批

    与 pending() 的区别见 pending_distill() 的说明：那个统计「有多少」，
    这个给出「是哪几条」，供 run_distill() 遍历。
    排序：有字幕的优先（素材最实），其次块数多的（信息量大）。
    """
    rows = con.execute("""
        SELECT i.uid,
          (SELECT COUNT(*) FROM content_block cb
             WHERE cb.item_uid=i.uid AND cb.kind IN ('subtitle','subtitle_seg')) sub,
          (SELECT COUNT(*) FROM content_block cb WHERE cb.item_uid=i.uid) n
        FROM item i
        WHERE NOT EXISTS (SELECT 1 FROM derived d WHERE d.item_uid = i.uid)
          AND EXISTS (SELECT 1 FROM content_block cb2 WHERE cb2.item_uid = i.uid)
    """).fetchall()
    rows = sorted(rows, key=lambda r: (-r[1], -r[2]))
    return [r[0] for r in rows]


def run_distill(max_total: int = 0, verbose: bool = True) -> dict:
    """只提炼、不抓取 —— 补 pending() 覆盖不到的那批

    ★ 为什么单独一个函数（2026-11-25）：

      run() 的流程是「抓取 + 提炼」一体，它的候选来自 pending()
      （完全没有块）。而全库有 337 条【有块但没 derived】：
        有字幕 217 · 仅评论/弹幕 108 · 仅 meta 12
      它们既不在 pending() 里（有块），也不在完成统计里（没 derived），
      从所有口径里消失。这个函数就是它们的入口。

      素材已经在库里，所以哪一步都不用重抓 —— 直接 step_extract。
      这也意味着它【不碰网络】，不会引起风控。
    """
    from bili_digest.ingest import refine

    con = sqlite3.connect(str(DB))
    con.row_factory = sqlite3.Row
    all_uids = pending_distill_uuids(con)
    if not all_uids:
        print("  ✓ 没有待提炼的条目了")
        con.close()
        return {"total": 0, "ok": 0, "failed": 0}
    uids = all_uids[:max_total] if max_total else all_uids
    print("  待提炼 %d 条（本次跑 %d 条）" % (len(all_uids), len(uids)))

    ok = failed = 0
    for i, uid in enumerate(uids, 1):
        row = con.execute("SELECT title FROM item WHERE uid=?", (uid,)).fetchone()
        title = (row[0] or "")[:28] if row else ""
        try:
            r = refine.step_extract(con, uid, verbose=False)
        except Exception as e:
            r = False
            if verbose:
                print("  [%d/%d] %-22s 异常 %s" % (i, len(uids), uid.split(":")[-1],
                                                    type(e).__name__))
        if r:
            ok += 1
        else:
            failed += 1
        if verbose:
            print("  [%d/%d] %-22s %s  %s" % (
                i, len(uids), uid.split(":")[-1], "✓" if r else "-", title))
    con.close()
    print("  完成：成功 %d · 未提炼 %d" % (ok, failed))
    print("  （「未提炼」不一定是失败：素材不够时 step_judge 会明确返回不可提炼）")
    return {"total": len(uids), "ok": ok, "failed": failed}


def show_status(con, state) -> None:
    all_pending = pending(con, state)
    tot = con.execute("SELECT COUNT(*) FROM item").fetchone()[0]
    done_n = tot - len(all_pending)
    print(f"  条目总数   {tot}")
    print(f"  已有内容   {done_n}  ({done_n/tot*100:.1f}%)")
    print(f"  待抓取     {len(all_pending)}")
    # ★ 有块但无 derived —— 这一档此前不出现（见 pending_distill 的说明）
    pd = pending_distill(con)
    if pd["合计"] > pd["完全无块"]:
        print(f"  待提炼     {pd['合计'] - pd['完全无块']}"
              f"   （有字幕 {pd['有字幕']} · 仅评论/弹幕 {pd['仅评论/弹幕']}"
              f" · 仅 meta {pd['仅 meta']}）")
    print(f"  本轮已处理 {len(state['done'])}（state 记录）")
    if state.get("failed"):
        print(f"  失败记录   {len(state['failed'])}")
        # ★ 读端必须按【写端】的格式读（2026-11-25 修）。
        #
        #   写端（第 274 / 285 行）是 state["failed"].append(bv) —— bv 是
        #   "BV1SY411W7ZP" 这样的字符串，没有 item_id / reason 字段。
        #   而这里原来按 dict 读 —— 对字符串会抛
        #   TypeError: string indices must be integers。
        #
        #   实测：state 里现在有 190 条失败记录，所以 --status 一跑就崩。
        #   之所以长期没被发现：只在【有失败记录】时才走到这个分支，
        #   而失败是少数路径 —— 而那正是最需要看状态的时候。
        for f in state["failed"][-3:]:
            if isinstance(f, dict):          # 兼容以后若改成结构化记录
                print("      %s  %s" % (f.get("item_id", "?"),
                                        str(f.get("reason", ""))[:50]))
            else:
                print("      %s" % f)
    if state.get("rounds"):
        print(f"  已完成批次 {state['rounds']}")
    if state.get("started_at"):
        t0 = state["started_at"]
        print(f"  开始于     {time.strftime('%H:%M:%S', time.localtime(t0))}")


def next_cooldown(cur: int, base: int, blocked: bool,
                  safe: int | None) -> tuple[int, int | None]:
    """算下一轮冷却值 —— 抽出来是为了能被单独验证

    依据 Farkiani et al. (arXiv 2510.04516) 的 ATB：客户端记住【上次拥塞发生
    时的速率】，之后接近它时转保守。

    这里对应的是「记住触发风控的那个冷却值」，而关键是 floor 必须【高于】它 ——
    那个值已经被证明会触发风控，回到它等于必然再撞一次。
    （第一版把 floor 设成等于它，结果与旧逻辑完全一样：一个被证明危险的
     水平，回到了也就白记了。）

    余量取 1.5 倍：风控往往有延迟效应（冷却 90s 时撞风控，说明 90s 其实不够，
    而当时的表现是"上一批"的结果），所以留得比一次翻倍的一半更足。

    返回 (新冷却值, 新 safe 值)。
    """
    if blocked:
        # safe 记的是「触发风控时的冷却值」——它已被证明不足
        return min(cur * 2, 900), cur
    margin = int((safe or base) * 1.5)
    floor = max(base, margin)
    return max(floor, int(cur * 0.8)), safe


def run(batch: int, cooldown: int, max_total: int = 0,
        order: str = "saved") -> None:
    from bili_digest.ingest import refine

    con = sqlite3.connect(str(DB))
    con.row_factory = sqlite3.Row
    state = load_state()
    if not state.get("started_at"):
        state["started_at"] = now_sec()

    todo = pending(con, state)
    con.close()

    if not todo:
        print("  ✓ 没有待抓取的条目了")
        return
    if max_total:
        todo = todo[:max_total]

    # 先确认凭据在 —— 缺凭据与风控【看起来都是"本批失败"】，而处置完全相反：
    # 风控要退避，缺凭据要立刻停（退避再多也没用，只会白等）。
    # 实测：无凭据时 B站客户端启发式把失败判成风控，冷却一路翻倍到 900s。
    try:
        from bili_digest.ingest import fetcher as _bd
        _bd.load_credential()
    except SystemExit as e:
        print(f"\n  [!] 抓取需要 B站登录态，而当前没有：\n{e}")
        print("\n  （这类失败不是风控 —— 退避无用，所以在这里就停）")
        return

    print(f"  待抓取 {len(todo)} 条，每批 {batch} 条，批间冷却 {cooldown}s")
    t0 = time.time()
    processed = 0
    batch_uids = []                # 本轮处理过的条目（供收尾对照「长期问题池」）
    cur_cooldown = cooldown        # 自适应冷却：遇风控翻倍，顺利则逐步收回
    dead_batches = 0               # 连续「整批零成功」的批次数
    # ★ 记住「上次风控发生时的冷却值」（ATB 的 last_congestion_rate 思路）
    #
    # 依据：Farkiani et al., "Rethinking HTTP API Rate Limiting: A Client-Side
    # Approach" (arXiv 2510.04516)。它指出指数退避会产生大量 429，而更有效的是
    # 拥塞控制思路 —— 客户端记住【上次拥塞发生时的速率】，之后只有在低于那个
    # 速率时才激进提速，接近它时转为保守。
    #
    # 本项目此前只有「遇风控翻倍 / 顺利乘 0.8 收回」，没有这个记忆 ——
    # 于是 0.8 的收回会一路退回到刚触发风控的那个值附近再撞一次。
    # 有了这个值，收回就停在它之上（留一段余量），不再往危险区里退。
    safe_cooldown = None           # 风控发生时的冷却值（下界）
    for i in range(0, len(todo), batch):
        chunk = todo[i:i + batch]
        state["rounds"] += 1
        print(f"\n  ── 第 {state['rounds']} 批（{i+1}~{i+len(chunk)}/{len(todo)}）"
              f"  冷却基数 {cur_cooldown}s ──")

        th = refine.FetchThrottle(base_ms=5000, max_ms=15000)
        # order 可指定挑队列的顺序。默认 "saved"（按收藏时间）；
        # "hot" 按播放量 —— 实测播放量与抓取产出的 Spearman ρ=0.903
        # （按播放分档的块数中位从 17 到 752，差 44 倍），
        # 所以同样跑 N 条，按 hot 挑的产出高一个数量级。
        # 此前 refine.pick_queue 早就支持 order='hot'，而 CLI 没有透传 —— 用不上。
        st = refine.refine(limit=len(chunk), order=order,
                           do_extract=True, do_index=False,
                           dry=False, sources=SOURCES, throttle=th)

        got = st.get("imported", 0)
        failed = st.get("failed", 0)
        aborted = st.get("aborted", False)
        processed += got
        # ★ 原实现对整个 chunk 无条件 append done —— 不管 got 是不是 0。
        #   后果实测：done 记了 403 条、failed 记 0 条，而库里 538 条空壳一条没少，
        #   因为 pending() 是「直接看库里有没有块」，不看 state。
        #   于是「403 条已完成」是假的，断点续跑会跳过它们，永远不会再试。
        #   现在只把一个 chunk 里【真的进了库】的条目记为 done；其余记进 failed，
        #   failed 是「下轮还要再试」的意思，不是「永不再试」。
        imported_bvs = set(st.get("imported_bvs") or [])

        # ★ 逐条记阶段事件（2026-11-10）。state["done"] 只说明「这趟跑过」，
        #   回答不了「某条停在哪一步、为什么没进库」—— 而那是空壳问题的核心。
        #   这里给每条落一行 fetch/completed 或 fetch/failed；detail 记产出块数，
        #   于是「done 403 而库没少空壳」这种矛盾在 task_event 里一眼可见：
        #   要么根本没事件（没跑过），要么 failed（跑了没成）。
        def _ev(_uid, _typ, _detail=None):
            # ★ 必须自己开连接（2026-11-25 修）。
            #
            #   这一段在 run() 的循环里，而 run() 的 con 在 272 行就 close 了
            #   （它只用来算 todo 列表）。闭包捕获的是那个已关闭的连接，
            #   于是 con.execute 抛 ProgrammingError: Cannot operate on a
            #   closed database —— 而下面的 except Exception: pass 把它吞掉。
            #
            #   后果：task_event 表 0 行，而 batch_refine 明明跑过 103 批
            #   （state["rounds"]=103）。那意味着这个阶段的阶段状态一直是空的：
            #   stuck_by_stage 只能报「no_event」，而那被当成「还没跑过」。
            #
            #   实测：修之前 con.execute 抛的是 ProgrammingError，
            #   修之后每批会落 4 条 fetch/completed。
            try:
                from bili_digest.quality import task_event as _te
                _c = sqlite3.connect(str(DB))
                try:
                    _c.row_factory = sqlite3.Row
                    _te.record(_c, _uid, "fetch", _typ, _detail, commit=True)
                finally:
                    _c.close()
            except Exception:
                pass   # 记事件不该让抓取失败

        if imported_bvs:
            for bv, _t in chunk:
                _u = "bilibili:" + bv
                if bv in imported_bvs:
                    state["done"].append(bv)
                    batch_uids.append(_u)
                    _ev(_u, "completed", "chunk 产出 %d 条" % got)
                else:
                    state.setdefault("failed", []).append(bv)
                    _ev(_u, "failed", "chunk 产出 %d 条但本条未进库" % got)
        elif got > 0:
            # 退回粗判：拿不到逐条明细时，got>0 至少说明这批有产出，
            # 但无法判断是哪几条 —— 仍然整批记 done（保守，避免无限重试）。
            for bv, _t in chunk:
                state["done"].append(bv)
                batch_uids.append("bilibili:" + bv)
        else:
            # got == 0 且无明细：这批一条都没进来，全部记 failed，下轮重试。
            for bv, _t in chunk:
                state.setdefault("failed", []).append(bv)
        save_state(state)

        # 风控感知：批失败率高或触发中止 → 冷却翻倍（上限 15 分钟）
        # 实测：固定 30s 冷却在 meta,sub,reply（4~5 请求/视频）下不够 ——
        # 第 1 批 4 个就 412，冷却 30s 后第 2 批仍全失败。
        if aborted or (failed and failed >= len(chunk) / 2):
            cur_cooldown, safe_cooldown = next_cooldown(
                cur_cooldown, cooldown, True, safe_cooldown)
            print(f"      [!] 本批风控明显（失败 {failed}/{len(chunk)}"
                  f"{'，已中止' if aborted else ''}）→ 冷却提高到 {cur_cooldown}s"
                  f"（记住 {safe_cooldown}s 为下界）")
        elif got == len(chunk):
            cur_cooldown, safe_cooldown = next_cooldown(
                cur_cooldown, cooldown, False, safe_cooldown)

        # ★ 被预算拦下 ≠ 风控。
        #   实测踩过一次：fetch_items 到了 44/40，每批都是 fetched=0，
        #   而这段判定只说「连续 N 批零成功 → 账号级风控，等 1~2 小时」——
        #   给了完全错误的建议（该做的是改额度或换天，不是等）。
        #   所以先把「预算拦」从「零成功」里摘出来：它既不该累计 dead_batches，
        #   也不该触发风控结论，而应当直接结束本轮（再跑也还是被拦）。
        if "blocked" in st:
            print(f"\n  [!] 本轮被预算拦下：{st['blocked']}")
            print(f"      这不是风控。要么 kb budget --set fetch_items=<更大值>，")
            print(f"      要么今天就到这里 —— 再跑也还是被同一条预算拦住。")
            break

        # 连续整批零成功 = 账号级限制，不是间隔不足。继续跑只会把封控拖长。
        # 实测：冷却从 60s 翻到 240s，两批仍然 4/4 全失败，说明冷却解决不了。
        dead_batches = dead_batches + 1 if got == 0 else 0
        if dead_batches >= 2:
            print(f"\n  [!] 连续 {dead_batches} 批零成功 —— 判定为账号级风控，"
                  f"停止本轮。")
            print(f"      建议等 1~2 小时后再跑；或改用更省请求的模式")
            print(f"      （`--sources meta,sub`：2~3 请求/视频，实测可连跑 20 个）")
            break

        el = time.time() - t0
        rate = processed / el * 60 if el > 0 else 0
        left = len(todo) - (i + len(chunk))
        eta = left / rate if rate > 0 else 0
        print(f"      批结果 {st}")
        print(f"      累计 {processed} 条，用时 {el/60:.1f} 分，"
              f"{rate:.1f} 条/分，剩余 {left} 条 ≈ {eta:.0f} 分钟")

        if left > 0:
            print(f"      冷却 {cur_cooldown}s…")
            time.sleep(cur_cooldown)

    # 收尾：切段 + 建索引（顺序不能反）
    print("\n  ── 收尾 ──")
    print("  切字幕段…", refine.step_segment())
    # ★ 索引失败要重试（2026-11-25）。
    #
    #   实测：批处理收尾时打印
    #     {'error': 'OperationalError: database is locked'}
    #   紧接着整体仍报「✓ 完成」，而下一行自查立刻报出
    #   「索引库/向量/FTS 三方不一致」—— 它把自己搞坏的东西当成待修项报了出来。
    #
    #   SQLite 的写锁是库级的：并发的读（例如同时跑 selfheal --dry，它要跑 16 秒
    #   的 health，会扫全库字幕指纹）在 checkpoint 时也可能让写者拿不到锁。
    #   幂等重试是这类「可重试错误」的标准处置 —— 索引本来就是增量且幂等的。
    _idx = {}
    for _try in range(3):
        _idx = refine.step_index()
        if "error" not in _idx:
            break
        if "locked" not in str(_idx.get("error", "")):
            break                      # 不是锁的问题，重试无用
        _wait = 2 * (_try + 1)
        print("      索引被锁，%ds 后重试（%d/3）" % (_wait, _try + 1))
        time.sleep(_wait)
    print("  建索引…", _idx)
    if "error" in _idx:
        # 静默失败比报错严重：这三个字必须显眼，否则「完成」是假的
        print("  !! 索引未建成 —— 检索会缺这一批内容，请手动跑 kb index")
    print(f"\n  ✓ 完成。本轮处理 {processed} 条，总用时 {(time.time()-t0)/60:.1f} 分钟")

    # ── 自进化：收尾自查 ──
    #
    # MAPE 的最后一环是「触发」。此前 selfheal 要人想起来敲，闭环实际没闭上。
    # 挂在批处理收尾是最自然的位置：刚写完一批数据，正是该检查一致性的时刻。
    #
    # 只出提示、不自动改。理由：批处理是无人值守的长任务，此时静默改数据
    # （尤其重提炼这种覆盖性动作）风险太大。要不要自动修是产品决定，
    # 不该由一个后台任务替用户做。
    try:
        from bili_digest.quality import selfheal as _sh
        _acts = _sh.plan()
        if _acts:
            print("\n  ── 自查（发现 %d 项可自愈）──" % len(_acts))
            for _x in _acts:
                print("    · %-14s %s" % (_x["id"], _x["why"]))
            print("    跑 kb selfheal 可自动修（零成本且可逆的那几条）")
    except Exception:
        pass

    # ── 补 plan 没说的一件事：还剩多少额度 ──
    #
    # 克制原则：收尾输出越长，人越不看。plan 已经在说「修什么」，
    # 这里只补它不说的「还能做多少」—— 且只在接近上限时才说。
    # 阈值 80%：低于此的余量对「下一批还能不能跑」没有决策价值。
    try:
        from bili_digest.quality import budget as _bg
        _u, _l = _bg.usage(con), _bg.limits(con)
        _tight = [(k, _u.get(k, 0), _l.get(k, 0)) for k in _l
                  if _l.get(k) and _u.get(k, 0) >= 0.8 * _l[k]]
        if _tight:
            _n = dict((k, n) for k, n, _d, _m in _bg.DIMENSIONS)
            print("  [额度] " + " · ".join("%s %g/%g" % (_n.get(k, k), a, b)
                                          for k, a, b in _tight)
                  + "（接近上限；再跑先看 kb budget）")
    except Exception:
        pass

    # ── 输出决定输入：拿新内容对照「我长期想回答的问题」──
    #
    # 依据库内一期批判「第二大脑」概念的视频的提炼：只把「以后可能有用」的
    # 东西存下来、没有对应的具体项目，那和留在原处没有区别。它给的解法是
    # 费曼的「常备若干个最想解决的问题」。
    #
    # 放在这里而不是 selfheal 里：selfheal 管「数据坏了没」，这个管
    # 「新到的内容跟我关心的事有没有关系」—— 两个不同的问题。
    try:
        from bili_digest.quality import agenda as _ag
        _m = _ag.match_content(con, batch_uids)
        for _ln in _ag.render(_m):
            print(_ln)
    except Exception:
        pass


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="可断点续跑的批量提炼")
    ap.add_argument("--batch", type=int, default=DEFAULT_BATCH)
    ap.add_argument("--cooldown", type=int, default=DEFAULT_COOLDOWN)
    ap.add_argument("--max", type=int, default=0, help="本次最多跑几条（0=全部）")
    ap.add_argument("--order", default="saved",
                    choices=["saved", "hot", "short", "empty", "value"],
                    # 注意：argparse 的 help 会把 % 当格式符，百分号要写 %%
                    help="挑队列的顺序：saved=收藏时间（默认）· "
                         "hot=播放量（产出高一个数量级，实测 ρ=0.903）· short=时长 · "
                         "empty=补完全空壳的条目（按块数升序，1800 秒内优先；"
                         "库里 722 个条目 0 块，占 57%%）· "
                         "value=先补与「我登记的问题」相关的那批，再按热度 "
                         "（问题池空时退化为 hot 并明说）")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--distill-only", action="store_true",
                    help="只提炼不抓取：补「有块但没 derived」的那批"
                         "（素材已在库里，不碰网络；配 --max 限制条数）")
    ap.add_argument("--reset", action="store_true")
    a = ap.parse_args()

    if a.reset:
        save_state({"done": [], "failed": [], "rounds": 0, "started_at": None})
        print("  进度已清空（注意：这只清 state，已抓的内容仍在库里）")
        return

    con = sqlite3.connect(str(DB))
    con.row_factory = sqlite3.Row
    if a.status:
        show_status(con, load_state())
        con.close()
        return
    con.close()

    if a.distill_only:
        run_distill(a.max)
        return

    run(a.batch, a.cooldown, a.max, order=a.order)


if __name__ == "__main__":
    main()
