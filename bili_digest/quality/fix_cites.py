#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fix_cites —— 把 derived.cites 里的块指针修回正确的块

根因（不是「悬空」，是「错指」）
    content_block.id 是 INTEGER PRIMARY KEY，没有 AUTOINCREMENT。SQLite 分配
    rowid 时会复用被释放的号：seg_boundary 重建段落块是 DELETE + 重插
    （seg_boundary.py:_delete_blocks），删掉的 id 立刻被新块占用。于是
    derived.cites 里存的旧 block_id 往往【指向另一个块】—— 悬空只是其中
    id 恰好没被复用的那部分。指针指错比指空更危险：回查会拿到一段无关原文，
    而且看起来「查得到」。

判定（每条 cite 一个结论）
    ok         id 存在，且引文就在该块文本里
    wrong      id 存在，但引文不在该块里 —— id 被复用，错指
    dangling   id 已不存在
    unverified 旧格式（只有 id，没有 quote），无从验证也无从修复

修复的四条证据（2026-11-09，按强度排序）
    1. cite_hash 的内容哈希 —— 引用写下去时顺手记过原块的 text hash。
       块重建后 id 变了，但内容没变的话 hash 不变，于是能在同一 item 里
       把原块找回来。它比引文强：不依赖「这句话在别的块里没出现过」。
    2. 引文文本回查 —— 老办法，仅在【唯一命中】时才敢写。
    3. prefix/suffix 上下文（2026-11-09 落地）—— 生成侧 extract._cites_from
       已把引文前后各 40 字写进 cite（W3C TextQuoteSelector 口径），
       于是引文多命中时也能靠上下文唯一定位。只在【恰好一个】块的上下文
       完全吻合时才修，否则仍不猜；块被编辑过（id rot）上下文对不上就退回不修，
       和 TextFold 标 lost 同理。旧格式 cites（无 prefix/suffix）不受影响，继续走 1/2。
    4. 同 item 最长包含块（2026-11-09 落地）—— 证据 3 之后还定不了的多命中，
       退一步：在同 item 命中块里取 text 最长的那个。命中块来自 _blocks(con, uid)，
       天然只在本 item 内，因此【零跨 item 风险】，与「内容等价放宽」有本质区别。
       实测把 3002 那档里同 item 的分段嵌套（subtitle 与 subtitle_seg 重叠）消掉约
       2906 条（95%），只剩 96 条母块与 seg 恰好同长的并列档保守不修；那 13 条跨 item
       文本 / 22 条危险 cite 根本不会进入候选，安全。

    为什么必须把 1 接进来：obsidian_out._cite_state() 渲染时早就在按
    cite_hash 自愈，但那是【临时找块显示】，不回写 derived；repair() 却
    完全不知道有这张表，只看引文。两条入口各做一遍的老毛病又出现了一次。
    实测全库 11701 条 cites：原 repair() 只敢改 35 条（引文多命中一律跳过），
    接上 hash 后可改 153 条、净增 118 条，另有 107 条从 ambiguous 里澄清。

    注意别把「指针本来就没坏」算成战果：id 还在且内容 hash 一致时，hash
    没带来新信息，这类仍归 unverified / wrong，不进可修数。

    剩下 3002 条引文多命中，hash / 上下文都没覆盖到：其中同 item 的分段嵌套档
    已由证据 4（最长包含块）消解约 2906 条；真正无解的只剩 96 条母块与 seg 恰好同长的
    并列档（保守不修），以及 13 条跨 item 文本 / 22 条危险 cite（证据 4 的 item_uid
    硬约束让它们连候选都不是，绝不会误指到别的视频）。旧格式 cites（无引文）仍一律不猜。

不做什么
    · 不重提炼、不调 LLM
    · 不改 content_block 结构（那是 seg_boundary 的事）
    · hash 多命中、或 hash 找回但引文对不上，一律跳过，不猜
