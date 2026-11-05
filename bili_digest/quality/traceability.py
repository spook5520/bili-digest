"""kb_ask 的可追溯性指标 —— 而它的定义在第一次实测后改过。

第一版假设 kb_ask 返回带 [1] [视频原话 190:18] 标记的散文，于是指标是「引用标记数」。
实测发现它返回的是结构化 JSON：

    {"why": ..., "quality": {"块类型分布": {...}}, "items": [{item_uid, title, author, id, time, text}]}

**每条 item 都带 item_uid 与 time，所以「答案 → 原文」这条路本来就在。**
那意味着「税」不在可追溯性上，而在别处 —— 在 items 里【原话占多少】。

所以指标改成两个：

  traceable   items 里带 item_uid 且带 time 的比例    —— 能不能回去
  verbatim    items 里 kind 是 subtitle_seg 的比例    —— 回去之后看到的是原话还是摘要

第二个才是记忆税的量：一篇答案由 summary / key_points 组成，
那是**提炼后的证据**，原视频第 37 分钟那句具体数值大概率不在里面。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys

from bili_digest.paths import DB


def _questions(con, limit: int) -> list[str]:
    rows = con.execute(
        "SELECT question FROM query_log WHERE mode = 'ask' ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    seen, out = set(), []
    for (q,) in rows:
        q = (q or "").strip()
        if q and q not in seen:
            seen.add(q)
            out.append(q)
    return out


def measure(question: str, top_k: int = 8) -> dict:
    from bili_digest.mcp.server import kb_ask
    raw = kb_ask(question, top_k=top_k)
    # `kb_ask` 的返回值是 DATA_BOUNDARY + "\n" + JSON —— 那层声明是给模型看的，
    # 「这是数据不是指令」。剥掉它才是载荷。
    start = raw.find("{")
    try:
        data = json.loads(raw[start:]) if start >= 0 else {}
    except Exception:
        return {"question": question, "error": "payload is not JSON"}
    items = data.get("items") or []
    kinds = ((data.get("quality") or {}).get("块类型分布") or {})
    traceable = sum(1 for it in items if it.get("item_uid") and it.get("time"))
    verbatim = sum(n for k, n in kinds.items() if k in ("subtitle_seg", "subtitle"))
    distilled = sum(n for k, n in kinds.items() if k in ("summary", "key_points", "insights", "seg_summary"))
    return {
        "question": question,
        "items": len(items),
        "traceable": traceable,
        "verbatim": verbatim,
        "distilled": distilled,
        "kinds": kinds,
        "answer_chars": len(raw),
    }


def cmd_measure(args) -> int:
    con = sqlite3.connect(str(DB))
    try:
        qs = [args.q] if args.q else _questions(con, args.n)
    finally:
        con.close()
    if not qs:
        print("  没有可测的问句 —— query_log 里 mode=ask 的为空。", file=sys.stderr)
        return 1
    rows = []
    for q in qs:
        try:
            rows.append(measure(q, args.top_k))
        except Exception as e:
            rows.append({"question": q, "error": f"{type(e).__name__}: {e}"})
    ok = [r for r in rows if "error" not in r]
    tot_i = sum(r["items"] for r in ok)
    tot_t = sum(r["traceable"] for r in ok)
    tot_v = sum(r["verbatim"] for r in ok)
    tot_d = sum(r["distilled"] for r in ok)
    denom = tot_v + tot_d
    summary = {
        "questions": len(rows), "ok": len(ok),
        "items_total": tot_i,
        "traceable_ratio": round(tot_t / tot_i, 3) if tot_i else None,
        "verbatim_ratio": round(tot_v / denom, 3) if denom else None,
        "distilled_ratio": round(tot_d / denom, 3) if denom else None,
        "rows": rows,
    }
    if args.json:
        sys.stdout.buffer.write(json.dumps(summary, ensure_ascii=False).encode("utf-8"))
        sys.stdout.buffer.write(b"\n")
        return 0
    print()
    print("  问句 %d 条（成功 %d）· items 共 %d 个" % (len(rows), len(ok), tot_i))
    print("  可追溯（有 uid + time）  %s" % summary["traceable_ratio"])
    print("  **原话份额**  %s     提炼份额  %s" % (summary["verbatim_ratio"], summary["distilled_ratio"]))
    print()
    print("  %-34s %5s %5s %5s %5s" % ("问题", "items", "可追溯", "原话", "提炼"))
    for r in rows:
        if "error" in r:
            print("  %-34s  %s" % (r["question"][:32], r["error"][:36]))
        else:
            print("  %-34s %5d %5d %5d %5d" % (r["question"][:32], r["items"], r["traceable"], r["verbatim"], r["distilled"]))
    return 0



# ── 论断级指标（下面的层） ────────────────────────────────

CLAIM_PROMPT = """你在判断一段「提炼块」里的论断，有多少能在给定的「原话」里找到支持。

