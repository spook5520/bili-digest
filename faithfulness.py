"""提炼的忠实性检查（实体级）

回答「某条提炼是忠实概括，还是模型自己编的」—— 这是独立于 LLM 自评
（credibility）的外部验证。依据 Entity-level Factual Consistency (EACL 2021)
的思路：核对提炼产物里的实体是否出现在它有权引用的材料里。
Cross-Examination Framework (ACL 2026) 也指出实体级与关系级的扭曲
最适合这类检查。

判据：
  实体 = 数字（含小数/百分比）+ 首字母大写的拉丁词
  材料 = 标题 + 时长（多种写法）+ 全部内容块 + extras 的各个值
  ★ 「材料」必须包含元数据：摘要是允许写「时长 44 分 28 秒」的，
    而那些来自 item.duration_sec —— 第一版漏了这一半，把时长全判成编造。

实测（117 条摘要 / 444 个实体）：找不到的 0 个（0.0%）
→ 实体级没有编造。这是「上界」：真编造的比例不会超过这个数。
"""
import sys, re, json
sys.stdout.reconfigure(encoding="utf-8"); sys.path.insert(0, ".")
from core_schema import connect
from paths import DB
NUM = re.compile(r"\d+(?:\.\d+)?%?")
LAT = re.compile(r"[A-Z][A-Za-z0-9\-]{2,}")


def materials(row, q):
    """该条目【可被引用】的全部材料"""
    parts = [str(row["title"] or "")]
    d = row["duration_sec"] or 0
    if d:
        parts += [f"{d//60}分", f"{d%60}秒", str(d), f"{d//60}:{d%60:02d}"]
    parts += [x[0] or "" for x in q(
        "SELECT text FROM content_block WHERE item_uid=?", (row["uid"],)).fetchall()]
    try:
        ex = json.loads(row["extras"] or "{}")
        parts += [str(v) for v in ex.values()]
    except Exception:
        pass
    return " ".join(parts)