"""

import json

# 允许被引用的块类型：派生物块（summary / key_points / insights …）不该进 cites
SRC_KINDS = ("subtitle", "subtitle_seg", "danmaku", "comment", "meta")
MIN_QUOTE = 6


def _blocks(con, uid: str) -> list:
    return [dict(r) for r in con.execute(
        "SELECT id,kind,offset_sec,text,hash FROM content_block WHERE item_uid=?", (uid,))]


def _hash_map(con) -> dict:
    """旧块 id → 它先后指向过的每一个内容哈希。

    一个 id 可以有多条：content_block.id 会被复用，同一个号先后代表不同的块。
    只留最新一条的话，指着旧块的引用拿到的就是新块自己的哈希，看上去「指针没坏」，
    实际指向错了地方 —— 指纹这条证据因此一条都修不了（实测 0 处）。
    """
    out = {}
    try:
        for bid, h in con.execute(
                "SELECT block_id,hash FROM cite_hash WHERE hash IS NOT NULL AND hash != ''"):
            out.setdefault(bid, []).append(h)
    except Exception:
        return {}   # 老库没这张表时退化成原来的引文-only 行为
    return out


def _block_index(blocks) -> tuple:
    """每个 item 一次建好 id / hash 两份索引 → (by_id, by_hash)

    为什么必须预建：seg_boundary 在切段后会自动调 repair()（真写），
    那里的规模是「全库 7000+ 条坏引用 × 单 item 最多 7324 块」。
    若每条 cite 都线性扫一遍 blocks 找 hash，就是几千万次比较 ——
    和 868×1289 次 stat 是同一类空转。索引把复杂度压成 O(块数 + 引用数)。
    """
    by_id = {b["id"]: b for b in blocks}
    by_hash = {}
    for b in blocks:
        h = b.get("hash")
        if h:
            by_hash.setdefault(h, set()).add(b["id"])
    return by_id, by_hash


def _hash_candidate(by_hash, by_id, hash_map, cid, q):
    """hash 能否把这条引用唯一定位回一个块 → (新块 or None, 结论)

    结论三态：'unique'（可写回）、'conflict'（找得到但引文不符，不写）、
    None（没有该 hash 证据，或命中不唯一，交给引文回查）。
    不按块 id 去重就没法判断唯一性 —— 同一段文本可能被拆成多个块。
    """
    hs = hash_map.get(cid)
    if not hs:
        return None, None
    cur = by_id.get(cid)
    cur_hash = cur.get("hash") if cur else None
    # 排除当前块自己的哈希：它证明的是「这个 id 现在就是这块」，不是「当初指的是哪块」。
    # 留着它会把「指针恰好指对」和「指针曾被复用」混成一种情况，前者因此永远挡住后者。
    candidates = [h for h in hs if h != cur_hash]
    if not candidates:
        return None, None
    h = candidates[0]
    for cand in candidates:
        ids = by_hash.get(cand) or set()
        if len(ids) == 1:
            h = cand
            break
    ids = by_hash.get(h) or set()
    if len(ids) != 1:
        return None, None
    nb = by_id.get(next(iter(ids)))
    if nb is None:
        return None, None
    if q and q not in (nb.get("text") or ""):
        return None, "conflict"   # 块文本被编辑过，hash 是旧文本的
    return nb, "unique"


def _match(blocks: list, quote: str):
    """按引文文本回查块 → (块, 命中数)

    只认「块文本包含整句引文」（q in t）。命中数用于决定能不能安全回写：
    唯一命中 → 直接回写；多命中 → 交给上下文/最长包含块兜底。

    注意：这里【不】试反方向（t in q，块比引文短）。引文跨块拼接过的情况
    没有单个正确块，硬指一个较短的重叠块写进去，audit 的 q in t 判定仍会把它
    判成 wrong——即「幂等写 + 仍不可修」同时成立，正是 write / audit 判据分裂
    的特征。所以跨块引文一律视作 unrecoverable，保持诚实，不猜。该口径与
    _resolve_longest / audit.ok 判定完全一致（2026-11-09 修：dd1a13f 只修了
    _resolve_longest 的 t in q，这里补全第二个同源 bug）。
    """
    q = (quote or "").strip()
    if len(q) < MIN_QUOTE:
        return None, 0
    hits = []
    for b in blocks:
        if b.get("kind") not in SRC_KINDS:
            continue
        t = (b.get("text") or "").strip()
        if len(t) < MIN_QUOTE:
            continue
        if q in t:
            # 同样包含整句引文时，取【最短】的那个块：段落块常 1~5 分钟，
            # 取最长块会把时间戳退回到段首，几十秒到几分钟的偏差
            hits.append((len(q), len(t), b))
    if not hits:
        return None, 0
    hits.sort(key=lambda x: (-x[0], x[1]))
    return hits[0][2], len(hits)


def _ctx_match(block_norm_text: str, qn: str, pn: str, sn: str) -> bool:
    """块归一化文本里，quote 的位置其前后是否恰好是存储的 prefix/suffix。

    严格匹配：prefix 要作为块前文的后缀、suffix 要作为块后文的前缀才认。
    块被编辑过（id rot）就匹配不上 —— 那正是该【不修】的情况，和 TextFold 标 lost 同理。
    """
    pos = block_norm_text.find(qn)
    if pos < 0:
        return False
    if pn:
        bp = block_norm_text[max(0, pos - len(pn)):pos]
        if not bp.endswith(pn):
            return False
    if sn:
        bs = block_norm_text[pos + len(qn):pos + len(qn) + len(sn)]
        if not bs.startswith(sn):
            return False
    return True


def _resolve_by_context(blocks, q, prefix, suffix):
    """引文多命中（quote 落在多个块里）时，靠 prefix/suffix 上下文唯一定位回块。

    这是 TextFold 用 prefix/suffix 打分重定位的精简版：本项目 cites 现在自带
    引文前后各 40 字（见 extract._ctx_of），于是多命中也能定唯一位置。

    只在【恰好一个】块的上下文与存储值完全吻合时返回它；0 个或 >1 个吻合都返回
    None —— 不猜。两者都为空（旧格式 cites）时也返回 None，退回纯 quote / 指纹回查。
    """
    qn = _norm(q)
    pn = _norm(prefix)
    sn = _norm(suffix)
    if not (pn or sn):
        return None
    cands = []
    for b in blocks:
        if b.get("kind") not in SRC_KINDS:
            continue
        t = _norm(b.get("text") or "")
        if len(t) < MIN_QUOTE:
            continue
        if qn and qn in t and _ctx_match(t, qn, pn, sn):
            cands.append(b)
    return cands[0] if len(cands) == 1 else None


def _resolve_longest(blocks, q):
    """同 item 内「最长包含块」兜底消歧（2026-11-09 新增，证据 4）

    多命中、且上下文（prefix/suffix）也定不了时，退一步：在同 item 的命中块里，
    取 text 最长的那个作为目标。实测最长者多数其实是 subtitle_seg 碎块而非完整
    subtitle——因为完整 subtitle 常因空白/标点差异在「q in t」原始子串判定下
    【不命中】，于是最长【命中】块落到了刚好精确含引文的那段 seg 上。这反而契合
    事实：引用最初生成时锚定的就是分段块（extract 的 idx2ref 来自 sel["blocks"]，
    本就是 seg），所以指向碎块并不比指向母块更「错」，二者都是同 item、含引文的有效
    块，可回查承诺照样成立。注意：这里绝不能为了「给读者更多上下文」而把命中判定换成
    `_norm` 空白归一化去优先落母块——那是把 repair 从「修回原锚点」变成「改到别处」，
    违反 repair 的语义；「显示时扩上下文」是 obsidian_out 渲染层的事，不该回写 derived。

    只在【最长者唯一】时返回；出现并列（两块等长且都含引文，例如母块与某 seg
    恰好同长）返回 None，退回不修——保守，且那几十条量级很小。

    关键：命中块来自 _blocks(con, uid)，天然只在本 item 内，因此【零跨 item 风险】，
    与「内容等价放宽」（要判断两个块是不是同一件事，会碰到跨 item 的 13 条文本）
    有本质区别。这正是它能在不引入你担心的跨 item 风险的前提下，把 3002 那档里
    同 item 的分段嵌套（约 95%）收掉的原因。
    """
    q = (q or "").strip()
    if len(q) < MIN_QUOTE:
        return None
    cands = []
    for b in blocks:
        if b.get("kind") not in SRC_KINDS:
            continue
        t = (b.get("text") or "").strip()
        if len(t) < MIN_QUOTE:
            continue
        # ★ 只认 q in t（2026-11-09 修）。
        #
        #   原来写的是 q in t or t in q —— 后一支让「比引文短的碎块」也进候选。
        #   而 audit 的判定是「引文在该块里」（q in t），两边口径不一致，
        #   于是最长者若是个比引文短的 seg，写进去后立刻被判成 wrong：
        #     实测 apply 修 2906 处 → ok 只涨 2414，wrong 涨 378
        #     第二次 apply 改 0 条（id 没变 → changed=0），但 audit 仍报「可修 492」
        #     —— 幂等与「可修」同时成立，正是两边判据不同的特征。
        #   去掉后一支：候选必须真的完整包含引文，写进去才可能被判 ok。
        if q in t:
            cands.append(b)
    if not cands:
        return None
    max_len = max(len((b.get("text") or "").strip()) for b in cands)
    longest = [b for b in cands if len((b.get("text") or "").strip()) == max_len]
    return longest[0] if len(longest) == 1 else None


def _quote_of(c) -> str:
    if isinstance(c, dict):
        return str(c.get("q") or c.get("quote") or "").strip()
    return ""


def _id_of(c):
    if isinstance(c, dict):
        return c.get("id", c.get("i"))
    return c


def _pfx_of(c) -> str:
    if isinstance(c, dict):
        return str(c.get("prefix") or "").strip()
    return ""


def _sfx_of(c) -> str:
    if isinstance(c, dict):
        return str(c.get("suffix") or "").strip()
    return ""


def _norm(s) -> str:
    """折叠空白 —— 与 extract._norm 同一实现，保证 prefix/suffix 与 quote 在同一归一化下比对。"""
    return " ".join((s or "").split())


def audit(con) -> dict:
    """只读对账：每条引用的指针状态

    返回 {"cites": 计数, "items": 按条目分布, "detail": [(uid, kind, idx, 结论)]}
    明细留给 --verbose 打印用，默认不占内存 —— 8923 条的明细打印出来没人看。
    """
    st = {"total": 0, "ok": 0, "wrong": 0, "dangling": 0, "unverified": 0,
          "fixable": 0, "fixable_unique": 0, "ambiguous": 0, "unrecoverable": 0,
          "hash_healable": 0, "hash_conflict": 0, "ctx_healable": 0,
          "longest_healable": 0}
    per_item = {"items": 0, "all_ok": 0, "part_bad": 0, "all_bad": 0}
    detail = []
    hash_map = _hash_map(con)
    rows = con.execute("SELECT item_uid,kind,content FROM derived "
                       "WHERE kind IN ('key_points','insights')").fetchall()
    for r in rows:
        try:
            arr = json.loads(r["content"])
        except Exception:
            continue
        if not isinstance(arr, list):
            continue
        uid = r["item_uid"]
        blocks = _blocks(con, uid)
        by_id, by_hash = _block_index(blocks)
        bad = tot = 0
        for idx, it in enumerate(arr):
            if not isinstance(it, dict):
                continue
            cites = it.get("cites")
            if not isinstance(cites, list):
                continue
            for c in cites:
                st["total"] += 1
                tot += 1
                cid, q = _id_of(c), _quote_of(c)
                pf, sf = _pfx_of(c), _sfx_of(c)
                b = by_id.get(cid)
                if b is not None and q and q in (b["text"] or ""):
                    st["ok"] += 1
                    continue

                # 先验内容哈希，再退到引文回查。旧格式（无 quote）也能靠它救回。
                hb, hv = _hash_candidate(by_hash, by_id, hash_map, cid, q)
                if hv == "unique":
                    st["hash_healable"] += 1
                    st["fixable"] += 1
                    st["fixable_unique"] += 1
                    bad += 1
                    detail.append((uid, r["kind"], idx, "hash_healable"))
                    continue
                if hv == "conflict":
                    st["hash_conflict"] += 1
                    st["unrecoverable"] += 1
                    bad += 1
                    detail.append((uid, r["kind"], idx, "hash_conflict"))
                    continue
                if not q:
                    # 保持原有口径：旧格式无从验证，不进 bad，per_item 不因此变脸
                    st["unverified"] += 1
                    st["unrecoverable"] += 1
                    detail.append((uid, r["kind"], idx, "unverified"))
                    continue
                bad += 1
                if b is None:
                    st["dangling"] += 1
                    verdict = "dangling"
                else:
                    st["wrong"] += 1
                    verdict = "wrong"
                nb, n = _match(blocks, q)
                if nb is not None:
                    st["fixable"] += 1
                    if n == 1:
                        st["fixable_unique"] += 1
                    else:
                        # 多命中：先试 prefix/suffix 上下文唯一定位
                        cb = _resolve_by_context(blocks, q, pf, sf)
                        if cb is not None:
                            st["fixable_unique"] += 1
                            st["ctx_healable"] += 1
                        else:
                            # 再退到「同 item 最长包含块」兜底（证据 4，零跨 item 风险）
                            lb = _resolve_longest(blocks, q)
                            if lb is not None:
                                st["longest_healable"] += 1
                            else:
                                st["ambiguous"] += 1
                else:
                    st["unrecoverable"] += 1
                detail.append((uid, r["kind"], idx, verdict))
        if tot:
            per_item["items"] += 1
            if bad == 0:
                per_item["all_ok"] += 1
            elif bad == tot:
                per_item["all_bad"] += 1
            else:
                per_item["part_bad"] += 1
    return {"cites": st, "items": per_item, "detail": detail}


def repair(con, dry_run: bool = False, verbose: bool = False) -> dict:
    """把能唯一定位的引用改成正确块 id（先 cite_hash，后引文回查）

    只改 cites 里的 id，quote 原样保留 —— quote 是回查依据，也是下一轮
    重建后还能再修一次的凭据。hash 证据不写进 cites：它在 cite_hash 表里，
    随块重建而更新，写进 cites 反而会变成第二份会腐烂的副本。
    """
    st = {"items_scanned": 0, "items_changed": 0, "cites_fixed": 0,
          "ambiguous": 0, "unrecoverable": 0, "hash_fixed": 0,
          "hash_conflict": 0, "ctx_fixed": 0, "longest_fixed": 0,
          "dry_run": dry_run}
    hash_map = _hash_map(con)
    rows = con.execute("SELECT rowid AS rid,item_uid,kind,content FROM derived "
                       "WHERE kind IN ('key_points','insights')").fetchall()
    for r in rows:
        try:
            arr = json.loads(r["content"])
        except Exception:
            continue
        if not isinstance(arr, list):
            continue
        st["items_scanned"] += 1
        blocks = _blocks(con, r["item_uid"])
        by_id, by_hash = _block_index(blocks)
        changed = 0
        for it in arr:
            if not isinstance(it, dict):
                continue
            cites = it.get("cites")
            if not isinstance(cites, list):
                continue
            for c in cites:
                cid, q = _id_of(c), _quote_of(c)
                pf, sf = _pfx_of(c), _sfx_of(c)
                b = by_id.get(cid)
                if b is not None and q and q in (b["text"] or ""):
                    continue

                # 第一优先：cite_hash 的内容指纹。旧格式没有 quote 也能修。
                nb, hv = _hash_candidate(by_hash, by_id, hash_map, cid, q)
                if hv == "conflict":
                    st["hash_conflict"] += 1
                    continue
                if hv == "unique":
                    if nb["id"] != cid:
                        if isinstance(c, dict):
                            c["id"] = nb["id"]
                        changed += 1
                        st["hash_fixed"] += 1
                    continue

                if not q:
                    st["unrecoverable"] += 1
                    continue
                nb, n = _match(blocks, q)
                if nb is None:
                    st["unrecoverable"] += 1
                    continue
                if n == 1:
                    tgt = nb
                else:
                    # 多命中：先靠 prefix/suffix 上下文唯一定位
                    tgt = _resolve_by_context(blocks, q, pf, sf)
                    if tgt is not None:
                        st["ctx_fixed"] += 1
                    else:
                        # 再退到「同 item 最长包含块」兜底（证据 4，零跨 item 风险）
                        tgt = _resolve_longest(blocks, q)
                        if tgt is None:
                            st["ambiguous"] += 1
                            continue
                        st["longest_fixed"] += 1
                if tgt["id"] != cid:
                    if isinstance(c, dict):
                        c["id"] = tgt["id"]
                    changed += 1
        if changed:
            st["items_changed"] += 1
            st["cites_fixed"] += changed
            if verbose:
                print("  %s 修复 %d 条" % (r["item_uid"], changed))
            if not dry_run:
                con.execute("UPDATE derived SET content=? WHERE rowid=?",
                            (json.dumps(arr, ensure_ascii=False), r["rid"]))
    if not dry_run:
        con.commit()
    return st


def main() -> int:
    import argparse
    from bili_digest import paths as _p
    _p.enable_utf8_stdout()
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB

    ap = argparse.ArgumentParser(description="修复 cites 的块指针（先 cite_hash 内容指纹，再按引文回查）")
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--apply", action="store_true", help="真的写回（默认只对账）")
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args()

    con = connect(a.db)
    con.row_factory = __import__("sqlite3").Row
    if not a.apply:
        r = audit(con)
        s = r["cites"]
        print("  引用总数 %d" % s["total"])
        print("    指向正确   %d" % s["ok"])
        print("    错指       %d  （id 存在但引文不在该块）" % s["wrong"])
        print("    悬空       %d  （id 已不存在）" % s["dangling"])
        print("    旧格式     %d  （无引文，无从验证/修复）" % s["unverified"])
        print("    可回查修复 %d  （唯一命中 %d / 多命中 %d）" % (
            s["fixable"], s["fixable_unique"], s["fixable"] - s["fixable_unique"]))
        print("      多命中里：cite_hash 指纹 %d · prefix/suffix 上下文 %d · 同 item 最长包含块 %d · 仍并列不修 %d"
              % (s["hash_healable"], s["ctx_healable"], s["longest_healable"], s["ambiguous"]))
        print("    指纹找回但引文对不上（跳过）%d" % s["hash_conflict"])
        print("    无法恢复   %d" % s["unrecoverable"])
        print("  按条目 %s" % r["items"])
    else:
        r = repair(con, dry_run=False, verbose=a.verbose)
        print("  扫描 %d 条 derived，改动 %d 条，修复 %d 处引用（指纹 %d / 上下文 %d / 最长块 %d）" % (
            r["items_scanned"], r["items_changed"], r["cites_fixed"], r["hash_fixed"], r["ctx_fixed"], r["longest_fixed"]))
        print("  多命中跳过 %d，指纹冲突跳过 %d，无法回查 %d" % (
            r["ambiguous"], r["hash_conflict"], r["unrecoverable"]))
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