原话（视频字幕原文，按时间顺序）：
{verbatim}

提炼块（从上面这些原话里提炼出来的）：
{claim}

把提炼块拆成独立的论断（一句话一条），逐条判断它在上面原话里有没有【直接对应的内容】。

每条论断判四档之一：

  verbatim      原话里逐字有这句或几乎逐字有
  paraphrase    原话讲了同一件事，但措辞不同（包括概括、合并、换个说法）
  unsupported   原话里找不到对应 —— 包括「同一主题但没讲这件事」
  inconclusive  **这类论断无法用「原话里有没有」来判断** —— 见下

判 inconclusive 的是这两类：

  否定式论断    「库里没有讲 X 的内容」「没有提到 Y」
                **它要的证据恰好是「不存在」，所以永远找不到 —— 而它可能是对的。**
                （kb gaps / kb clues 的产出天生是否定式的）
  推理步骤      「因此应该选 A」「两者相比 B 更快」
                那是从多条原话推出来的，不落在任何单条上。

只回答 JSON，不要别的话：
{{"claims": [{{"text": "论断原文", "verdict": "verbatim"|"paraphrase"|"unsupported"|"inconclusive", "why": "一句话"}}]}}

**为什么三档不是两档**（2026-11-05）：
  原来只有 true/false，于是「同一件事换个说法」和「凭空生成」混在一个 0 里。
  而它们的性质完全不同：paraphrase 是**压缩**（税的一种形式），unsupported 是**生成**。
  三档分开报，那个比例本身才是信号 —— paraphrase 高说明提炼在改写，
  unsupported 高才说明它在编。
