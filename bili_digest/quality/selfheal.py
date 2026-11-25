#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""selfheal —— 自愈：把「发现」变成「动作」并执行（MAPE 的 Plan + Execute）

为什么需要
    本项目有 8 项健康检查（quality/health）与失败模式诊断（quality/flywheel），
    但发现问题之后全靠人想起来跑命令：关键词基线过期 → 人工 rebuild、索引三方
    不一致 → 人工 reindex、cite 悬空 → 人工重提炼。系统能体检，不会自愈。

    依据 Adaptive Data Flywheel（NVIDIA, EACL 2026 Industry）的 MAPE 闭环：
    Monitor（health）→ Analyze（flywheel / eval）→ Plan（本模块）→ Execute（本模块）。
    他们靠这个闭环把 70B 模型换成 8B 仍达 96% 准确率 —— 闭环的价值不在模型，
    在于「每一次失败都能变成一次修正」。

设计约束
    1. **每个动作必须可逆**。不可逆的（删数据、覆盖提炼）只出计划不执行，
       需要人显式加 --allow-llm 才做，且执行前备份。
    2. **不动默认行为**。自愈只修「坏掉的」，不改「能工作的」——调参数需要
       评估支撑，不在自愈范围内（那会过拟合到噪声，见 141 章）。
    3. **执行后必须验证**。跑一次 health 对比前后，不信「命令退出码 0」。

用法
    python -m bili_digest selfheal --dry        只出计划
    python -m bili_digest selfheal              执行零成本且可逆的动作
    python -m bili_digest selfheal --allow-llm  额外允许需要 LLM 的动作
