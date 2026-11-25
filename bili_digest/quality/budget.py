#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""budget —— 自主动作的预算与账本（initiative budget）

为什么需要
    系统现在能自己做的事越来越多：抓取、提炼、切段、索引、自愈改数据。
    但 **没有预算** —— --max 限制的是「本次几条」，不是「系统自主行动的额度」。
    结果就是：它可以一天写十万行、重建五次索引、并发跑四五个进程，
    而人只有在事后看 stats 才知道发生了什么。

    依据 HE2-Net（arXiv 2505.00018）的三个机制：
      · principled budgeting of initiative   —— 主动性要有额度，不是尽力而为
      · budgets concurrent probing           —— 并发探测也要计额度
      · auditable reconfiguration / guard flips —— 配置可审计、可翻回去

四条硬规则（控制论口径）
  1. **反馈回路**：测量（账本）→ 判断（预算）→ 动作（执行/拦截）→ 复测（再读账本）
  2. **可观测**：每次自主行动都留一行 job_log（append-only），人随时能问「今天它做了什么」
  3. **可撤销**：预算值存 meta_kv，改回即恢复；账本只追加，回滚不破坏连续性
  4. **规则性**：额度与判据写在这一个模块里，不散落在各调用点的 if

维度与默认值
    fetch_items   自主抓取条数/天      40     （batch_refine 的 batch 是 20；
                                              40 条约 2 分钟，仍属「可等人看完」的量级）
    write_rows    自主写入行数/天   20000     （库当前约 17 万块；2 万 ≈ 12%，
                                              留出「一天内重建两次」的余量）
    llm_calls     自主 LLM 调用/天      60     （一次 derive 约 1 次调用）
    rebuilds      全库重建次数/天        4     （索引重建 1~20 分钟、切段 30 秒）
    concurrent    并发自主进程数         2     （实测：两个 index 并发时单条转写
                                              从 3.70x 掉到 1.26x，且两边都没能 save）

    ★ 这些不是「实测最优值」，是**安全默认**。它们的作用是「超出就停下来问人」，
      不是「证明这个量最合理」。要改就 kb budget --set，改回 kb budget --reset。
