#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
gate —— 认识论晋升门：knowledge 的断言必须过测试，而不是「分数够格」

问题
    lifecycle 的晋升靠 score（density/quality/freshness/marked/saved/source 加权）。
    分数回答的是「值不值得留」，不是「这条断言可不可信」。两者正交：
    内容扎实的视频，其提炼照样可能引用对不上、实体是编的。

    依据 arXiv 2505.00018（HE2-Net）：provisional 与 validated 资产分开，
    promotes only after tests and peer checks；重配置用 guard flip，
    可瞬时撤销。本模块把那两条落成：两级门 + 可回滚的审计记录。

为什么是两级、两轴
    实测（knowledge 310 条，2026-11-01）：
      · 内容规模（块数）有真实分布：中位 237、p10 56，27 条 < 50 块
      · 引用可回查率有分布：中位 0.947、p25 0.882，22 条 < 0.8
      · 摘要实体的 Conformity 几乎没有分辨力：309/310 零缺失
      · cites 带 quote 的覆盖率是【二值】：102 条 0%、205 条 100%，中间为空 ——
        它量的是提炼批次（cites 格式改版前后），不是可信度

    所以：
      硬门（scale / conformity）→ 不过回 raw：素材不够或断言编造，
        这两条是「内容本身不成立」，与经济分层同向。
      软门（traceability）→ 不过只把 epistemic 降为 provisional，仍留 knowledge：
        「引用不可验证」是认识论状态，不是「这条不该留」。
        把 102 条格式落后的条目踢回 raw，会把批次差异误判成内容不可信。

控制论落点
    · 反馈回路：每次运行把 metrics 写进 gate_audit，下次以它为基线对比漂移
    · 可观测：plan() 给出每条的门判定与原因，不靠猜
    · 可撤销：apply 记 from/to，revert 按 batch 反向还原并写 reverted_at
    · 必要多样性：两级门 + 双轴（tier / epistemic）+ 人工标记优先
    · 规则性：阈值集中在 GATES，带 RULE_VERSION，不散落在调用点