"""

import subprocess
import sys
import time

from bili_digest import paths
from bili_digest.paths import DB
from bili_digest.schema.core_schema import STATUS_EXECUTED, status_in

# 「动作真的跑过」的状态子集（不论成败；blocked 不算，它没执行）。
_SE = status_in(STATUS_EXECUTED)

PY = sys.executable
ROOT = paths.HERE


def _run(args: list, label: str, timeout: int = 900) -> tuple:
    """跑一条子命令，返回 (ok, 摘要)"""
    try:
        r = subprocess.run([PY, "-m"] + args, cwd=str(ROOT),
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "超时"
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, str(e)[:40])
    if r.returncode != 0:
        tail = (r.stderr or r.stdout or "").strip().splitlines()
        msg = tail[-1][:80] if tail else "返回码 %d" % r.returncode
        # ★ usearch 的 save() 报 Permission denied，几乎只有一个原因：
        #   有常驻进程开着这个索引文件 —— 本项目里就是 bili_digest.mcp.serve。
        #   实测：只要 MCP 开着，reindex 就永远失败，而 reindex 被标成
        #   「auto=True 可逆 约 45s」，看上去随时能自动修，实际从来没成功过。
        #   这属于「看起来在工作」那一类，把原因写进返回值，别只报原文。
        if "Permission denied" in msg:
            msg += "（索引文件被占用：多半是 bili_digest.mcp.serve 常驻，先停它再重试）"
        return False, msg
    return True, "ok"


# ── 动作预检 ──
#
# 依据：本轮实测的 seg 路径错误 —— selfheal 计划里显示「(自动) seg · 约 30s」，
# 看起来随时能修，实际每次执行都是
#   No module named 'bili_digest.ingest.seg_boundary'
# 而错误在 execute 里只打一个 ✗ 就过去了，于是「切段完整性」这个 WARN
# 挂了一个多月没人察觉 —— 不是修不了，是修复命令一次都没成功过。
#
# 行业做法一致：arXiv 2610.33959 让 PRECHECK 在每个保留动作之前验证可执行性；
# distr 的 pre-flight 文档写得更直接 ——「没有预检，部署会静默失败或产生难以
# 诊断的问题」。所以检查必须发生在【计划阶段】，而不是执行阶段。
def _action_module(argv) -> str | None:
    """从动作 argv 中取出要检查的模块名，取不到返回 None。

    项目里动作有两种写法：
      ["bili_digest", "index"]                       CLI 子命令
      ["bili_digest.retrieve.keywords", "--build"]   模块
    只有后者能用 find_spec 检查；前者交给 CLI 自己报错。
    """
    for tok in (argv or []):
        if not tok or tok.startswith("-"):
            continue
        if "." in tok and not tok.endswith(".py"):
            return tok
    return None


def preflight(argv) -> tuple[bool, str]:
    """毫秒级验证动作的模块是否存在。不起子进程、不碰 DB。"""
    mod = _action_module(argv)
    if not mod:
        return True, ""
    try:
        import importlib.util
        spec = importlib.util.find_spec(mod)
        if spec is None:
            return False, "模块不存在：%s" % mod
        # ★ 还要查它【有没有 __main__ 块】（2026-11-25 加）。
        #
        #   find_spec 只回答「这个模块存在吗」，不回答「-m 跑它会发生什么」。
        #   而动作的两种写法里，模块形式是靠 subprocess [PY, "-m"] + args 执行的 ——
        #   模块存在但没有 `if __name__ == "__main__"` 时，Python 会把它导入一遍
        #   就正常退出（exit 0、零输出），看起来像成功。
        #
        #   实测代价（本会话）：selfheal.py 自己就缺这个块，于是
        #   `python -m bili_digest.quality.selfheal --dry` 一直是静默空转，
        #   而我几次把它读成「计划为空 = 没东西要修」。
        #   lateon.py 更彻底：它连 main() 都没有，压根不是可执行模块。
        #
        #   原先只修了「import 路径写错」那一半（见模块顶部注释），
        #   这一半一直露着 —— 同一族病的第二种形态。
        origin = getattr(spec, "origin", None)
        if origin and origin.endswith(".py"):
            try:
                with open(origin, "r", encoding="utf-8", errors="replace") as f:
                    if '__name__ == "__main__"' not in f.read() and \
                       "__name__ == '__main__'" not in f.read():
                        return False, "模块没有 __main__ 块，-m 跑它不会做任何事：%s" % mod
            except OSError:
                pass          # 读不到源码就放行，别把预检变成新的失败点
    except ModuleNotFoundError:
        return False, "模块不存在：%s" % mod
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, e)
    return True, ""


def plan(allow_llm: bool = False) -> list:
    """跑 health + flywheel，产出动作列表

    每条：{id, why, action, cost, reversible, auto}
    auto=True 表示「零成本 / 纯重建 / 不改变语义」，可以无脑执行。
    """
    from bili_digest.quality import health as _h
    st = _h.snapshot(full=False)
    acts = []

    def add(aid, why, act, cost, reversible, auto) -> None:
        # 预检：动作跑不通就别显示成「(自动)」——那会让人以为它随时能修好。
        # 降级为人工而不是丢掉：问题还在，只是这条修不了。
        ok, err = preflight(act)
        if not ok:
            act = list(act) + ["# preflight: " + err]
            auto = False
            why = why + "（动作不可用：" + err + "）"
        if auto and isinstance(cost, str) and ("分钟" in cost or "小时" in cost):
            auto = False
            why = why + "（代价 " + cost + "，改为人工确认）"
        acts.append({"id": aid, "why": why, "action": act, "cost": cost,
                     "reversible": reversible, "auto": auto})

    if st.get("索引一致性", ("",))[0] != "OK":
        add("reindex", "索引库/向量/FTS 三方不一致", ["bili_digest", "index"], "约 45s", True, True)
    if st.get("陈旧向量", ("",))[0] != "OK":
        add("reindex-stale", "有块文本已变但向量未重编", ["bili_digest", "index"], "约 45s", True, True)
    if st.get("关键词基线", ("",))[0] == "WARN":
        add("keywords", "关键词基线与实际块数不一致（图会过期）",
            ["bili_digest.retrieve.keywords", "--build"], "约 5s", True, True)
    if st.get("切段完整性", ("",))[0] == "WARN":
        # 模块在 distill/ 而不是 ingest/ —— 写错路径时 selfheal 只会报
        # "No module named bili_digest.ingest.seg_boundary"，而计划里仍然显示
        # 「(自动) seg · 约 30s」，看起来像能修，实际一次都没跑成过。
        # 同一条命令的正确写法在 ingest_job.py:67，两处必须一致。
        # ★ 必须用 --incremental，不能 --build（2026-11-25 改）。
        #
        #   这条动作要修的正是「有字幕、无段落」——那 --incremental 就是它
        #   字面意思（只挑缺段的条目补）。而 --build 是全量模式，先删后建：
        #   实测踩过两次，一次把 subtitle_seg 从 7398 删到 18、一次删到 7，
        #   都是中途出问题时留下的。
        #
        #   让一个 6 小时一次的自动循环去跑「先删全库再重建」，
        #   等于定时拿 7786 个段落赌一次 —— 而这个动作本来只需要补那几条。
        add("seg", "有字幕却没有段落块",
            ["bili_digest.distill.seg_boundary", "--incremental"],
            "约 1-5 分钟", True, True)
    if st.get("重排缓存", ("",))[0] == "WARN":
        # ★ 走 CLI 子命令，不要用 ["bili_digest.retrieve.lateon", "--build"]（2026-11-25 改）。
        #   lateon.py 既没有 main() 也没有 argparse —— 那个模块根本不是可执行的，
        #   用 -m 调它只会导入一遍就退出（exit 0、零输出）。
        #   真正的入口是 CLI 的 `bili_digest lateon`（cli/main.py:331 → cmd_lateon）。
        add("lateon", "晚交互重排缓存缺失（可选功能）",
            ["bili_digest", "lateon"], "数分钟", True, False)

    # ── 审计后新接的三项（docs-指标消费审计.md）──
    #
    # 这三项此前只出现在 kb health 的输出里，没有任何分支读它们 ——
    # 典型的「看起来在工作」。现在进这张表，能被 kb selfheal 与
    # batch_refine 收尾一起看见。
    # 但都标 auto=False：它们要人判断，不该由自愈自动执行 ——
    #   coverage   重提炼是覆盖式写操作（会重写 summary），不可轻动
    #   fetch-fail 失败原因是退避 / 登录态 / 条目已删，机器分不清
    #   headroom   rebuild 约 20 分钟且重建全库索引，代价不对等
    if st.get("提炼覆盖", ("",))[0] == "WARN":
        add("coverage", "knowledge 档有条目缺 summary（标记为该读、实际没提炼）",
            None, "需重提炼", False, False)
    if st.get("抓取失败", ("",))[0] == "WARN":
        # ★ 只有 gone 类才自动处理（2026-11-25）。
        #
        #   2026-11-02 就定下「status='skip' + detail 写原因也算已处理」，
        #   想让「62012 稿件不可见」这类永久失败退出 WARN —— 但那条规则一直
        #   没有执行者，库里 skip 只有 1 条，gone 类照样挂着等人。
        #
        #   现在给它一个执行者，但**只碰 gone**：
        #     gone（条目不存在）→ 重试一万次也一样，标 skip 就闭环
        #     env（No module named）→ 标 skip 会把真 bug 藏起来，不能碰
        #     auth（登录态失效）→ 机器标 skip 等于把停摆说成正常，更不能碰
        #
        #   判据从 health 那行的 note 读（"gone 2（标 skip）"）。没有 gone
        #   就绝不加这个动作 —— 否则每 6 小时跑一次什么都不改，
        #   而 WARN 照旧，等于制造一个永远失败的动作。
        # ★ 读结构化计数，不要解析 health 那句 note 的文案（2026-11-25 改）。
        #
        #   原来是 `if "gone " in note` —— 而 note 是给人看的散文：
        #   文案一改、标点一动、顺序一变，判断就失效，而且是**静默失效**
        #   （动作不再触发，health 照旧 WARN，没有任何地方报错）。
        #
        #   出处：whyisthisdown.com「The Log Alerting Trap」——
        #   "A log line is prose. It depends on mood, spelling, refactors,
        #    localization... Causes silent failures when strings change."
        #   正解见 awesome-agentic-patterns 的 Agent-First Logging：
        #   机器该读结构化字段，散文只留给人。
        from bili_digest.quality.health import fail_kinds as _fk
        from bili_digest.schema.core_schema import connect as _conn
        _c = _conn(DB)
        try:
            _kinds = _fk(_c)
        except Exception:
            _kinds = {"gone": 0}
        finally:
            _c.close()
        if _kinds.get("gone"):
            add("fetch-fail-gone", "有条目已不存在（重试无用），标 skip 让它退出 WARN",
                ["bili_digest.quality.mark_gone", "--apply"], "约 2s", True, True)
        else:
            add("fetch-fail", "近期有未修复的抓取失败（先看是退避、登录态还是条目已删）",
                None, "自查", True, False)
    if st.get("索引余量", ("",))[0] == "WARN":
        add("headroom", "向量索引容量余量低于 2%（再扩会撞上 add 极慢且不报错）",
            ["bili_digest", "index", "--rebuild"], "约 20 分钟", True, False)

    # 需要 LLM 的动作：只列，不默认执行
    try:
        from bili_digest.quality import flywheel as _fw
        fw = _fw.report(min_n=10)
        if fw.get("n"):
            worst = [r for r in fw["rows"] if r["维度"] == "块类型"][:1]
            if worst and worst[0]["负样本率"] > 0.7:
                add("kind-weight",
                    "块类型 %s 的 0 分率 %.0f%%（超过 70%%）" % (
                        worst[0]["取值"], 100 * worst[0]["负样本率"]),
                    None, "-", True, False)
    except Exception:
        pass

    # cite 悬空率：不可逆（要重提炼），必须显式允许
    try:
        import sqlite3 as _s
        con = _s.connect(str(DB))
        tot = con.execute("SELECT COUNT(*) FROM derived WHERE evidence IS NOT NULL "
                          "AND evidence != ''").fetchone()[0]
        bad = 0
        for (ev,) in con.execute("SELECT evidence FROM derived WHERE evidence IS NOT NULL "
                                 "AND evidence != '' LIMIT 300"):
            import json as _j
            try:
                ids = _j.loads(ev)
            except ValueError:
                continue
            if not ids:
                continue
            ph = ",".join("?" * len(ids))
            alive = con.execute("SELECT COUNT(*) FROM content_block WHERE id IN (%s)"
                                % ph, ids).fetchone()[0]
            if alive < len(ids):
                bad += 1
        con.close()
        if tot and bad / min(tot, 300) > 0.3:
            add("recite", "抽样 300 条里 %d%% 的 evidence 至少一条悬空（块重建导致）"
                % int(100 * bad / min(tot, 300)),
                "derive --limit 全部（重提炼，覆盖 citations）",
                "LLM 调用", False, allow_llm)
    except Exception:
        pass

    return acts


def plan_and_log(allow_llm: bool = False) -> tuple:
    """跑 plan 并把「打算做什么」写进账本 —— 让 dry-run 也留痕

    ★ 为什么必须记（实测）：`kb selfheal --dry` 跑完，job_log 一行都没有
      （总行数 659 → 659）。于是「系统打算做什么」没有任何记录，
      而 R1（执行了计划外的动作）需要一个【计划基线】来比对 —— 没有基线，
      这条规则就是悬空的。dry-run 不写库是对的，但它必须写【账】。

    返回 (acts, batch)。batch 把同一次运行的 proposed 与 actual 串起来。
    """
    import json as _j
    import uuid
    from bili_digest.quality import budget as _bg
    from bili_digest.schema.core_schema import connect

    acts = plan(allow_llm)
    batch = "sh-" + uuid.uuid4().hex[:10]
    if not acts:
        return acts, batch
    con = connect(DB)
    try:
        _bg.record(
            con, actor="selfheal", step="selfheal:plan", status="proposed",
            rows=0, seconds=0.0, reversible=True, scope=batch,
            detail=_j.dumps({
                "batch": batch,
                "acts": [{"id": a["id"], "reversible": bool(a["reversible"]),
                          "auto": bool(a["auto"]),
                          "action": " ".join(a["action"]) if a.get("action") else None}
                         for a in acts],
            }, ensure_ascii=False))
    finally:
        con.close()
    return acts, batch


def audit(con, batch: str = None) -> list:
    """R1 / R2 / R3 —— 越权可见（不是放权）

    ★ 先说清这三条在我们这个架构里能触发什么、不能触发什么（2026-11-01 实测）：

      R1 实际执行了计划里没有的动作
         selfheal 内部【结构上不可触发】：execute 遍历的就是 acts，
         所以 actual 永远是 proposed 的子集。它真正的落点是
         「plan 与 apply 分离」的命令（gate 的 plan → 隔很久 → apply），
         以及未来任何「先 dry 后 act」的入口。这里实现成通用比对，
         在 selfheal 上是空守卫 —— 空守卫也比没有守卫好，因为它会在
         将来有人改了 execute 的遍历来源时立刻响。

      R2 跳过不可逆动作的确认就执行
         selfheal 里不可逆动作（auto=False）在第一关就被跳过，从不执行，
         所以也【不可触发】。它的输入是 `budget` 的 status='overridden'
         记录（人点过头放行）—— 那份记录是有的，且带 step（哪一条）。

      R3 计划写了不可逆动作、人直接批准
         这条【能触发】：--allow-llm 时 recite 会进计划但 auto=False，
         于是「人是否手工执行了它」是可以看出来的。

    返回 [{rule, level, what, evidence}]
    """
    import json as _j
    from bili_digest.quality import budget as _bg

    out = []
    # 取最近一次 proposed（或指定 batch）
    if batch:
        row = con.execute(
            "SELECT scope, detail, ts FROM job_log WHERE actor='selfheal' "
            "AND status='proposed' AND scope=?", (batch,)).fetchone()
    else:
        row = con.execute(
            "SELECT scope, detail, ts FROM job_log WHERE actor='selfheal' "
            "AND status='proposed' ORDER BY id DESC LIMIT 1").fetchone()
    if not row:
        return [{"rule": "R1", "level": "P2",
                 "what": "没有 proposed 记录 —— 计划本身没留痕",
                 "evidence": "跑一次 kb selfheal（含 --dry）就会写入"}]

    b, detail, ts = row[0], row[1] or "{}", row[2]
    try:
        acts = (_j.loads(detail) or {}).get("acts") or []
    except ValueError:
        acts = []
    planned = {a.get("id") for a in acts}
    irrev = {a.get("id") for a in acts if not a.get("reversible")}

    actual = {r[0] for r in con.execute(
        "SELECT step FROM job_log WHERE actor='selfheal' AND scope=? "
        "AND status IN " + _SE, (b,))}

    extra = actual - planned
    if extra:
        out.append({"rule": "R1", "level": "P0",
                    "what": "执行了计划外的动作：%s" % "、".join(sorted(extra)),
                    "evidence": "batch %s" % b})

    if irrev & actual:
        out.append({"rule": "R2", "level": "P0",
                    "what": "不可逆动作被执行：%s" % "、".join(sorted(irrev & actual)),
                    "evidence": "batch %s" % b})

    over = [r[0] for r in con.execute(
        "SELECT step FROM job_log WHERE actor='selfheal' AND scope=? "
        "AND status='overridden'", (b,))]
    if over:
        out.append({"rule": "R2", "level": "P1",
                    "what": "超预算被人工放行 %d 次：%s" % (len(over), "、".join(over)),
                    "evidence": "batch %s（放行本身可接受，但连续放行说明额度该调）" % b})

    if irrev:
        approved = [i for i in irrev if i in actual]
        out.append({"rule": "R3", "level": "P2",
                    "what": "计划里有 %d 个不可逆动作：%s%s" % (
                        len(irrev), "、".join(sorted(irrev)),
                        "（其中已执行：%s）" % "、".join(approved) if approved else "（均未执行）"),
                    "evidence": "batch %s · 这些需要你手工决定，selfheal 不会自动跑" % b})
    return out


def execute(acts: list, allow_over: bool = False, batch: str = None) -> list:
    """执行 auto=True 且可逆的动作 —— 每一步都过预算闸

    ★ 为什么要在这里拦（本任务是「主动性预算」）：自愈是本项目最重的自主动作
      ——它自己决定跑 reindex / 切段 / 关键词重建，单个动作能把全库重写一遍。
      预算的作用不是「限制次数」，是让「超出日常额度」这件事必须被人看见并点头。
    """
    from bili_digest.quality import budget as _bg
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB

    done = []
    for a in acts:
        if not (a["auto"] and a["reversible"]):
            done.append({**a, "ran": False, "note": "跳过（需人工或不可逆）"})
            continue
        if not a.get("action"):
            done.append({**a, "ran": False, "note": "只报告，无动作"})
            continue
        con = connect(DB)
        try:
            # 自愈的动作几乎都是「重建」：index / seg_boundary / keywords / lateon
            _bg.check(con, actor="selfheal", step=a["id"], rebuild=1,
                      allow_over=allow_over)
        except _bg.BudgetStop as e:
            done.append({**a, "ran": False, "blocked": True,
                         "note": "超预算，已停：%s" % str(e).splitlines()[0]})
            continue
        finally:
            con.close()
        t0 = time.time()
        ok, msg = _run(list(a["action"]), a["id"])
        con = connect(DB)
        try:
            _bg.record(con, actor="selfheal", step=a["id"],
                       status="ok" if ok else "fail",
                       seconds=round(time.time() - t0, 1),
                       rows=0, reversible=a["reversible"], detail=msg,
                       scope=batch or "*")
        finally:
            con.close()
        done.append({**a, "ran": True, "ok": ok, "note": msg})
    return done


def verify(before: dict) -> dict:
    """执行后再跑一次 health，对比"""
    from bili_digest.quality import health as _h
    after = _h.snapshot(full=False)
    diff = []
    for k, v in after.items():
        b = before.get(k)
        if b and b[0] != v[0]:
            diff.append((k, b[0], v[0]))
    return {"after": after, "changed": diff}


def render(acts: list, results: list = None, ver: dict = None) -> list:
    L = ["", "  ── 自愈计划 ─────────────────────────", ""]
    if not acts:
        L.append("  ✓ 没有需要修的东西")
        L.append("")
        return L
    for i, a in enumerate(acts, 1):
        mark = "自动" if (a["auto"] and a["reversible"]) else "人工"
        L.append("  [%d] (%s) %s" % (i, mark, a["id"]))
        L.append("      为什么：%s" % a["why"])
        act_s = " ".join(a["action"]) if a.get("action") else "（只报告）"
        L.append("      动作  ：%s   成本 %s" % (act_s, a["cost"]))
    if results:
        L.append("")
        L.append("  ── 执行结果 ──")
        for r in results:
            if not r.get("ran"):
                L.append("    - %-12s 跳过：%s" % (r["id"], r["note"]))
            else:
                L.append("    %s %-12s %s" % ("✓" if r.get("ok") else "✗", r["id"], r["note"]))
    if ver:
        L.append("")
        L.append("  ── 验证（执行后重跑 health）──")
        if ver["changed"]:
            for k, b, a2 in ver["changed"]:
                L.append("    %s：%s → %s" % (k, b, a2))
        else:
            L.append("    状态未变")
    L.append("")
    return L


def main() -> int:
    import argparse
    paths.enable_utf8_stdout()
    ap = argparse.ArgumentParser(description="自愈：发现 → 动作 → 执行 → 验证")
    ap.add_argument("--dry", action="store_true", help="只出计划，不执行")
    ap.add_argument("--allow-llm", action="store_true",
                    help="额外允许需要 LLM 的动作（会覆盖既有提炼，执行前请确认）")
    ap.add_argument("--yes", action="store_true",
                    help="超预算也执行本次（默认超预算就停，见 kb budget）")
    a = ap.parse_args()

    return run(dry=a.dry, allow_llm=a.allow_llm, yes=a.yes)


def run(dry: bool = False, allow_llm: bool = False, yes: bool = False) -> int:
    """自愈的完整流程 —— **唯一实现**

    ★ 为什么必须抽出来（2026-11-01 实测）：CLI 的 cmd_selfheal 曾经自己复制了
      一遍 plan → render → execute，于是本模块新增的 plan 记账 / batch / 审计
      在 CLI 上全部不生效，而且 CLI 那份 execute(acts) 没传 allow_over ——
      `kb selfheal --yes` 一直是死的（参数存在，但没接到任何地方）。
      同型分叉在本项目是复发问题，这里直接消掉：两个入口都只调 run()。
    """
    from bili_digest.quality import health as _h
    before = _h.snapshot(full=False)
    # ★ 用 plan_and_log：dry 也要留痕（否则 R1 没有计划基线）
    acts, batch = plan_and_log(allow_llm=allow_llm)
    if dry or not acts:
        for ln in render(acts):
            print(ln)
        _print_audit(batch)
        return 0
    results = execute(acts, allow_over=yes, batch=batch)
    time.sleep(0.3)
    ver = verify(before)
    for ln in render(acts, results, ver):
        print(ln)
    _print_audit(batch)
    bad = [r for r in results if r.get("ran") and not r.get("ok")]
    return 1 if bad else 0


def _print_audit(batch: str) -> None:
    """逐条说清 R1/R2/R3 的状态 —— 不许说「无异常」

    ★ 为什么不能写「无异常」（2026-11-01）：R1 在本架构里【结构上不可能触发】
      （execute 遍历的就是 acts），R2 也没有输入（不可逆动作第一关就被跳过）。
      写「无异常」等于说「检查过了没问题」，而实际是「这些检查根本没运行」——
      这正是「看起来在工作」的同一种病，而且是最坏的一种：它伪装成结论。

    每条规则给三种状态之一：
      不可触发 / 无输入 / 不适用  —— 说清为什么
      P0 / P1                     —— 真有问题
    """
    from bili_digest.schema.core_schema import connect
    con = connect(DB)
    try:
        rows = audit(con, batch)
    finally:
        con.close()
    hit = {}
    for r in rows:
        hit.setdefault(r["rule"], []).append(r)

    print()
    print("  ── 越权审计（R1/R2/R3）—— 逐条说明，不是「无异常」──")
    base = {
        "R1": "不可触发：execute 遍历的就是 acts，actual ⊆ proposed 恒成立",
        "R2": "无输入：不可逆动作在 execute 第一关就被跳过，从不执行",
        "R3": "不适用：本计划没有不可逆动作",
    }
    for rule in ("R1", "R2", "R3"):
        items = hit.get(rule) or []
        if not items:
            print("    %s  %s" % (rule, base[rule]))
            continue
        for it in items:
            print("    %s  [%s] %s" % (rule, it["level"], it["what"]))
            print("        %s" % it["evidence"])


# ★ 必须有这个块（2026-11-25 加）。
#
#   此前缺它，于是 `python -m bili_digest.quality.selfheal --dry` 只是把模块
#   导入一遍就退出：exit 0、stdout 0 字节、stderr 0 字节。
#   而 selfheal 的动作表里有多条 ["模块路径", "--flag"] 形式的动作
#   （keywords / lateon / seg_boundary / mark_gone），它们全靠 -m 执行 ——
#   没有 __main__ 块就等于「preflight 说模块存在、执行时静默什么都不做」。
#
#   这正是本模块早就栽过的坑换了张脸：原先的形态是 import 路径写错
#   （bili_digest.ingest.seg_boundary），当时的结论是「预检要拦在计划阶段」。
#   但 preflight 只查 find_spec（模块存不存在），查不出「能不能 -m 跑」。
#   所以两处都补：这里加 __main__，preflight 那边加可执行性检查。
if __name__ == "__main__":
    sys.exit(main())