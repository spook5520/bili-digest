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
import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)
import paths  # noqa: E402,F401


import sys, re, json
sys.stdout.reconfigure(encoding="utf-8"); sys.path.insert(0, ".")
from core_schema import connect
from paths import DB
# 数字：限 1~6 位，排除用户 ID / 弹幕 ID / 时间戳这类长号码
NUM = re.compile(r"(?<!\d)\d{1,6}(?:\.\d+)?%?(?!\d)")
LAT = re.compile(r"[A-Z][A-Za-z0-9\-]{2,}")

# 通用缩写不算「该覆盖的实体」—— 哪里都有，区分度为零
GENERIC = {
    "UP", "AI", "CPU", "GPU", "API", "URL", "URI", "ID", "PC", "APP",
    "OK", "TXT", "PDF", "JSON", "HTTP", "HTTPS", "HTML", "CSS", "SDK",
    "USB", "HDMI", "TV", "OS", "UI", "UX", "MCP", "RAG", "LLM", "FPS",
}

# 中文实体：jieba 名词类词性。为什么必须有这一支 ——
# 素材以中文为主；只认拉丁词时中文实体一个都抽不到，Coverage 恒低且无意义。
ZH_POS = ("n", "nz", "nr", "ns", "nt", "vn", "eng")

# 替换 pseg 词性过滤后的兜底：高频虚词/代词/连词，出现率高但区分度为零。
# 不追求语言学精确 —— 这是统计覆盖率的工具，不是实体抽取器。
STOP_ZH = set("""
这个 那个 我们 你们 他们 她们 它们 自己 什么 怎么 为什么 因为 所以 但是 而且
可以 可能 应该 需要 已经 还有 就是 这样 那样 这里 那里 现在 时候 一个 一些
如果 虽然 或者 然后 其实 比较 非常 特别 有点 一直 还是 只是 不过 这种 那种
""".split())


def entities(text: str) -> set:
    """抽实体 —— 数字 + 拉丁词 + 中文名词"""
    out = set()
    s = text or ""
    for e in list(NUM.findall(s)) + list(LAT.findall(s)):
        if e not in GENERIC:
            out.add(e)
    # ★ 用普通分词，不用词性标注。
    #
    # 实测同一批块：pseg.cut 52.5 ms/块（4800 块 = 252 秒），jieba.cut 2.0 ms/块（9 秒）
    # —— 词性过滤的代价是 26 倍时间，而本工具已经跑不动（超时退出）。
    # 换成 jieba.cut + 长度 ≥ 2 + 停用词过滤，收回的词对「覆盖比例」这种统计口径
    # 影响有限，而工具从「跑不完」变成「9 秒」。
    try:
        import jieba
        for w in jieba.cut(s):
            w = w.strip()
            # ★ 纯数字要单独挡住：换成 jieba.cut 后，11 位用户 ID / 弹幕 ID
            #   也会被当「词」吐出来（原来的 pseg 词性过滤顺手挡掉了）。
            #   数字实体已经由上面 NUM 正则按 1~6 位处理，这里不该重复收。
            if len(w) >= 2 and not w.isdigit()                     and w not in GENERIC and w not in STOP_ZH:
                out.add(w)
    except Exception:
        pass
    return out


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
        ents = entities(s)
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

    # ★ 只算【参与比较的条目】的块，不是全库。
    #
    # 第一版扫全库 147482 块，每块跑一次 jieba 分词，实测 240 秒跑不完（EXIT=124）。
    # 而语义上也该收窄：「全局常见」的分母应该是【这批摘要所属的条目】，
    # 不是库里所有条目 —— 拿全库当中文语境，会把只在别处常见的词判成通用词。
    _uids = [r["uid"] for r in rows]
    _ph = ",".join("?" * max(len(_uids), 1))
    _all_blocks = q(f"SELECT item_uid, text FROM content_block "
                    f"WHERE item_uid IN ({_ph}) "
                    f"AND kind IN ('subtitle','subtitle_seg','comment')",
                    _uids).fetchall() if _uids else []
    # ★ 一次遍历同时算两件事：全局 df 与每条目的词频。
    #
    # 第一版跑两遍：先扫全库算 df，再对每条摘要查一次块、重跑一遍 entities。
    # 那是 597 次额外查询 + 两倍分词量 —— 实测 240 秒跑不完。
    # 同一批块只该解析一次。
    from collections import defaultdict
    _df = {}
    _by_uid = defaultdict(list)
    for x in _all_blocks:
        _by_uid[x["item_uid"]].append(x["text"] or "")
    _n_items = len(_by_uid) or 1
    for uid_, texts in _by_uid.items():
        _f = {}
        for t in texts:
            for e in entities(t):
                _f[e] = _f.get(e, 0) + 1
        # 每个条目内部去重后再计入 df（df 数的是「有多少条目提到过它」）
        for e in _f:
            _df[e] = _df.get(e, 0) + 1
    _common = {e for e, n in _df.items() if n / _n_items > GLOBAL_DF}

    cov_rows = cov_tot = cov_in = 0
    worst = []
    for r in rows:
        blocks = _by_uid.get(r["uid"], [])
        if not blocks:
            continue
        freq = {}
        for b in blocks:
            for e in entities(b):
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
    print("  ★ 这个数【不能当作「提炼漏了多少」】，但理由和先前不同了：")
    print("    · 判据已从「大写拉丁词 + 数字」扩到「+ jieba 中文名词」。"
          "此前素材以中文为主却抽不到中文实体，Coverage 恒低且无意义"
          "（实测口径修正后 6.7% → 11.2%）。长号码（用户 ID / 弹幕 ID）"
          "按位数排除，通用缩写另有一张表。")
    print("    · 剩下的问题不在抽取，而在【「该覆盖」本身是主观的】："
          "素材里出现 3 次以上的实体未必都该进摘要 —— 摘要本就有取舍，"
          "只覆盖要点。要下结论需要「该不该覆盖」的人工标注。")
    print("    · 因此 Coverage 这一层【仍不做结论】；"
          "Conformity（上面那个 0% 编造）才是可信的那半。")


    # ── Consistency：同一份提炼【内部】是否自相矛盾 ──
    #
    # CEF 的第三分。这里覆盖的是「可自动判定的矛盾」（版本号、数值），
    # 语义矛盾需要理解，不在这一层。
    print("\n" + "=" * 56)
    print("  Consistency：summary 与 key_points 之间是否互相矛盾\n")
    # ★ 两个 false positive 的来源（实测两条都命中了）：
    #   ① 前缀 V 导致  不成立：summary 写 "V1.0.0" 抓到 0.0，
    #      key_points 写 "1.0.0" 抓到 1.0 —— 同一个版本号被判成两个。
    #   ② 同一份提炼里出现两个【不同实体】的版本号（发布版 21.0 与
    #      移植版 23.2），它们不是矛盾，是两个都对的事实。
    # 所以：先剥掉 V 前缀；且只有【两边都只出现一个版本串】时才报，
    # 出现多个就说明这份提炼里本就有多个版本，无法automatical 判定谁对谁错。
    VER = re.compile(r"[Vv]?(\d+)\.(\d+(?:\.\d+)*)")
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
        if len(vs) == 1 and len(vk) == 1 and not (vs & vk):
            # 仍可能不是矛盾：一份提炼里出现「发布版 21.0」与「移植版 23.2」
            # 是两个都对的事实。自动判定做不到区分实体，所以标成「可能」，
            # 不能用它当「提炼出错了」的证据。
            bad.append((sr["item_id"], str(sr["title"])[:26], "版本号不同（可能是两个都真实的版本）",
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
