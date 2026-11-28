"""用 LLM 打相关性标签来评估检索 —— 补上「能分辨的评估」这个前置条件

为什么需要（上一轮的结论）
    要调短惩罚阈值或弹幕权重，先得有能分辨好坏的评估。而现有三条路都不够：
      标题档   R@1 = 100%（饱和，试了 SHORT_CHARS=5/8/20/1000 全在 98.8~100%）
      主题词档 72%（样本小且是派生词，与原文有语义鸿沟）
      pick    3 条（太少）
    → 于是「该不该改那两个数」根本无法验证。

学界的做法（LLMs Can Patch Up Missing Relevance Judgments, 2024）
    IR 评估的传统困境是「holes」—— 未判断的文档，惯例当作不相关，这有偏。
    该文用 LLM 补这些洞，4 级判据（0 无关 / 1 相关但不答 / 2 有部分答案 /
    3 专门回答），在「只保留 10% 判断」的极端情况仍达 Kendall τ 0.86~0.93，
    比「当不相关」高 25~30%。

    它同时警告一件事：**池的构成决定谁得分高** ——
    如果池只由 BM25 的结果构成，BM25 系统的分数就会虚高。
    所以本实现【多路入池】（向量路 + FTS 路 + 当前参数 + 待测参数），
    而不是只拿一个系统的结果去判。

本实现的分工
    ① 查询集：从条目生成（标题 / 主题词 / 摘要片段），三档难度
    ② 池：多路取结果求并集（避免 pooling 偏差）
    ③ 判定：LLM 批量打 0~3 分（一次调用判一批，控成本）
    ④ 指标：nDCG@k（用 4 级增益）+ R@1
    ⑤ 对比：同一查询集跑两组参数，报差值 —— 这才是「能分辨」的意思

注意
    这是【离线评估工具】，不进检索主链路。它本身也要花 LLM 调用，
    所以结果要缓存（同一 query-passage 对不重复判）。

可靠性的依据与边界（Upadhyay et al., arXiv 2405.04727 的实测）
    那篇的结论：在「只保留 10% 人工判断」的极端情况下，LLM 补洞后与完整
    人工判断的 Kendall τ 达 0.92（GPT-3.5）/ 0.86（Vicuña-7B），
    而把未判文档简单当「不相关」只有 0.51~0.72 —— 差 25~30%。
    两个附带的经验：零样本与少样本效果相当，但零样本【方差大】
    （有些轮次掉到 0.8 以下）；以及「池的构成决定谁得分高」，
    所以必须多路入池（本实现的 ② 就是这个）。

    ★ 边界：那些数字来自 TREC DL 的【英文】数据。本项目的语料是中文，
      所以 τ 的量级【不能直接照搬】。可以用的是它的方向性结论 ——
      「LLM 判分比当作不相关可靠得多」，而具体到这个语料上有多可靠，
      没有本地验证过。因此本工具给出的两组参数【相对差值】比绝对分数可信：
      同一套判分标准下比较 A 与 B，判分偏差会在两边同时出现。
"""
import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


import json
import os
import sys
import hashlib
import time
from pathlib import Path


CACHE = Path(__file__).parent / ".cache" / "judge_cache.json"