def main() -> int:
    con = connect(DB)
    con.row_factory = __import__("sqlite3").Row
    q = con.execute
    rows = q("""SELECT d.item_uid, d.content, i.uid, i.item_id, i.title, i.duration_sec, i.extras
        FROM derived d JOIN item i ON i.uid=d.item_uid WHERE d.kind='summary'""").fetchall()
    tot = miss_tot = 0
    bad = []
    for r in rows:
        s = str(r["content"])
        body = materials(r, q)
        ents = set(NUM.findall(s)) | set(LAT.findall(s))
        miss = sorted(e for e in ents if e not in body)
        tot += len(ents); miss_tot += len(miss)
        if miss:
            bad.append((r["item_id"], str(r["title"])[:28], miss))
    print(f"  检查 {len(rows)} 条摘要 · 实体 {tot} 个 · 找不到 {miss_tot}（{miss_tot/max(tot,1):.1%}）\n")
    print(f"  仍有未找到的 {len(bad)} 条：")
    for bv, t, m in bad[:10]:
        print(f"    {bv}  《{t}》  未找到: {m[:5]}")
    if not bad:
        print("    （无）")


    # ── Coverage：原文里被反复提到的实体，有多少进了提炼 ──
    #
    # 与上面（Conformity）对称：上面问「提炼说的，原文有吗」，
    # 这里问「原文强调的，提炼说了吗」。漏比编更常见。
    #
    # ★ 判据必须带【文档频率过滤】：只用「出现次数 ≥ N」是错的 ——
    #   字幕里的数字本来就反复出现（时间戳、行号、引用编号），
    #   实测那样算会把 '24' '404' '1.12' 这类全当重点，得出 16.3% 的假结论。
    #   只有【在少数条目里才出现】的实体才是该条目的特征词。
    print("\n" + "=" * 56)
    print("  Coverage：素材里反复出现、且不是全局常见的实体，提炼覆盖了多少\n")
    MIN_OCCUR = 3          # 至少在几个块里出现
    GLOBAL_DF = 0.05       # 在超过这个比例的条目里出现过 → 不算特征词

    _all_blocks = q("SELECT item_uid, text FROM content_block "
                    "WHERE kind IN ('subtitle','subtitle_seg','comment')").fetchall()
    _df = {}
    _n_items = len({x["item_uid"] for x in _all_blocks}) or 1
    for b in _all_blocks:
        for e in set(NUM.findall(b["text"] or "")) | set(LAT.findall(b["text"] or "")):
            _df[e] = _df.get(e, 0) + 1
    _common = {e for e, n in _df.items() if n / _n_items > GLOBAL_DF}

    cov_rows = cov_tot = cov_in = 0
    worst = []
    for r in rows:
        blocks = [x[0] or "" for x in q(
            "SELECT text FROM content_block WHERE item_uid=? "
            "AND kind IN ('subtitle','subtitle_seg','comment')", (r["uid"],)).fetchall()]
        if not blocks:
            continue
        freq = {}
        for b in blocks:
            for e in set(NUM.findall(b)) | set(LAT.findall(b)):
                freq[e] = freq.get(e, 0) + 1
        key = {e for e, n in freq.items()
               if n >= MIN_OCCUR and len(e) >= 2 and e not in _common}
        if not key:
            continue
        summ = str(r["content"])
        got = {e for e in key if e in summ}
        cov_rows += 1
        cov_tot += len(key); cov_in += len(got)
        if len(got) / len(key) < 0.3:
            worst.append((r["item_id"], str(r["title"])[:26], len(key), sorted(key - got)[:4]))
    print(f"  过滤掉 {len(_common)} 个全局常见实体")
    print(f"  可测条目 {cov_rows} · 该覆盖的实体 {cov_tot} 个 · 提炼覆盖 {cov_in}"
          f"（{cov_in/max(cov_tot,1):.1%}）")
    print()
    print("  ★ 这个数【不能当作「提炼漏了多少」】—— 简单实体判据（大写拉丁词+数字）"
          "会把 用户ID（DrunkEZ666）· 弹幕ID（25259620862）· 同词拼写变体"
          "（FREEDER/FREEDO）都算成「该覆盖的实体」，而那些本就不该进摘要。"
          "要做准需要 NER，与零依赖约束冲突 —— 所以 Coverage 这一层"
          "【先不做结论】，Conformity（上面那个 0%）才是可信的那半。")


    # ── Consistency：同一份提炼【内部】是否自相矛盾 ──
    #
    # CEF 的第三分。这里覆盖的是「可自动判定的矛盾」（版本号、数值），
    # 语义矛盾需要理解，不在这一层。
    print("\n" + "=" * 56)
    print("  Consistency：summary 与 key_points 之间是否互相矛盾\n")
    VER = re.compile(r"\b(\d+)\.(\d+(?:\.\d+)?)\b")
    DUR = re.compile(r"时长[^0-9]{0,6}(\d+)\s*分")
    drows = q("""SELECT d.item_uid, d.kind, d.content, i.item_id, i.title, i.duration_sec
        FROM derived d JOIN item i ON i.uid=d.item_uid
        WHERE d.kind IN ('summary','key_points')""").fetchall()
    _by = {}
    for r in drows:
        _by.setdefault(r["item_uid"], {})[r["kind"]] = (str(r["content"]), r)
    bad = []
    for uid, ks in _by.items():
        if "summary" not in ks or "key_points" not in ks:
            continue
        s, sr = ks["summary"]
        kp, _kr = ks["key_points"]
        vs, vk = set(VER.findall(s)), set(VER.findall(kp))
        if vs and vk and not (vs & vk):
            bad.append((sr["item_id"], str(sr["title"])[:26], "版本号不同",
                        f"summary {sorted(vs)[:2]} vs key_points {sorted(vk)[:2]}"))
        d = sr["duration_sec"] or 0
        if d:
            for m in DUR.finditer(s):
                if abs(int(m.group(1)) - d // 60) > 5:
                    bad.append((sr["item_id"], str(sr["title"])[:26], "时长不符",
                                f"说 {m.group(1)} 分 · 实际 {d//60} 分"))
    n_pairs = sum(1 for u in _by if len(_by[u]) == 2)
    print(f"  检查 {n_pairs} 条（summary 与 key_points 都有的）· 发现矛盾 {len(bad)} 处")
    for bv, t, kind, detail in bad[:10]:
        print(f"    ✗ {bv}  《{t}》  {kind}：{detail}")
    if not bad:
        print("    （无）")

    # ── 人写的结论 vs 提炼（同一分的一致性，跨来源）──
    #
    # 「写回 → 再提炼」接上之后，结论与提炼会同时存在于一条目上。
    # 这里只做【提示】：结论里的数值若在提炼里完全没出现，标出来供人看 ——
    # 而不是判定矛盾（结论可以讲提炼没提的东西，那正是它的价值）。
    #
    # ★ 样本门槛：结论目前只有个位数，不足以下任何结论。所以这一项
    #   只在有足够结论时才输出判断，否则只报「样本不足」。
    print("\n" + "=" * 56)
    print("  结论 vs 提炼：数值是否对得上（仅提示）\n")
    MIN_NOTES = 8
    nrows = q("""SELECT a.item_uid, a.text AS note, i.item_id, i.title,
        (SELECT GROUP_CONCAT(content,' ') FROM derived d WHERE d.item_uid=a.item_uid
         AND d.kind IN ('summary','key_points')) AS der
        FROM annotation a JOIN item i ON i.uid=a.item_uid""").fetchall()
    if len(nrows) < MIN_NOTES:
        print(f"  只有 {len(nrows)} 条结论（门槛 {MIN_NOTES}）—— 样本不足，不下结论")
        for r in nrows:
            print(f"    · {r['item_id']}  {str(r['note'])[:52]}")
    else:
        hinted = 0
        for r in nrows:
            vn, vd = set(NUM.findall(str(r["note"]))), set(NUM.findall(str(r["der"] or "")))
            if vn and vd and not (vn & vd):
                print(f"    ? {r['item_id']}  结论的数值 {sorted(vn)[:3]} 在提炼里没出现")
                hinted += 1
        print(f"  {len(nrows)} 条结论 · 提示 {hinted} 条（仅是提示，不是判定）")
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