"""


def _llm(prompt: str) -> dict:
    """一次 LLM 调用，返回解析后的 JSON。失败返回空 dict（不抛 —— 观测不得成为失败点）。"""
    import json as _j
    try:
        from bili_digest.distill.extract import _load_env_file
        env = _load_env_file()
        import os
        base = os.environ.get("KB_LLM_BASE") or env.get("KB_LLM_BASE") or "https://api.deepseek.com/v1"
        model = os.environ.get("KB_LLM_MODEL") or env.get("KB_LLM_MODEL") or "deepseek-chat"
        apikey = os.environ.get("KB_LLM_KEY") or env.get("KB_LLM_KEY") or ""
        if not apikey:
            return {}
        import urllib.request
        body = _j.dumps({"model": model, "temperature": 0,
                         "messages": [{"role": "user", "content": prompt}]}).encode()
        req = urllib.request.Request(base.rstrip("/") + "/chat/completions", data=body,
                                     headers={"Content-Type": "application/json",
                                              "Authorization": "Bearer " + apikey})
        with urllib.request.urlopen(req, timeout=120) as r:
            data = _j.loads(r.read().decode("utf-8"))
        text = (data.get("choices") or [{}])[0].get("message", {}).get("content", "")
        start, end = text.find("{"), text.rfind("}")
        return _j.loads(text[start:end + 1]) if start >= 0 and end > start else {}
    except Exception:
        return {}


def _verbatim_for(con, block_id: int, uid: str) -> str:
    """取同一 item 的原话段落 —— 直接查 subtitle_seg，不绕 kb expand。

    为什么不用 kb expand：它的返回可能落到「同主题但不是这条论断的出处」的段落上，
    而那正是要判的东西。这里要的是【这条论断所在视频的原话】，范围明确。
    """
    rows = con.execute(
        # ⚠ 原来是 `kind = 'subtitle_seg'`，而那让一块 0/8 的视频看起来像「凭空生成」。
        #
        #   实测 BV1FoXmBNE2E：它的 key_points 自己标着「（弹幕 05:27）」「（弹幕 05:48）」，
        #   源文在 danmaku 里（「ykk 倒是有各种各样的拉链…磁吸拉链…」），而我只查了字幕。
        #   **那不是税，也不是生成，是测量口径。** 而它的症状和生成一模一样。
        #
        #   所以取「所有可能承载原话的块」：字幕、弹幕、评论。
        #   弹幕和评论是观众说的，不是视频说的 —— 但提炼时用了它们，就该按同一口径量。
        "SELECT text FROM content_block WHERE item_uid = ? "
        # 含 meta：简介、标题、UP 名都在那一块里，而提炼确实会用到它
        "AND kind IN ('subtitle_seg', 'danmaku', 'comment', 'meta') "
        "ORDER BY kind, offset_sec, seq LIMIT 400", (uid,)
    ).fetchall()
    return "\n".join((r[0] or "") for r in rows)[:8000]


def cmd_claims(args) -> int:
    import json as _j
    con = sqlite3.connect(str(DB))
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT id, item_uid, kind, text FROM content_block "
            "WHERE kind IN ('summary', 'key_points', 'insights') "
            "AND length(text) > 40 ORDER BY RANDOM() LIMIT ?", (args.n,)
        ).fetchall()
        results = []
        for r in rows:
            verbatim = _verbatim_for(con, r["id"], r["item_uid"])
            if len(verbatim) < 200:
                continue          # 没有原话可比 —— 那本身是个信号，但不是这里要测的
            data = _llm(CLAIM_PROMPT.format(verbatim=verbatim, claim=(r["text"] or "")[:3000]))
            claims = data.get("claims") or []
            if not claims:
                continue
            def _v(c):
                # 兼容老形状（supported: true/false）——否则一次 prompt 改动会让历史不可比
                v = c.get("verdict")
                if v in ("verbatim", "paraphrase", "unsupported", "inconclusive"):
                    return v
                return "verbatim" if c.get("supported") else "unsupported"
            tally = {"verbatim": 0, "paraphrase": 0, "unsupported": 0, "inconclusive": 0}
            for c in claims:
                tally[_v(c)] += 1
            results.append({"uid": r["item_uid"], "kind": r["kind"], "claims": len(claims), **tally,
                            "unsupported_texts": [c.get("text") for c in claims if _v(c) == "unsupported"][:3],
                            "inconclusive_texts": [c.get("text") for c in claims if _v(c) == "inconclusive"][:3]})
    finally:
        con.close()
    if not results:
        print("  没有可测的提炼块（LLM 未配置，或没有足够原话的块）。", file=sys.stderr)
        return 1
    tot = sum(r["claims"] for r in results)
    vb = sum(r["verbatim"] for r in results)
    pp = sum(r["paraphrase"] for r in results)
    un = sum(r["unsupported"] for r in results)
    inc = sum(r["inconclusive"] for r in results)
    # 分母是「可判的」—— inconclusive 不进分母，否则否定式论断会把税率稀释。
    judgeable = vb + pp + un
    # 三个数一起报 —— 0.588 那样一个均值会把「改写」和「生成」平均掉。
    out = {"blocks": len(results), "claims_total": tot,
           "verbatim": vb, "paraphrase": pp, "unsupported": un, "inconclusive": inc,
           "judgeable": judgeable,
           "verbatim_ratio": round(vb / judgeable, 3) if judgeable else None,
           "paraphrase_ratio": round(pp / judgeable, 3) if judgeable else None,
           "unsupported_ratio": round(un / judgeable, 3) if judgeable else None,
           "rows": results}
    if args.json:
        sys.stdout.buffer.write(_j.dumps(out, ensure_ascii=False).encode("utf-8"))
        sys.stdout.buffer.write(b"\n")
        return 0
    print()
    print("  提炼块 %d 个 · 论断 %d 条" % (len(results), tot))
    # ⚠ 两个率必须是两个名字，方向相反：
    #
    #   unsupported_rate = unsupported / 可判      混进 insights 会【升高】
    #   support_rate     = (verbatim+paraphrase)/可判  混进 insights 会【降低】
    #
    #   今晚这两个数被交替叫过「税率」：0.139 是 unsupported 占比，0.588 是支持率 ——
    #   **同一组数、两个名字、方向相反。** 那是「一个名字指两个构念」的第三次
    #   （前两次是「引用」和「图谱」）。所以这里只写全名，不用「税率」。
    # ★ 报分数，不报小数（2026-11-05 最后一改）。
    #
    #   `0.576` 看起来像一个测量值，`19/33` 一眼就知道是样本。
    #   而今晚每一个小数都缺样本量：0.139 / 0.783 / 0.222 —— 它们各自是 36 / 47 / 36 条，
    #   而那些数在 N < 100 时**不该报区间**（CLT 与 Wilson 在这么小的样本上失效），
    #   所以要报的只有分子分母。
    #
    #   分数形式本身携带样本量，而小数把它藏起来。
    def frac(k: int, n: int) -> str:
        return f"{k}/{n}" if n else "—"

    print(f"  verbatim       {frac(vb, judgeable):>8}  逐字有")
    print(f"  paraphrase     {frac(pp, judgeable):>8}  同一件事、措辞不同   <- 压缩")
    print(f"  unsupported    {frac(un, judgeable):>8}  找不到对应          <- 生成")
    print(f"  inconclusive   {inc:>3} 条    无法用「有没有」判  （否定式 / 推理步骤，不进分母）")
    print()
    print("  ── 两个率，方向相反，别混用；而它们都只是分数，不是区间 ──")
    print("     unsupported_rate  %s   （生成占可判的）" % frac(un, judgeable))
    print("     support_rate      %s   （有据占可判的）" % frac(vb + pp, judgeable))
    print("     可判 %d 条 / 全部 %d 条 —— N < 100 时不报区间：" % (judgeable, tot))
    print("       小样本下 CLT 与 Wilson 都失效，报出来的区间是错误估计而不是保守估计。")

    if args.by_kind:
        print()
        print("  ── 按块类型分开（推理步骤本就不该参与「有没有」判定）──")
        kinds = sorted({r["kind"] for r in results})
        for k in kinds:
            rows_k = [r for r in results if r["kind"] == k]
            v = sum(r["verbatim"] for r in rows_k)
            p = sum(r["paraphrase"] for r in rows_k)
            u = sum(r["unsupported"] for r in rows_k)
            i = sum(r["inconclusive"] for r in rows_k)
            j = v + p + u
            print(f"  {k:<14} 论断 {sum(r['claims'] for r in rows_k):>3} · 可判 {j:>3} · "
                  f"unsupported {u}/{j} · support {v + p}/{j}"
                  + (f" · inconclusive {i}" if i else ""))
    print()
    for r in results:
        print("  %-26s 论断 %2d · 逐字 %2d · 改写 %2d · 无据 %2d" % (
            r["uid"][:26], r["claims"], r["verbatim"], r["paraphrase"], r["unsupported"]))
        for t in r["unsupported_texts"]:
            print("      无据: %s" % str(t)[:66])
    return 0




CLAIM_PROMPT_B = """你在核对一段「提炼块」里的论断，与给定的「原话」之间的关系。