"""

import json
import time

from bili_digest.schema.core_schema import now_sec

RULE_VERSION = "gate-1"

# 阈值与依据（括号里是 knowledge 310 条的实测支撑）
GATES = {
    "scale": {
        "min_blocks": 50,        # p10=56，挡 27 条（8.7%）；低于此提炼没有可引用的素材
        "min_chars": 1000,       # p10=2606，仅作兜底（块少但字多的碎片型）
        "level": "hard",         # 不过 → 回 raw
    },
    "conformity": {
        "max_missing": 0,        # 309/310 已满足；保留为硬条件，挡编造与退化
        "level": "hard",
    },
    "traceability": {
        "min_ok_rate": 0.80,     # 中位 0.947、p25 0.882，挡 22 条（10.7%）
        "require_quote": True,   # 无 quote 视为不可验证（旧批次 102 条）
        "level": "soft",         # 不过 → epistemic=provisional，仍留 knowledge
    },
}

# 不进门的块：派生物块不是素材，规模门只数素材
DERIVED_KINDS = ("summary", "key_points", "insights", "topics",
                 "audience", "scores", "seg_summary")

_DDL_AUDIT = """
CREATE TABLE IF NOT EXISTS gate_audit (
  id INTEGER PRIMARY KEY,
  item_uid TEXT NOT NULL,
  axis TEXT NOT NULL,           -- tier | epistemic
  from_value TEXT,
  to_value TEXT NOT NULL,
  gate TEXT NOT NULL,           -- scale | conformity | traceability
  reason TEXT NOT NULL,
  metrics TEXT NOT NULL,        -- 判定时的实测值（下次复测的基线）
  rule_version TEXT NOT NULL,
  batch TEXT NOT NULL,
  decided_at INTEGER NOT NULL,
  reverted_at INTEGER
)
"""


def _ensure(con) -> None:
    """只在 apply 时建审计表

    ★ 不给 lifecycle 加 epistemic 列：那是【测量结果】，可重算；
      tier 才是【状态】。两份真相就是零份真相 —— 状态存库、测量每次现算，
      审计表只记「某时刻判过什么」，不承担当前状态。
    """
    con.execute(_DDL_AUDIT)
    con.commit()


def _metrics(con, uid: str) -> dict:
    """一条的门判定所需实测值

    全部现算、不读缓存：门若建立在缓存上，缓存一旧就判错，而且错得无声。
    """
    from bili_digest.quality import fix_cites as fc
    from bili_digest.quality.faithfulness import entities, materials

    row = con.execute("SELECT * FROM item WHERE uid=?", (uid,)).fetchone()
    if row is None:
        return {}
    d = {}
    for r in con.execute("SELECT kind,content FROM derived WHERE item_uid=?", (uid,)):
        d[r["kind"]] = r["content"]
    ph = ",".join("?" * len(DERIVED_KINDS))
    stat = con.execute(
        "SELECT COUNT(*) n, COALESCE(SUM(LENGTH(text)),0) chars FROM content_block "
        "WHERE item_uid=? AND kind NOT IN (" + ph + ")",
        (uid,) + DERIVED_KINDS).fetchone()
    blocks = {b["id"]: b for b in con.execute(
        "SELECT id,kind,offset_sec,text FROM content_block WHERE item_uid=?", (uid,))}
    try:
        kp = json.loads(d.get("key_points") or "[]")
        ins = json.loads(d.get("insights") or "[]")
    except Exception:
        kp, ins = [], []
    cites = [c for it in (kp + ins) if isinstance(it, dict)
             for c in (it.get("cites") or [])]
    withq = sum(1 for c in cites if fc._quote_of(c))
    ok = 0
    for c in cites:
        b = blocks.get(fc._id_of(c))
        q = fc._quote_of(c)
        if b is not None and q and q in (b["text"] or ""):
            ok += 1
    body = materials(row, con.execute)
    try:
        summ = str(json.loads(d.get("summary") or '""'))
    except Exception:
        summ = str(d.get("summary") or "")
    ents = entities(summ)
    miss = [e for e in ents if e not in body]
    return {"blocks": stat["n"], "chars": stat["chars"],
            "cites": len(cites), "with_quote": withq, "cite_ok": ok,
            "ok_rate": (ok / len(cites)) if cites else None,
            "entities": len(ents), "missing": len(miss),
            "key_points": len(kp), "insights": len(ins)}


def judge(m: dict) -> list:
    """按 GATES 判定，返回未通过的 [(gate, level, reason)]

    规则集中在这里，apply/plan/测试共用一份 —— 判定写在两处就会漂移，
    本项目在档位判定上已经因此出过一次（decide 与 sweep 各有一套阈值）。
    """
    fails = []
    g = GATES["scale"]
    if m.get("blocks", 0) < g["min_blocks"] and m.get("chars", 0) < g["min_chars"]:
        fails.append(("scale", g["level"],
                      "素材不足（块 %d 需 %d，字 %d 需 %d）" % (
                          m.get("blocks", 0), g["min_blocks"],
                          m.get("chars", 0), g["min_chars"])))
    g = GATES["conformity"]
    if m.get("missing", 0) > g["max_missing"]:
        fails.append(("conformity", g["level"],
                      "实体缺失 %d 个（上限 %d）" % (m["missing"], g["max_missing"])))
    g = GATES["traceability"]
    if m.get("cites", 0) == 0:
        fails.append(("traceability", g["level"], "没有引用"))
    elif m.get("with_quote", 0) == 0:
        # 旧格式（cites 只有 id 没有 quote）：信息当初就没写进库，无从验证也无从修复。
        # 注释已写明「它量的是提炼批次，不是可信度」—— 把格式欠账记成内容问题，
        # 会让重新提炼之前的每一条都被误降级。单独归为 unverified：仍留 knowledge，
        # 不参与降级，等 --force 重新提炼补齐。
        fails.append(("traceability", "unverified", "引用无 quote（旧格式，无从验证）"))
    elif (m.get("ok_rate") or 0) < g["min_ok_rate"]:
        fails.append(("traceability", g["level"],
                      "可回查率 %.2f < %.2f" % (m["ok_rate"] or 0, g["min_ok_rate"])))
    return fails


def evaluate(con, tier: str = "knowledge") -> list:
    """逐条判定，不写库

    人工标记（tag kind=marked）的条目不参与降级：门是自动判断，
    人工判断优先。当前库里 marked 为 0 条，机制先立着。

    ★ 不调 _ensure：只读模式不该改 schema。建表与加列只在 apply 时做 ——
      否则「先出方案、不动库」这句话就是假的（ALTER 一旦执行不可静默撤销）。
    """
    uids = [r[0] for r in con.execute(
        "SELECT item_uid FROM lifecycle WHERE tier=?", (tier,))]
    marked = {r[0] for r in con.execute(
        "SELECT item_uid FROM tag WHERE kind='marked'")}
    out = []
    for uid in uids:
        m = _metrics(con, uid)
        fails = judge(m)
        if uid in marked:
            verdict = "manual"
        elif any(f[1] == "hard" for f in fails):
            verdict = "reject"
        elif any(f[1] == "soft" for f in fails):
            verdict = "provisional"
        elif fails:
            # 只剩 unverified：格式欠账，不是内容问题。不写库，只在汇报里单列。
            verdict = "unverified"
        else:
            verdict = "validated"
        out.append({"uid": uid, "metrics": m, "fails": fails,
                    "manual": uid in marked, "verdict": verdict})
    return out


def plan(con, tier: str = "knowledge") -> dict:
    """汇总（只读）：各判定的条数与原因分布"""
    rows = evaluate(con, tier)
    cnt = {}
    for r in rows:
        cnt[r["verdict"]] = cnt.get(r["verdict"], 0) + 1
    # 原因按最终判定分栏：reject 与 provisional 混在一起统计会让
    # 「回 raw 的原因」和「只降 epistemic 的原因」看起来是同一件事
    why = {"reject": {}, "provisional": {}}
    for r in rows:
        box = why.get(r["verdict"])
        if box is None:
            continue
        for g, _lv, _msg in r["fails"]:
            box[g] = box.get(g, 0) + 1
    return {"tier": tier, "total": len(rows), "verdicts": cnt,
            "reasons": why, "rows": rows, "rule_version": RULE_VERSION}


def apply(con, tier: str = "knowledge",
          verdicts=("reject", "provisional", "validated"),
          dry_run: bool = True) -> dict:
    """执行门判定（默认 dry_run）

    reject     → tier 改为 raw，epistemic 清空
    provisional→ tier 不动，epistemic='provisional'
    validated  → epistemic='validated'（正向也记录，便于下次对比）

    每次写一条 gate_audit：from/to、原因、当时的 metrics、批次号。
    metrics 是【复测基线】—— 下次运行拿它比，才知道指标是真的变了还是没动。
    """
    rows = evaluate(con, tier)
    batch = time.strftime("%Y%m%d-%H%M%S")
    _ensure(con)
    changed = []
    for r in rows:
        if r["verdict"] not in verdicts:
            continue
        prev = con.execute(
            "SELECT tier,reason FROM lifecycle WHERE item_uid=?",
            (r["uid"],)).fetchone()
        from_tier = prev[0] if prev else None
        if r["verdict"] == "reject":
            to_tier = "raw"
            axis, from_value, to_value = "tier", from_tier, to_tier
            reason = "；".join(f[2] for f in r["fails"] if f[1] == "hard")
        elif r["verdict"] == "provisional":
            # 不改 tier：不可验证是认识论判断，不是经济判断。
            # 只落审计 —— 状态仍只有 tier 一份，这里记的是「判过一次」。
            to_tier = from_tier
            axis = "verdict"
            from_value = None
            to_value = "provisional"
            reason = "；".join(f[2] for f in r["fails"])
        else:
            to_tier = from_tier
            axis = "verdict"
            from_value = None
            to_value = "validated"
            reason = "过全部门"
        changed.append({"uid": r["uid"], "verdict": r["verdict"],
                        "from": from_tier, "to": to_tier, "reason": reason})
        if dry_run:
            continue
        metrics = dict(r["metrics"])
        metrics["prev_reason"] = prev[1] if prev else None
        con.execute(
            "INSERT INTO gate_audit(item_uid,axis,from_value,to_value,gate,"
            "reason,metrics,rule_version,batch,decided_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (r["uid"], axis, from_value, to_value,
             (r["fails"][0][0] if r["fails"] else "all"), reason,
             json.dumps(metrics, ensure_ascii=False), RULE_VERSION, batch,
             now_sec()))
        if axis == "tier":
            con.execute("UPDATE lifecycle SET tier=?, reason=? WHERE item_uid=?",
                        (to_tier, ("gate-" + RULE_VERSION + " " + reason)[:200],
                         r["uid"]))
    if not dry_run:
        con.commit()
    return {"batch": batch, "changed": changed, "dry_run": dry_run,
            "rule_version": RULE_VERSION,
            "counts": {v: sum(1 for c in changed if c["verdict"] == v)
                       for v in verdicts}}


def revert(con, batch: str) -> dict:
    """撤销一个批次：按 gate_audit 把 from_value 写回，并标记 reverted_at

    撤销本身要可验证：返回还原条数与跳过条数；已被后续批次改过的条目不还原
    （否则会把更新的判断覆盖成旧的）。
    """
    _ensure(con)
    rows = con.execute(
        "SELECT id,item_uid,axis,from_value,to_value FROM gate_audit "
        "WHERE batch=? AND reverted_at IS NULL ORDER BY id DESC", (batch,)
    ).fetchall()
    done = skipped = 0
    now = now_sec()
    for r in rows:
        later = con.execute(
            "SELECT 1 FROM gate_audit WHERE item_uid=? AND id>? "
            "AND reverted_at IS NULL LIMIT 1", (r[1], r[0])).fetchone()
        if later:
            skipped += 1
            continue
        if r[2] == "tier":
            con.execute("UPDATE lifecycle SET tier=? WHERE item_uid=?",
                        (r[3], r[1]))
        # axis='verdict' 的记录不改状态，撤销只需标记 reverted_at
        con.execute("UPDATE gate_audit SET reverted_at=? WHERE id=?", (now, r[0]))
        done += 1
    con.commit()
    return {"batch": batch, "reverted": done, "skipped": skipped}


def main() -> int:
    import argparse
    from bili_digest import paths as _p
    _p.enable_utf8_stdout()
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB

    ap = argparse.ArgumentParser(description="认识论晋升门（默认只读）")
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--tier", default="knowledge")
    ap.add_argument("--apply", action="store_true", help="真的写库（否则只出方案）")
    ap.add_argument("--revert", metavar="BATCH", help="撤销某个批次")
    a = ap.parse_args()

    con = connect(a.db)
    con.row_factory = __import__("sqlite3").Row
    if a.revert:
        print(revert(con, a.revert))
        con.close()
        return 0
    r = plan(con, a.tier)
    print("  规则版本 %s · %s 档 %d 条" % (r["rule_version"], r["tier"], r["total"]))
    for k in ("validated", "provisional", "reject", "manual"):
        if r["verdicts"].get(k):
            print("    %-12s %3d" % (k, r["verdicts"][k]))
    for tag, key in (("回 raw 的原因", "reject"), ("降 provisional 的原因", "provisional")):
        box = (r["reasons"] or {}).get(key) or {}
        if not box:
            continue
        print("  %s：" % tag)
        for k, v in sorted(box.items(), key=lambda x: -x[1]):
            print("    %-20s %3d" % (k, v))
    if a.apply:
        res = apply(con, a.tier, dry_run=False)
        print("\n  已执行 batch=%s：%s" % (res["batch"], res["counts"]))
        print("  撤销：python -m bili_digest.quality.gate --revert %s" % res["batch"])
    else:
        print("\n  （只读。加 --apply 才写库）")
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