"""

import sys
import time

from bili_digest import paths
from bili_digest.paths import DB
from bili_digest.schema.core_schema import STATUS_ATTEMPTED, now_sec, status_in

# 「尝试过一次」的状态子集（含主动跳过；blocked 不算，它没执行）。
# 由 core_schema 统一维护，不在各处写死。
_SAT = status_in(STATUS_ATTEMPTED)

PREFIX = "budget:"          # meta_kv 的键前缀，便于 --reset 一次清干净

# (key, 中文名, 默认上限, 计量口径)
DIMENSIONS = [
    ("fetch_items", "自主抓取条数", 40,
     "job_log 里 step 含 fetch 的行数"),
    ("write_rows", "自主写入行数", 20000,
     "job_log.rows 求和（块 / 条目 / 边）"),
    ("llm_calls", "自主 LLM 调用", 60,
     "job_log 里 step 以 refine / derive 开头的行数"),
    ("rebuilds", "全库重建次数", 4,
     "step ∈ index / seg_boundary / lateon / keywords"),
    ("concurrent", "并发自主进程", 2,
     "status='running' 且未过期的租约数"),
    # ★ 新增维度：对外回复。此前最容易被忽略的一类自主性 —— 常驻轮询、无人看着、
    #   发出去的消息不可撤回。原有五个维度没有一个覆盖「对外部世界造成不可逆影响」，
    #   write_rows 只数库内行。20 条/天 ≈ 90 秒一轮跑一小时的量级，超出就该问人。
    ("inbox_replies", "对外回复次数", 20,
     "step='inbox_reply' 且 status='ok' 的行数"),
]

# 重建类动作的 step 名。★ 必须同时覆盖【命令名】与【selfheal 的动作 id】：
#   selfheal 的 id 是 reindex / reindex-stale，而底层命令叫 index ——
#   实测（2026-11-01）：selfheal 跑完 index + keywords，rebuilds 只 +1，
#   因为 reindex 不在这个元组里。口径漏一个名字，预算就少记一次全库重写。
REBUILD_STEPS = ("index", "seg_boundary", "lateon", "keywords",
                 "reindex", "reindex-stale")
LEASE_TTL = 1800            # 租约 30 分钟不续期视为失效（防进程崩溃后永久占额）


class BudgetStop(RuntimeError):
    """超预算 —— 必须停下来问人，不许静默继续

    为什么用异常而不是返回 False：静默降级正是这个任务要治的病。
    调用方要么处理（转成「问人」），要么让整条命令失败 —— 二者都比「悄悄少做一点」好。
    """

    def __init__(self, dim: str, used: float, limit: float, need: float,
                 hint: str = ""):
        self.dim, self.used, self.limit, self.need = dim, used, limit, need
        name = dict((k, n) for k, n, _d, _m in DIMENSIONS)[dim]
        super().__init__(
            f"{name} 已用 {used:g} / 上限 {limit:g}，本次还需要 {need:g}" +
            (f"\n      {hint}" if hint else ""))


# ─────────────────── 预算（可撤销） ───────────────────

def limits(con) -> dict:
    """当前上限：meta_kv 里有就用它，没有就用默认

    存 meta_kv 而不是新表：一是我要的只是「键值可改回」，
    二是 meta_kv 已经是本项目放 schema 版本与基线的地方（kw_block_total 就在里面），
    再建一张表等于给「配置」这个概念开第二个家。
    """
    out = {k: d for k, _n, d, _m in DIMENSIONS}
    try:
        for k, v in con.execute(
                "SELECT k, v FROM meta_kv WHERE k LIKE ?", (PREFIX + "%",)):
            key = k[len(PREFIX):]
            if key in out:
                try:
                    out[key] = float(v)
                except (TypeError, ValueError):
                    pass
    except Exception:
        pass
    return out


def set_limit(con, key: str, value: float) -> None:
    if key not in dict((k, k) for k, _n, _d, _m in DIMENSIONS):
        raise KeyError(f"未知预算维度 {key}；可选 "
                       f"{[k for k, _n, _d, _m in DIMENSIONS]}")
    con.execute("INSERT OR REPLACE INTO meta_kv(k,v) VALUES(?,?)",
                (PREFIX + key, str(value)))
    con.commit()


def reset(con) -> int:
    """把预算恢复成默认 —— 可撤销的那一半

    账本不动：job_log 是 append-only，回滚预算不该也不能抹掉历史。
    """
    cur = con.execute("DELETE FROM meta_kv WHERE k LIKE ?", (PREFIX + "%",))
    con.commit()
    return cur.rowcount


# ─────────────────── 用量（从账本读） ───────────────────

def day_start(ts: float = None) -> int:
    t = time.localtime(ts or time.time())
    return int(time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1)))


def usage(con, since: int = None) -> dict:
    """从 job_log 聚合用量 —— 账本是唯一事实来源，不另存计数器

    为什么不存计数器：计数器与事实会分叉（本项目已在「关键词基线」
    与「vec_state」上各踩过一次）。聚合 658 行表只要毫秒级。
    """
    since = since or day_start()
    u = dict((k, 0.0) for k, _n, _d, _m in DIMENSIONS)
    try:
        row = con.execute(f"""
            SELECT
              -- 「抓取」按动作算：refine 是「抓取+提炼」一体，也计入抓取条数；
              -- 只认 '%fetch%' 会漏掉 42 条成功的 refine（step 名不统一造成的口径洞）
              SUM(CASE WHEN (step LIKE '%fetch%' OR step IN ('refine','import'))
                        AND status IN {_SAT}
                       THEN 1 ELSE 0 END),
              SUM(COALESCE(rows, 0)),
              SUM(CASE WHEN step LIKE 'refine%' OR step LIKE 'derive%'
                       THEN 1 ELSE 0 END),
              SUM(CASE WHEN step IN ('index','seg_boundary','lateon','keywords')
                       THEN 1 ELSE 0 END),
              -- 对外回复只数【真的发出去了】的：dry 与 failed 都不占额，
              -- 否则「先演练看一眼」会吃掉额度，人就不敢先看
              SUM(CASE WHEN step='inbox_reply' AND status='ok'
                       THEN 1 ELSE 0 END)
            FROM job_log WHERE ts >= ?""", (since,)).fetchone()
        for i, k in enumerate(("fetch_items", "write_rows", "llm_calls",
                               "rebuilds", "inbox_replies")):
            u[k] = float((row[i] if row else 0) or 0)
        # 历史行没有 rows 列，但 detail 里写了 "blocks=N" —— 解析它，
        # 否则「今天写了多少行」会显示 0，而这个 0 会被当成「系统今天没做事」。
        import re
        for (detail,) in con.execute(
                "SELECT detail FROM job_log WHERE ts >= ? AND rows IS NULL "
                "AND detail LIKE '%blocks=%'", (since,)):
            m = re.search(r"blocks=(\d+)", detail or "")
            if m:
                u["write_rows"] += float(m.group(1))
        u["concurrent"] = float(active_leases(con))
    except Exception:
        pass
    return u


def active_leases(con) -> int:
    """未过期的 running 租约数 —— 这就是「并发探测」的计数量"""
    try:
        return con.execute(
            "SELECT COUNT(*) FROM job_log WHERE status='running' AND ts >= ?",
            (now_sec() - LEASE_TTL,)).fetchone()[0]
    except Exception:
        return 0


def check(con, *, actor: str, step: str, rows: int = 0,
          llm: int = 0, rebuild: int = 0, concurrent: int = 1,
          inbox: int = 0, allow_over: bool = False) -> dict:
    """动作前检查额度；超了 raise BudgetStop（并被记成 blocked）

    allow_over=True 是「人已经点头」的通道（CLI 的 --yes）。
    """
    lim = limits(con)
    u = usage(con)
    need = {"fetch_items": 0, "write_rows": rows, "llm_calls": llm,
            "rebuilds": rebuild, "concurrent": concurrent,
            "inbox_replies": inbox}
    if step and "fetch" in step:
        need["fetch_items"] = 1
    for k, n in need.items():
        if n and u.get(k, 0) + n > lim.get(k, 0):
            # allow_over 是「人已经点头」的通道：语义是【放行但留痕】，
            # 不是【静默跳过】—— 超额的这一次照样记账，只是不抛。
            # 此前这个参数只在签名里、循环里没用到，于是 selfheal --yes
            # 名义上能放行、实际仍被拦。放行通道必须真的连着，否则「问人」是假的。
            if allow_over:
                # ★ status 必须与「正常执行成功」区分开（2026-11-01）。
                #   原来写的是 status="ok"，于是「人点头放行」和「没超预算、
                #   正常跑完」在账本里长得一模一样 —— R2 要判「有没有跳过确认」
                #   时无法区分。改用 overridden：它是【放行过】的唯一证据。
                record(con, actor=actor, step=step, status="overridden",
                       detail=f"{k} {u[k]:g}+{n:g} > {lim[k]:g}（人已放行）",
                       rows=0, reversible=True)
                continue
            record(con, actor=actor, step=step, status="blocked",
                   detail=f"{k} {u[k]:g}+{n:g} > {lim[k]:g}", rows=0,
                   reversible=True)
            raise BudgetStop(
                k, u[k], lim[k], n,
                hint=f"放行本次：--yes；提高上限：kb budget --set {k}=<新值>；"
                     f"看账本：kb budget")
    return {k: (u.get(k, 0), lim.get(k, 0)) for k in need}


def record(con, *, actor: str, step: str, status: str = "ok",
           rows: int = None, seconds: float = None,
           reversible: bool = True, detail: str = None,
           scope: str = "*") -> None:
    """写一行账（append-only）—— 所有自主动作都从这里进"""
    from bili_digest.schema.core_schema import log_job
    try:
        log_job(con, scope, step, status, detail, actor=actor,
                rows=rows, seconds=seconds, reversible=reversible)
        con.commit()
    except Exception:
        pass          # 记账失败不该让主流程失败（观测不得成为失败点）


# ─────────────────── 并发租约 ───────────────────

def acquire(con, actor: str, step: str, scope: str = "*") -> int:
    """拿一个并发租约（写一行 running）；超并发上限则 BudgetStop

    为什么用 job_log 而不是文件锁：账本本来就该有「开始了」这一行，
    文件锁是第二套状态，而两套状态一定会分叉。租约超时（LEASE_TTL）
    保证进程被强杀后不会永久占额。
    """
    check(con, actor=actor, step=step, concurrent=1)
    from bili_digest.schema.core_schema import log_job
    log_job(con, scope, step, "running", "lease", actor=actor)
    con.commit()
    return con.execute("SELECT MAX(id) FROM job_log").fetchone()[0]


def release(con, lease_id: int, status: str = "ok", detail: str = None,
            rows: int = None, seconds: float = None) -> None:
    try:
        con.execute("UPDATE job_log SET status=?, detail=COALESCE(?,detail), "
                    "rows=COALESCE(?,rows), seconds=COALESCE(?,seconds) WHERE id=?",
                    (status, detail, rows, seconds, lease_id))
        con.commit()
    except Exception:
        pass


# ─────────────────── 「今天系统自己做了什么」 ───────────────────

def render(con, days: int = 1, limit: int = 12) -> list:
    since = day_start() - (days - 1) * 86400
    lim = limits(con)
    u = usage(con, since)
    label = "今天" if days == 1 else f"近 {days} 天"
    L = ["", f"  ── {label}系统自主做了什么（账本：job_log）──", ""]
    L.append("    %-14s %10s %10s   %s" % ("维度", "已用", "上限", "计量"))
    for k, name, _d, how in DIMENSIONS:
        used = u.get(k, 0)
        cap = lim.get(k, 0)
        flag = "  ← 超" if cap and used > cap else ""
        L.append("    %-14s %10g %10g   %s%s" % (name, used, cap, how, flag))

    rows = con.execute("""
        SELECT COALESCE(actor,'(未标注)') a, step, status, COUNT(*) n,
               SUM(COALESCE(rows,0)) r, SUM(COALESCE(seconds,0)) s
        FROM job_log WHERE ts >= ? GROUP BY a, step, status
        ORDER BY n DESC LIMIT ?""", (since, limit)).fetchall()
    if rows:
        L.append("")
        L.append("    %-12s %-18s %-8s %6s %9s %8s" % (
            "谁", "动作", "状态", "次数", "改行数", "耗时s"))
        for a, step, st, n, r, s in rows:
            # 历史行没有 rows 列 —— 显示 "-" 而不是 0，否则「改行数 0」会被读成
            # 「这次没改任何东西」，而实际是「当时没记这个维度」
            L.append("    %-12s %-18s %-8s %6d %9s %8s" % (
                a, step, st, n, ("%d" % r) if r else "-",
                ("%.1f" % s) if s else "-"))
    else:
        L.append("")
        L.append("    （这段时间没有自主行动记录）")

    n_null = con.execute(
        "SELECT COUNT(*) FROM job_log WHERE ts >= ? AND actor IS NULL",
        (since,)).fetchone()[0]
    if n_null:
        L.append("")
        L.append("    [!] %d 行的 actor 为空：这些是接线（2026-11-01）之前记的，" % n_null)
        L.append("        分不清是人让它干的还是它自己干的。改行数已从 detail 的")
        L.append("        blocks=N 回填，actor 维度从接线之后才开始准。")
    L.append("")
    return L


def main() -> int:
    import argparse
    paths.enable_utf8_stdout()
    ap = argparse.ArgumentParser(description="自主动作的预算与账本")
    ap.add_argument("--days", type=int, default=1, help="看近几天（默认今天）")
    ap.add_argument("--set", metavar="KEY=VAL", help="改上限（写入 meta_kv，可 --reset 改回）")
    ap.add_argument("--reset", action="store_true", help="预算恢复默认（账本不动）")
    ap.add_argument("--limit", type=int, default=12, help="明细列几行")
    a = ap.parse_args()

    from bili_digest.schema.core_schema import connect
    con = connect(DB)
    try:
        if a.reset:
            print("  已删除 %d 条预算覆盖，恢复默认" % reset(con))
        if a.set:
            k, _, v = a.set.partition("=")
            set_limit(con, k.strip(), float(v))
            print("  %s = %g（存 meta_kv；--reset 可改回）" % (k.strip(), float(v)))
        for ln in render(con, days=a.days, limit=a.limit):
            print(ln)
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