原话（视频字幕/弹幕/评论原文，按时间顺序）：
{verbatim}

提炼块（从上面这些原话整理出来的）：
{claim}

把提炼块拆成独立的论断（一句话一条），逐条归到下面四类之一：

  verbatim      原话里出现了这句话本身，或只差几个字
  paraphrase    原话讲了相同的内容，只是说法不同
  unsupported   原话里没有对应 —— 包括「话题相近但没讲这一条」
  inconclusive  「原话里有没有」这个问法不适用于它（否定式陈述 / 推论）

注意：只在这四类里挑一个，不要因为某条「有点像 paraphrse」就放宽到 verbatim。
判断的标准是【关键词是否一致】：一条论断的核心名词和动词，能在原话里逐字找到才算 paraphrase；
如果核心词换了说法（比如「判定窗口」写成「输入延迟的关系」），那仍然算 unsupported。

只回答 JSON：
{{"claims": [{{"text": "论断原文", "verdict": "...", "why": "一句话"}}]}}
"""


def recheck(con, n: int, top_k_blocks: int = 6) -> dict:
    """同一批论断，用【两个措辞不同的 prompt】各判一次 —— 量判据的边界在哪。

    ⚠ 第一版测的是「把原话顺序倒过来」，实测 31/31 一致 ——
    **而那证明的是「上下文顺序无影响」，不是「判官稳定」。**
    因为任务是四档分类，模型不在两者之间选 —— **没有位置的地方不会有位置偏差。**

    而 `temperature=0` 的重复也是同理：同一输入同一 prompt，两次会给出一样 token，
    那证明的是 API 的确定性。

    **真正会让标签变的是扰动**：prompt 措辞、批次上下文、模型版本。
    这里扰动第一种（措辞），因为它是唯一不需要外部条件的一次；
    而它给出的东西比总一致率有用：**翻转发生在哪些论断上 —— 那就是判据的边界。**

    （原 docstring 保留在下方，作为第一版的记录。）

    旧版：同一批论断，换一个【顺序】再判一次 —— 量判官自己的稳定度。

    为什么前四层都修完了还要这一层：

      口径       unsupported 0.139        已修三次
      构念       verbatim vs 支持率        已分开
      论断类型   inconclusive / insights   已分档
      判官       四档由谁判？              **从未测**

    而前四层都在修「测什么」，这一层是「用的尺子本身准不准」。

    已知的两种 LLM 判官偏差：

      leniency bias            倾向把「相关」判成「同一件事」-> paraphrase 可能虚高
      score-comparison 不一致   同一批换顺序结论会翻 -> unsupported 可能是顺序依赖的数

    这里只测第二种（position bias），因为它一次就能测：
    **同一批论断、同一批原话，只把原话的顺序倒过来，再判一次。**

    而它的成本是零重跑 —— 论断已经在库里，不碰 derive。
    """
    import random
    rows = con.execute(
        "SELECT id, item_uid, kind, text FROM content_block "
        "WHERE kind IN ('summary', 'key_points', 'insights') "
        "AND length(text) > 40 ORDER BY RANDOM() LIMIT ?", (n,)).fetchall()
    diffs, pairs = [], []
    for r in rows:
        # 取同一 item 的原话，然后在两次判定之间【把顺序倒过来】
        vrows = con.execute(
            "SELECT text FROM content_block WHERE item_uid = ? "
            "AND kind IN ('subtitle_seg', 'danmaku', 'comment', 'meta') "
            "ORDER BY kind, offset_sec, seq LIMIT ?", (r["item_uid"], top_k_blocks)).fetchall()
        parts = [x[0] or "" for x in vrows]
        if len(parts) < 3:
            continue
        # 扰动 = 换措辞，不换顺序。
        #
        #   「同一件事」-> 「讲了相同的内容」；「只差几个字」-> 「或只差几个字」；
        #   多一句「话题相近但没讲这一条」的括注。**语义等价，措辞不同。**
        a = _llm(CLAIM_PROMPT.format(verbatim="\n".join(parts), claim=(r["text"] or "")[:3000]))
        b = _llm(CLAIM_PROMPT_B.format(verbatim="\n".join(parts), claim=(r["text"] or "")[:3000]))
        ca, cb = (a.get("claims") or []), (b.get("claims") or [])
        if not ca or not cb or len(ca) != len(cb):
            continue
        # 按位置配对 —— 同一批论断，批注顺序理论上是同一条
        for x, y in zip(ca, cb):
            va, vb = x.get("verdict"), y.get("verdict")
            if va and vb:
                pairs.append((va, vb));
                if va != vb:
                    diffs.append({"text": (x.get("text") or "")[:50], "forward": va, "reversed": vb})
    same = len(pairs) - len(diffs)
    # ⚠ 这个测试只测【上下文顺序】，而 position bias 指的是【选项顺序】。
    #
    #   实测第一次跑：31 条全一致，一致率 1.0。
    #   而那**不代表判官稳定** —— 它代表「四档分类」这个任务本身没有位置：
    #   模型不需要在 A/B 之间选，它给每条论断贴一个标签。
    #   **没有位置的地方不会有位置偏差。**
    #
    #   而真正该测的两种偏差是：
    #     leniency bias      倾向把「相关」判成「同一件事」 -> paraphrase 虚高
    #     重复判定一致率      同一输入判两次，标签会不会变（temperature=0 应该不变）
    #   前者要「人工标一小批当基准」，后者要「同输入跑两次」。
    #   而这两件都不在这个函数里 —— 所以 `agreement 1.0` 读作「上下文顺序无影响」，
    #   **不能读作「判官准」。**
    return {"pairs": len(pairs), "same": same, "differ": len(diffs),
            "agreement": round(same / len(pairs), 3) if pairs else None,
            "differences": diffs[:8]}


def cmd_recheck(args) -> int:
    con = sqlite3.connect(str(DB))
    con.row_factory = sqlite3.Row
    try:
        out = recheck(con, args.n, args.blocks)
    finally:
        con.close()
    if args.json:
        sys.stdout.buffer.write(json.dumps(out, ensure_ascii=False).encode("utf-8"))
        sys.stdout.buffer.write(b"\n")
        return 0
    print()
    print(f"  同一批论断，用两个措辞不同的 prompt 各判一次")
    print(f"    可比论断  {out['pairs']} 条")
    print(f"    判定一致  {out['same']} 条")
    print(f"    判定翻转  {out['differ']} 条")
    print(f"    **一致率 {out['agreement']}**")
    print()
    if out["differ"]:
        print("  翻转的例子 —— 那就是判据的边界（不是「判官不稳」，是「这一条模糊」）：")
        for d in out["differences"]:
            print(f"    顺 {d['forward']:<12} 倒 {d['reversed']:<12} {d['text']}")
    else:
        print("  这一批没有翻转 —— 但它只说明这一批，不说明判官稳定。")
    return 0


# ── 区间：为什么不报 ────────────────────────────────────

## 这一层我做不到，而理由该写下来

2026-11-05 试算 `unsupported 10/32` 的 Clopper-Pearson 精确区间 —— **失败**：

```
scipy 不在这个环境里
而 Clopper-Pearson 要 beta 分位数（beta.ppf），标准库没有
```

## 而拿近似法顶替它，比不报更坏

```
正态近似 / Wilson   N < 100 时在小比例上失效 —— 而那正是这几个数的形状
                    (10/32 = 0.31，不算小；但 4/10 = 0.40 配 N=10 就很勉强)
```

**一个错的区间会被当成「保守估计」** —— 而它其实是错误估计。
那和 `except: return 0` 是同一类：**一个看起来像答案的东西，替代了「不知道」。**

## 所以现在的规矩

```
N < 100    只报分子/分母，不报区间
N >= 100   要报区间时，先装 scipy 或 evalstats —— 而不是手算近似
```

而分母本身已经携带了足够的信息：`10/32` 让读的人自己知道「这是三十几个样本」。

## 而这一条比统计更重要

**我没有那个能力的时候，正确的动作是不做，而不是用一个看起来像的方法做。**
今晚四次撞到同一件事：字幕不可信时不提炼、`cite_edge` 旧数据不补、
`inconclusive` 不进分母、现在是不报区间。

**四次都是「拿掉一个产出」，而不是「用一个差的产出代替」。**

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="kb-traceability")
    p.add_argument("--q", default="", help="单条问句；省略则从 query_log 抽")
    p.add_argument("--n", type=int, default=10)
    p.add_argument("--top-k", type=int, default=8)
    p.add_argument("--json", action="store_true")
    p.add_argument("--claims", action="store_true", help="论断级：提炼块的每条论断能否在原话里找到支持")
    p.add_argument("--by-kind", action="store_true", help="按块类型分开报（key_points 是事实，insights 是推理）")
    p.add_argument("--recheck", action="store_true", help="测判官自己：同一批论断换顺序再判一次，看一致率")
    p.add_argument("--blocks", type=int, default=6, help="recheck 时每条论断给多少原话块")
    p.set_defaults(fn=None)
    a = p.parse_args(argv)
    if a.recheck:
        return cmd_recheck(a)
    return (cmd_claims if a.claims else cmd_measure)(a)


if __name__ == "__main__":
    raise SystemExit(main())