def _cache_load() -> dict:
    try:
        return json.loads(CACHE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _cache_save(d: dict) -> None:
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    CACHE.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")


PROMPT = """你是相关性评判员。判断每个候选片段与查询的相关程度，用 0-3 打分：

0 = 与查询无关
1 = 与查询相关，但没有回答查询
2 = 对查询有一些答案，但不够清楚或被无关信息掩盖
3 = 专门针对查询，包含确切答案

查询：{q}

候选：
{cands}

只输出 JSON，格式：{{"labels": [分数1, 分数2, ...]}}
labels 的长度必须等于候选数量（{n}）。评分要严格区分：不要因为「提到了同一个词」
就给 3 —— 3 要求该片段本身【回答了】查询。"""


def _ckey(q: str, text: str) -> str:
    """判定缓存的键：查询 + 【块文本】（不是块 id）

    为什么必须含文本 —— 这是「测量陷阱」在缓存上的形态：
      旧实现用 md5(q|block_id)，于是改了块内容之后，block_id 不变、键不变，
      缓存会命中【针对旧文本】的判定，而且悄无声息。做分块类消融时
      （改切分参数、给块加前缀）就会拿到一套失真的分数。
      依据：Structure-Aware Semantic Chunking with Title-Chain Prefixes
      (arXiv 2608.00824) —— 它在同池 prefix on/off 消融中观测到双标注者
      kappa 从 0.45 崩到 0.04：抽掉块自带的上下文，就抽掉了判相关的依据。

    代价：换键会让已有缓存全部失配（旧键不可逆，取不回 block_id，无法迁移），
    下次评估要重判一遍。正确性优先于这点成本。
    """
    return hashlib.md5(f"{q}|{text}".encode()).hexdigest()


def judge_batch(q: str, texts: list) -> list:
    """一次调用判一批，返回与 texts 等长的分数列表"""
    from bili_digest.distill.extract import call_llm
    lines = []
    for i, t in enumerate(texts, 1):
        t2 = " ".join((t or "").split())[:300]
        lines.append(f"{i}. {t2}")
    p = PROMPT.format(q=q, cands="\n".join(lines), n=len(texts))
    try:
        raw = call_llm(p, timeout=180)
        v = json.loads(raw)
        labels = v.get("labels") or []
        labels = [int(x) if str(x).lstrip("-").isdigit() else 0 for x in labels]
        if len(labels) != len(texts):
            labels = (labels + [0] * len(texts))[:len(texts)]
        return labels
    except Exception as e:
        print(f"    [!] 判定失败：{type(e).__name__}: {str(e)[:50]}")
        return [None] * len(texts)


def ndcg(gains: list, k: int = 10) -> float:
    """4 级增益的 nDCG@k（标准式，2^g - 1）"""
    import math
    g = gains[:k]
    dcg = sum((2 ** x - 1) / math.log2(i + 2) for i, x in enumerate(g) if x)
    ideal = sorted((x for x in gains if x), reverse=True)[:k]
    idcg = sum((2 ** x - 1) / math.log2(i + 2) for i, x in enumerate(ideal))
    return dcg / idcg if idcg else 0.0


# ── 自进化：可分析的负样本 ──
#
# judge_cache 的键是 md5(q+text)，只有 32 位十六进制 —— 它能用于「同一个 (q,text)
# 会不会再出现」的去重判断，但没法回答「0 分的块长什么样」（哪个 kind、多长、
# 什么来源）。而 11766 条判定里 58.6% 是 0 分，这批负样本一直躺着没用。
#
# 这里单独落一份带原文与元数据的 jsonl，供 quality/flywheel 挖失败模式。
# 依据 Adaptive Data Flywheel（NVIDIA, EACL 2026）：负样本是资产，不是垃圾 ——
# 他们靠 3 个月 495 个负样本定位出 routing 与 query-rephrasal 两类失败模式，
# 针对性改进后把 70B 模型换成 8B 仍达 96% 准确率。
FLYWHEEL = Path(".cache/flywheel.jsonl")


def _now_sec() -> int:
    """时间戳统一走 core_schema.now_sec（项目有一条架构护栏禁止直接 time.time()）
    """
    from bili_digest.schema.core_schema import now_sec
    return now_sec()


def _flywheel_log(rows: list) -> None:
    """把判定连原文与元数据落一行（追加写；失败不影响评估主流程）"""
    if not rows:
        return
    try:
        FLYWHEEL.parent.mkdir(parents=True, exist_ok=True)
        with FLYWHEEL.open("a", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + chr(10))
    except OSError:
        pass


def context_precision(gains: list, k: int = 10, rel: int = 2) -> float:
    """RAGAS 的 context precision@k —— **块级**指标

    为什么需要它（本项目此前的评估测不出块级改动）：
      nDCG 与 R@10 都只看「正确答案这个条目在不在结果里」，而同一条目有多种块
      （字幕段 / 摘要 / 评论 / 弹幕），块级排序怎么变，指标都不动 —— 实测过：
      改 kinds 三档 R@10 一点不变。于是「评论该不该排前面」这类问题无法回答。

      context precision 判的是**块**：相关的块有没有被排到无关的前面。

    公式（docs.ragas.io，Context Precision）：
      CP@K = Σ_{k=1..K} (Precision@k × v_k) / 总相关项数
      Precision@k = 前 k 项里相关的个数 / k
      v_k ∈ {0,1} 表示第 k 位是否相关

    rel=2 的由来：判定是 0-3 四档（0 无关 / 1 相关但不答 / 2 有部分答案 /
    3 专门回答）。「有部分答案及以上」算相关，与 RAGAS 默认同口径。
    """
    g = gains[:k]
    total_rel = sum(1 for x in g if x is not None and x >= rel)
    if total_rel == 0:
        return 0.0
    acc, tp = 0.0, 0
    for i, x in enumerate(g):
        if x is not None and x >= rel:
            tp += 1
            acc += tp / (i + 1)
    return acc / total_rel


def cp_by_item(pool: list, gains: list, k: int = 10, rel: int = 2) -> tuple:
    """按【条目】聚合后的 CP + 覆盖条目数 —— 测「覆盖面」

    为什么需要它（2026-11-04）：

      现有的 `context_precision` 是**块级**指标。而「subtitle 出池」这类改动
      改的是【粒度】，块级 CP 会涨 —— 但涨的原因可能是两回事：
        ① 真的换到了更好的表示（段比句有上下文）
        ② 或者只是「同一段的不同切法不再互相挤占名额」
      单看块级 CP 分不清。所以补这一个：**先在条目维度去重，再算 CP**。

      两个一起看才有信息量：
        CP(块)  涨 + CP(条目) 也涨  -> 真的变好了
        CP(块)  涨 + CP(条目) 掉    -> 靠牺牲覆盖面换来的（10 个名额塞满同一段）

    返回 (cp_item, n_items)：n_items 是 top-k 里覆盖了几个不同条目。
    """
    seen, g_item = set(), []
    for (row, g) in zip(pool[:k], gains[:k]):
        uid = row[2] if isinstance(row, (tuple, list)) and len(row) > 2 else row
        if uid in seen:
            continue
        seen.add(uid)
        g_item.append(g)
    n = len(g_item)
    if n == 0:
        return 0.0, 0
    total_rel = sum(1 for x in g_item if x is not None and x >= rel)
    if total_rel == 0:
        return 0.0, n
    acc, tp = 0.0, 0
    for i, x in enumerate(g_item):
        if x is not None and x >= rel:
            tp += 1
            acc += tp / (i + 1)
    return acc / total_rel, n

# natural 档的查询集 —— 人工写的，来自这一夜实际排查时真问过的那些问题。
# 形状：短（4~14 字）· 含一个专有名词 · 带疑问或目的。
# 不改它们：这一档的价值就是「不受语料、LLM、模板影响」。
_NATURAL_QUERIES = (
    "Frida 怎么安装",
    "CIDR 是什么",
    "WASM 为什么比 JS 快",
    "光刻机光源原理",
    "安卓逆向 hook 怎么实现",
    "卡塔兰数",
    "哪个视频讲了光刻机",
    "怎么学逆向",
    "Frida 和 Xposed 差别",
    "RAG 增量更新怎么做",
    "系统学 Java 该看哪套课",
    "计算机网络 考研速通",
    "USB HID 协议怎么从零实现",
    "BIOS 怎么改默认设置",
    "群晖 内网穿透",
    "显卡花屏怎么修",
    "弹幕文化 起源",
    "开源许可证 怎么选",
    "Docker 和虚拟机 区别",
    "音游 判定延迟 怎么调",
)


def build_queries(con, kind: str = "title", limit: int = 40,
                  per_item: int = 1) -> list:
    """造查询集：四档难度

    档           query 来源                                    天花板
    title       条目标题                                     R@1 100%（饱和）
    topic       derived.topics 前 3 个主题词拼接              0.83（但不自然）
    fragment    subtitle_seg 中段的 18~80 字切片              0.94（字面重合）
    natural     人工写的真实问句（20 条）                     待测
    """
    out = []
    if kind == "natural":
        # ── natural 档：人会怎么问 ──
        #
        # 为什么需要（2026-11-04 评测集审计后）：
        #   fragment 的 query 是「原文切片」-> 与源块共享字面 -> 天花板 0.94，分辨不出改进
        #   topic    的 query 是「derived.topics 前 3 个主题词拼接」
        #            -> 「显卡维修 硬件故障诊断 跨境物流」不是任何人会输入的查询
        #   **两档都不是「真实查询」的好代理。**
        #
        # 而这一档的查询是【人工写的】，来自实际排查时真问过的那些问题。
        # 共同形状：短（4~14 字）· 含一个专有名词 · 带疑问或目的。
        # 硬编码不是缺点 —— 反而是它唯一的优点：不受语料、LLM、模板影响。
        #
        # gold 仍由 LLM 判（复用同一套四档 prompt 与缓存），所以换档不用重标。
        # 返回的 uid 是占位串 —— run() 里没用到它（只用了 q）。
        for q in _NATURAL_QUERIES[:limit]:
            out.append(("natural", q))
    elif kind == "title":
        # kind 必须含 subtitle_seg：切分之后细块（subtitle）只留作时间定位，
        # 检索用的是段落块。此前只查 'subtitle'，于是查询集只覆盖 20 个条目
        # （而 subtitle_seg 覆盖 148 个）—— 查询数上不去、n=20 卡住分辨率的
        # 真正原因在这里，不在样本量本身。
        for r in con.execute("""SELECT i.uid, i.title FROM item i
                                WHERE EXISTS(SELECT 1 FROM content_block cb
                                             WHERE cb.item_uid=i.uid
                                             AND cb.kind IN
                                                 ('subtitle','subtitle_seg'))"""):
            t = (r["title"] or "").strip()
            if len(t) > 10:
                out.append((r["uid"], t[:36]))
    elif kind == "topic":
        for r in con.execute("""SELECT d.item_uid uid, d.content FROM derived d
                                WHERE d.kind='topics'"""):
            try:
                v = json.loads(r["content"])
            except Exception:
                continue
            if isinstance(v, list):
                ws = [x if isinstance(x, str) else (x.get("term") or "") for x in v]
                ws = [w for w in ws if w and len(w) >= 2]
                if len(ws) >= 3:
                    out.append((r["uid"], " ".join(ws[:3])))
    elif kind == "fragment":
        # 片段档：从条目内容里截一段当查询，期望命中该条目。
        #
        # 为什么要这一档（这是实测逼出来的）：标题档 R@1 = 100%（饱和），
        # 主题词档的查词是 LLM 的抽象概括、与原文有语义鸿沟 —— 两者都不像
        # 用户的真实处境。而 tip-of-the-tongue 研究给出的答案是「部分激活」：
        # 想不起来时人持有的是【部分线索】。实测也印证了 ——
        # 用完整标题（哪怕记错同音字/形近字）都能排第 1（向量检索兜住了），
        # 但改成「只给内容片段」，排名就出现波动（1 1 1 3 1 9 2 2）。
        # 所以片段档才是能分辨的那一档。
        #
        # 取【中段】而不是开头：开头常是「这是一期…」「大家好」这类套话，
        # 与条目的独特性无关，会让每个片段都命中一堆条目。
        # ★ 每条目取几段（per_item）：默认 1 = 原有的「中段一条」，
        #   放大它就是【同档扩充】—— 不编造、不换难度，只是把同一条目里
        #   别的段也当查询。可行性由设计效应决定：实测 ICC=0.004（见
        #   docs-查询集扩充.md），即同条目查询的 ΔCP 几乎不相关，
        #   名义 n 可以当有效 n 用。
        for r in con.execute("""SELECT i.uid, i.item_id FROM item i
                                WHERE EXISTS(SELECT 1 FROM content_block cb
                                             WHERE cb.item_uid=i.uid
                                             AND cb.kind='subtitle_seg')"""):
            seg = con.execute("""SELECT text FROM content_block
                                 WHERE item_uid=? AND kind='subtitle_seg'
                                 ORDER BY offset_sec LIMIT 40""", (r["uid"],)).fetchall()
            if len(seg) < 4:
                continue
            # ★ 从中间那一【段】里再截一小节 —— 第一版直接拿整段当查询，
            #   37 条里只有 1 条通过（段中位 429 字，而我限制 20~120）。
            #   第二版按标点切句，结果 0 条通过 —— 因为 subtitle_seg 的 text
            #   是【空格分隔的字幕词】（「因为书籍没有精美画面 但我依然坚持…」），
            #   本来就几乎没有句读标点，整段被当成一句。
            #   改成按空格把词组装到目标长度：这才是「用户记得的那一小段」的粒度。
            picks = [len(seg) // 2] if per_item <= 1 else [
                min(len(seg) - 1, int((i + 1) * len(seg) / (per_item + 1)))
                for i in range(per_item)]
            for si in picks:
                mid_seg = " ".join((seg[si]["text"] or "").split())
                toks = mid_seg.split(" ")
                piece = ""
                for t in toks:
                    if len(piece) + len(t) + 1 > 80:
                        break
                    piece = (piece + " " + t).strip()
                if 18 <= len(piece) <= 80:
                    out.append((r["uid"], piece))
    elif kind == "fragment_derived":
        # 派生片段档：源是 seg_summary（对原文的概括），不是原文本身。
        #
        # ★ 为什么单独一档而不并进 fragment：
        #   fragment 的硬约束是「查询必须是语料原文」（见
        #   test_expansion_is_a_literal_slice_of_the_corpus）。seg_summary 是提炼的，
        #   并进去就破坏那条约束。分档，各守各的边界。
        #
        # ★ 为什么需要它（实测 2026-11-02）：
        #   fragment 档当前只出 1 条 —— 全库只有 4 个真实条目有 subtitle_seg
        #   （70/37/22/8 段，另有 1 条金丝雀探针），要求「段数≥4 且拼 18~80 字」
        #   之后只剩 1 条通过；title 档同理只有 5 条。
        #   **也就是说 fragment/title 两档上的 R@10、CP@10 是在 1~5 条上算的。**
        #   而 seg_summary 有 196 个条目、实测 194 条能拼出 18~80 字，
        #   是这个库唯一能把「片段难度」的样本量做到 ~200 的来源。
        import re as _re
        for r in con.execute("""SELECT item_uid, text FROM content_block
                                WHERE kind='seg_summary'"""):
            parts = [p.strip() for p in _re.split(r"第\d+段：", r["text"] or "")
                     if p.strip()]
            if not parts:
                continue
            src = parts[1] if len(parts) > 1 else parts[0]
            acc = ""
            for t in " ".join(src.split()).split(" "):
                if len(acc) + len(t) + 1 > 78:
                    break
                acc = (acc + " " + t).strip()
            if 18 <= len(acc) <= 80:
                out.append((r["item_uid"], acc))
    return out[:limit]


_POOL_CACHE: dict = {}


def _retrieve(con, vi, q: str, k: int, **kw):
    """统一检索入口：默认走 hybrid，KSR_POOLS=1 时走分池（federated + RRF）。

    为什么放这一层而不是改 hybrid：评测要能【同一份 gold、同一个 k、只换检索路】
    做对照。而 hybrid 是生产路径，不该为了评测塞开关进去。

    字段归一：PoolIndex 返回 {block_id, pool, rank, score}，
    而评测只用 h.get("id") or h.get("block_id")，再补 text / item_uid 即可。
    """
    import os as _os
    if not _os.environ.get("KB_USE_POOLS"):
        from bili_digest.retrieve import rag_core as _rc
        return _rc.hybrid(con, vi, q, top_k=k, **kw)
    import numpy as _np
    from bili_digest.retrieve import rag_core as _rc
    from bili_digest.retrieve.pools import PoolIndex
    key = id(vi)
    pi = _POOL_CACHE.get(key)
    if pi is None:
        pi = PoolIndex(con, vi)
        _POOL_CACHE[key] = pi
    model = _rc.deps()["model"]
    qv = _np.array(list(model.query_embed([q]))[0], dtype=_np.float32)
    # 每池贡献 k//2 条（不少于 3）—— 五路各取一点，融合后按 k 截断。
    # 取 k 而不是更大会让 reaction 一路独大（它自己有 21 万条候选）。
    # per_pool 从 k//2 提到 3k —— 第一版每池只出 5 条（k=10 时），
    # 而单池 candidate_k=128 能覆盖 10 倍以上的宽度。分池若每池只出 5 条，
    # 「某池第 6~10 名（可能正是对的）」就被丢掉了。
    hits = pi.search(q, qv, per_pool=max(10, k * 3))
    out = []
    for h in hits[:k]:
        row = con.execute(
            "SELECT id, kind, text, item_uid FROM content_block WHERE id=?",
            (h["block_id"],)).fetchone()
        if row:
            out.append({"id": row["id"], "block_id": row["id"], "kind": row["kind"],
                        "text": row["text"], "item_uid": row["item_uid"],
                        "score": h["score"]})
    return out


def collect_pool(con, vi, q: str, variants: list, k: int = 10) -> list:
    """多路入池：每个变体各取 top-k，求并集（避免只用一路造成的 pooling 偏差）

    返回 [(block_id, text, item_uid)]，顺序按【第一个变体】的排名 ——
    判定只看内容，不看排名（排名在算指标时才用）。
    """
    from bili_digest.retrieve import rag_core as rc
    seen, pool = set(), []
    for kw in variants:
        hits = _retrieve(con, vi, q, k, **kw)
        for h in hits:
            bid = h.get("id") or h.get("block_id")
            if bid is None or bid in seen:
                continue
            seen.add(bid)
            pool.append((bid, h.get("text") or "", h.get("item_uid")))
    return pool


def run(limit: int = 30, k: int = 10, qkind: str = "title",
        compare: bool = False, per_item: int = 1, dump: str = "") -> dict:
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB, VEC
    from bili_digest.retrieve import rag_core as rc

    con = connect(DB)
    con.row_factory = __import__("sqlite3").Row
    vi = rc.VectorIndex(str(VEC))
    cache = _cache_load()

    # 入池的多路：让池尽量覆盖「不同参数会选出的内容」——
    # 这是防 pooling 偏差的做法（论文明确警告：池的构成决定谁得分高）。
    # compare=True 时，额外把待比较的两组参数的结果也入池。
    variants = [{}, {"recency": 0.3}]
    if compare:
        variants += [{"kw_weight": 0.5}, {"kw_weight": 0.0}]

    print(f"  查询档 {qkind} · {limit} 条 · 池深 {k} · 入池路数 {len(variants)}\n")
    t0 = time.time()
    rows = []
    judged = 0
    for n, (uid, q) in enumerate(build_queries(con, qkind, limit, per_item), 1):
        pool = collect_pool(con, vi, q, variants, k)
        if not pool:
            continue
        need = []
        for bid, text, _u in pool:
            hkey = _ckey(q, text)
            if hkey not in cache:
                # 多带 bid 与 uid：判定完要落一份带原文与元数据的记录
                # （judge_cache 的键是 md5，拿不到原文，没法做失败模式分析）
                need.append((hkey, text, bid, _u))
        if need:
            labels = judge_batch(q, [t for _k, t, _b, _u in need])
            _fly = []
            for (hkey, _t, _b, _u), lab in zip(need, labels):
                if lab is not None:
                    cache[hkey] = lab
                    _fly.append({"q": q, "text": _t[:400], "score": lab,
                                 "block_id": _b, "item_uid": _u,
                                 "ts": _now_sec()})
            _flywheel_log(_fly)
            judged += len(need)
        gains = []
        for bid, text, _u in pool:
            hkey = _ckey(q, text)
            gains.append(cache.get(hkey))
        if any(g is None for g in gains):
            continue
        rows.append((uid, q, pool, gains))
        if n % 10 == 0:
            print(f"    ...{n}/{limit}  已判定 {judged} 对  缓存 {len(cache)}")

    _cache_save(cache)
    el = time.time() - t0
    print(f"\n  完成：{len(rows)} 条查询可用 · 本次新判定 {judged} 对 · {el:.0f}s\n")

    if not rows:
        print("  没有可用结果（检查 LLM key）")
        con.close()
        return {}

    import statistics

    def score_with(kw: dict, label: str):
        """用给定参数对【已有判定】重排，算 nDCG 与 context precision

        nDCG 看「条目对不对」，context precision 看「相关的块有没有被
        不相关的挡在后面」—— 后者才能测出块级改动（改 kinds 时 nDCG 不动，
        CP 会动，实测 title 档 +0.0580）。
        """
        nd, cps = [], []
        for uid, q, pool, gains in rows:
            gmap = {}
            for (bid, _t, _u), g in zip(pool, gains):
                gmap[bid] = g
            hits = _retrieve(con, vi, q, k, **kw)
            g = []
            for h in hits:
                bid = h.get("id") or h.get("block_id")
                if bid in gmap:
                    g.append(gmap[bid])
            if g:
                nd.append(ndcg(g, k))
                cps.append(context_precision(g, k))
        m = statistics.mean(nd) if nd else 0.0
        cp = statistics.mean(cps) if cps else 0.0
        print(f"    {label:<32} nDCG@{k} {m:.4f}  CP@{k} {cp:.4f}  (n={len(nd)})")
        return m

    print("═══ 结果 ═══\n")
    from collections import Counter
    dist = Counter(g for _u, _q, _p, gs in rows for g in gs)
    tot = sum(dist.values())
    nd_all = [ndcg(g, k) for _u, _q, _p, g in rows]
    cp_all = [context_precision(g, k) for _u, _q, _p, g in rows]
    # ★ 按条目聚合的 CP + 覆盖条目数（2026-11-04 加）。
    #
    #   为什么两个都要报：块级 CP 涨，可能是「换到了更好的表示」，
    #   也可能是「同一段的不同切法不再挤占名额」。
    #   只有当【覆盖条目数不降】时，前者才成立。
    _cp_item, _n_items = [], []
    for _u, _q, _p, _g in rows:
        _c, _n = cp_by_item(_p, _g, k)
        _cp_item.append(_c)
        _n_items.append(_n)
    # ── per-query 得分落盘（供配对检验算 rho）──
    #
    # 为什么需要（2026-11-04 建立，2026-11-27 两轮修正）：
    #   MDE = 2.8016 × SE，其中 2.8016 = z_{α/2}+z_β = 1.96+0.84。
    #   这里【没有第二个配置】，只有一批 query 的单次得分 —— 所以下面打印的
    #   是【单组口径的分辨率】（SE = σ/√n），语义是「把这个均值与一个
    #   固定基线比，能测出多大差异」，**不是两配置 A/B 的 MDE**。
    #   两配置 A/B 走 --compare：SE = s_d/√n，s_d = paired_sigma(a,b)。
    #   ★ 原注释写「配对 = 2.8016*sd*sqrt(1-rho)/sqrt(n)」是错的：
    #     等方差时 s_d = σ√(2(1-ρ))，那个式子等于 s_d/√2 —— 少一个 √2，
    #     MDE 偏小 41.4%（偏乐观）。两次修法都踩过：先传单组 σ（偏大），
    #     再传 s_d/√2（偏小），正确是 s_d 本身。
    #   ★ 那行还写「独立两组 = 2.8016*sd/√n」也少 √2：
    #     独立两组 SE = √(s_a²/n+s_b²/n) = σ√(2/n)，要传 σ√2 才对。
    _dump = dump
    if _dump:
        import json as _j
        per_q = [{"q": _q, "ndcg": ndcg(g, k), "cp": context_precision(g, k)}
                 for _u, _q, _p, g in rows]
        with open(_dump, "w", encoding="utf-8", newline="\n") as _f:
            _j.dump(per_q, _f, ensure_ascii=False, indent=1)
        print(f"  per-query 得分已写入 {_dump}（{len(per_q)} 条）")
    # ★ nDCG 的标准差也要报（2026-11-04 加）。
    #
    #   此前只报 CP 的 sd，于是**nDCG 的变化无法判 MDE** ——
    #   而 MDE = 2.8016·sd/√n 需要 sd 才能算。
    #   结果是「nDCG 涨了 0.068」这样的说法无法判断是真变化还是噪声。
    # ★ [2026-11-27] 变量名与文案都改准：这两个数是【单组口径分辨率】
    #   （SE=σ/√n，对固定基线），不是两配置 A/B 的 MDE。原文案
    #   「差值小于 MDE 就说测不出」会把读者误导到配对场景 —— 那要用 s_d。
    from bili_digest.tools import stats_test as st
    _nd_sd = statistics.stdev(nd_all) if len(nd_all) > 1 else 0.0
    _res_nd = st.POWER_COEF * _nd_sd / (len(nd_all) ** 0.5) if _nd_sd else 0.0
    _res_cp = (st.POWER_COEF * statistics.stdev(cp_all) / (len(cp_all) ** 0.5)
               if len(cp_all) > 1 else 0.0)
    print(f"  池内 nDCG@{k} 均值 {statistics.mean(nd_all):.4f}"
          f"  ·  CP@{k} 均值 {statistics.mean(cp_all):.4f}")
    print(f"  波动 nDCG σ={_nd_sd:.4f} · 单组分辨率={_res_nd:.4f}"
          f"  ·  CP σ={statistics.stdev(cp_all) if len(cp_all) > 1 else 0:.4f}"
          f" · 单组分辨率={_res_cp:.4f}")
    print("  ↑ 这是【单组 vs 固定基线】的口径；两配置 A/B 请用 --compare"
          "（配对 s_d），别拿这两个数当 A/B 的 MDE")
    print(f"  按条目 CP@{k} 均值 {statistics.mean(_cp_item):.4f}"
          f"  ·  平均覆盖 {statistics.mean(_n_items):.1f} 个条目（top-{k}）")
    print(f"  含「3 分（专门回答）」的查询: "
          f"{sum(1 for _u,_q,_p,g in rows if 3 in g)}/{len(rows)}")
    print(f"\n  分数分布（共 {tot} 对）:", end=" ")
    print(" · ".join(f"{s}分 {dist.get(s,0)}({dist.get(s,0)/tot*100:.0f}%)"
                     for s in (3, 2, 1, 0)))
    print()

    if compare:
        print("═══ 参数对比（同一查询集、同一套判定）═══\n")
        from bili_digest.tools import stats_test as st
        per_q = {}          # 参数标签 → 每查询的 nDCG 数组（配对的基础）

        def score_per_query(kw: dict, label: str):
            """返回该参数下每个查询的 nDCG（顺序与 rows 一致）—— 配对检验要的就是它"""
            out = []
            for uid, q, pool, gains in rows:
                gmap = {bid: g for (bid, _t, _u), g in zip(pool, gains)}
                hits = _retrieve(con, vi, q, k, **kw)
                g = []
                for h in hits:
                    bid = h.get("id") or h.get("block_id")
                    if bid in gmap:
                        g.append(gmap[bid])
                out.append(ndcg(g, k) if g else 0.0)
            per_q[label] = out
            m = statistics.mean(out) if out else 0.0
            print(f"    {label:<34} nDCG@{k} {m:.4f}  (n={len(out)})")
            return out

        a = score_per_query({}, "现状（kw_weight=0.0）")
        print()
        b = score_per_query({"kw_weight": 0.5}, "kw_weight=0.5")
        print()

        deltas = [y - x for x, y in zip(a, b)]
        # ★ [2026-11-27] 这里原来传的是 `statistics.pstdev(a)` —— 单组标准差。
        #   配对 t 用 s_d（逐查询差值的标准差）作 SE 的分子，所以 MDE 也要用 s_d：
        #     s_d = σ√(2(1-ρ))。同方差 ρ=0.93 时 s_d≈0.37σ —— 比单组 σ 小，
        #     但**不是** s_d/√2（那是旧注释少写 √2 留下的坑，会让 MDE 偏小 41.4%）。
        #   paired_sigma 返回的就是 s_d 本身，不要再除任何东西。
        sd_raw = statistics.pstdev(a) if len(a) > 1 else 0.0
        sd = st.paired_sigma(a, b)
        print("═══ 配对显著性检验（Sakai 的三件套）═══\n")
        st.report(deltas, sigma_q=sd, label_a="现状", label_b="kw=0.5")
        print()
        print("═══ 这份评估能测出多大的差异 ═══\n")
        print(f"  单组 nDCG 标准差 = {sd_raw:.4f} · 配对 σ_q = {sd:.4f} · 查询数 n = {len(a)}")
        print(f"  → 本 n 下可检测的最小 delta ≈ "
              f"{st.detectable_delta(len(a), sd, power_factor=st.POWER_FACTOR):.4f}")
        for target in (0.02, 0.05, 0.10):
            need = st.min_queries_needed(sd, target, power_factor=st.POWER_FACTOR)
            print(f"     要测出 delta={target:.2f} 需要 {need:>5} 条查询")
        print()
        print("  ★ 这是评估的【分辨率下限】，也是「该不该继续调参」的判据：")
        print("    若想验证的改动预期小于上面的可检测下限，那这个评估集")
        print("    根本回答不了 —— 要么扩查询集，要么承认测不出。")
    print()
    print("  缓存：.cache/judge_cache.json（换参数重跑只判新增的池成员）")
    con.close()
    return {"rows": len(rows), "ndcg": statistics.mean(nd_all), "judged": judged}


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("limit", nargs="?", type=int, default=24)
    ap.add_argument("--qkind", default="title",
                    choices=["title", "topic", "fragment", "natural"])
    ap.add_argument("--per-item", type=int, default=1,
                    help=("每条目取几段当查询（同档扩充，不换难度）。"
                          "实测 ICC=0.004，同条目查询的 Δ 几乎不相关，"
                          "名义 n 可当有效 n 用。默认 1。"
                          "★ 为什么要它：n=80 时 MDE=0.046（σ=0.147），"
                          "而这一夜多数改动的 Δ 在 0.003~0.03 —— 全部在窗口外。"
                          "per-item=4 可把 n 提到 300+，MDE 降到 0.023。"))
    ap.add_argument("--dump", default="",
                    help=("把 per-query 得分写成 JSON（供配对检验算 rho 与 s_d）。"
                          "MDE = 2.8016 * σ_被检验量 / sqrt(n)：配对用差值标准差 s_d，"
                          "独立两组用 sqrt(s_a²/n+s_b²/n)。不要用 s_d/sqrt(2) —— 那是旧注释的错。"))
    ap.add_argument("--compare", action="store_true",
                    help="额外跑一组参数对比（检验评估的分辨力）")
    a = ap.parse_args()
    run(limit=a.limit, qkind=a.qkind, compare=a.compare, per_item=a.per_item,
        dump=getattr(a, "dump", ""))
