# -*- coding: utf-8 -*-
"""
research —— 按需研究：给一个主题，够了就总结，不够就去搜集再总结

为什么需要它
    此前 inbox 的三层回答的是「有没有」：
      ① 本地检索 → 列出库里相关的
      ② 站内搜索 → 列出 B站有的
      ③ 回序号   → 抓那一条、提炼那一条
    而真实需求常是「我需要关于 X 的资料」——要的是【一段综合】，不是清单。

    项目里早有 synthesize（综述/矛盾点/待验证/行动项），但它只作用于
    【库里已有的】derived —— 库里不够时直接报「没有可用素材」。

    所以缺的不是能力，是把两段接起来的那一步：
      库里够   → 直接合成
      库里不够 → 站内搜集 → 抓取提炼 → 再合成（这次素材就够了）

复用的全是既有零件，不新写抓取/提炼/合成：
    bili_inbox.search_web    站内搜集（一次 API，无 LLM）
    refine 三步              抓取 → 导入 → 提炼（这步才用 LLM）
    synthesize.synthesize    合成

成本取舍
    target 默认 6：库里相关的不到 6 条才去搜集。
    为什么不是每次都搜：搜集要抓取+提炼，是真花钱的一步；
    库里够时站内那几条只会稀释综述。
"""

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
from bili_digest import paths  # noqa: E402,F401

from bili_digest.schema.core_schema import make_uid


DEFAULT_TARGET = 6      # 库里相关条目少于这个数，就去搜集
MAX_COLLECT = 6         # 一次最多抓几条（抓取是花钱的一步）


def local_hits(con, topic: str, top_k: int = 10) -> list:
    """库里相关条目（条目粒度，按 uid 去重）"""
    from bili_digest.retrieve import rag_core as rc
    from bili_digest.retrieve import retrieve as rv
    from bili_digest.paths import VEC
    vi = rc.VectorIndex(str(VEC))
    hits = rv.retrieve(con, vi, topic, granularity='item', top_k=top_k)
    out, seen = [], set()
    for h in hits:
        uid = h.get('item_uid')
        if uid and uid not in seen:
            seen.add(uid)
            out.append(h)
    return out


def collect(con, topic: str, need: int, verbose: bool = True) -> dict:
    """站内搜集 → 抓取 → 提炼。返回 {found, attempted, done, failed}"""
    from bili_digest.ingest import bili_inbox as bi
    from bili_digest.ingest import refine

    web = bi.search_web(topic, top_k=max(need, 4))
    have = {r[0] for r in con.execute('SELECT item_id FROM item')}
    fresh = [w for w in web if w.get('bvid') and w['bvid'] not in have]
    todo = fresh[:min(need, MAX_COLLECT)]
    if verbose:
        print('    站内找到 %d 条 · 未收录 %d 条 · 本次抓 %d 条'
              % (len(web), len(fresh), len(todo)))
    done, failed = [], []
    for w in todo:  # noqa: E501
        bv = w['bvid']
        try:
            ok, msg = refine.step_fetch(bv, sources='meta,sub,dm,reply')
            if not ok:
                failed.append((bv, str(msg)[:50]))
                continue
            imp = refine.step_import(con, bv)
            if imp.get('error'):
                failed.append((bv, str(imp['error'])[:50]))
                continue
            # 提炼要传带平台前缀的 uid
            refine.step_extract(con, make_uid('bilibili', bv), verbose=False)
            done.append(bv)
            if verbose:
                print('      ✓ %s  %s' % (bv, str(w.get('title'))[:38]))
        except Exception as e:
            failed.append((bv, '%s: %s' % (type(e).__name__, str(e)[:44])))
    # 收尾：切段 + 补索引 + 结构新鲜度。
    # 不做的话新条目【检索不到】—— 向量索引没它们的键，
    # 而 local_hits 走的正是向量检索，于是"搜集了却检索不到"。
    # （实测：抓了五条，local_hits 仍只返回抓之前那十条。）
    if done:
        try:
            from bili_digest.ingest import refine
            refine.step_segment()
            refine.step_index(verbose=False)
        except Exception as e:
            if verbose:
                print('    ! 收尾失败：%s: %s' % (type(e).__name__, str(e)[:50]))
    return {'found': len(web), 'attempted': len(todo),
            'done': done, 'failed': failed}


def research(con, topic: str, target: int = DEFAULT_TARGET,
             verbose: bool = True) -> dict:
    """给一个主题：够了就总结，不够就搜集再总结

    返回 {topic, n_local, collected, n_material, report, ok}
    """
    from bili_digest.distill import synthesize as sy

    import jieba

    hits = local_hits(con, topic)
    # ── 「库里到底有没有」的判据 ──
    #
    # 不用「命中几条」：语义检索是最近邻，【总有结果】——
    # 实测查一个库里没有的技术主题（「某框架 + 运行时 + 原理」这种词组），
    # 而它们讲的是「向量检索 / 操作系统调度」，与主题无关。
    #
    # 也不用「相似度绝对值」：项目实测过中文任意两段文本的余弦都在 0.7~0.9，
    # 这个判据分不开（见 assess.py 的记录）。
    #
    # 用【主题词覆盖】：库里的主题词表里有没有这个话题的词。
    # 主题词是提炼时产出的、经过归一的标签，比向量距离更能回答
    # 「这个主题我收过没有」——而且它不会因为「最近邻很像」而假阳性。
    toks = [w.strip().lower() for w in jieba.cut(topic)
            if len(w.strip()) >= 2]
    # 判据用【最长的那个词】—— 专有名词通常是组里最长的，
    # 而它命不中就意味着库里真没有这个话题。
    # 例：问「某框架 + 运行时 + 原理」时，最长词是那个框架名 ——
    # 它在库里没出现过，就说明真没这个话题（而「运行 / 原理」这类泛词到处都是）。
    #
    # 为什么不是「命中比例」：泛词会把比例抬上去，
    # 让「库里没有」被误判成「有」。
    # 为什么不是 strip_generic：实测它留着泛词（它们的 idf 在库里够高）。
    key_tok = max(toks, key=len) if toks else ""
    hit_keys = []
    if key_tok:
        rows = con.execute("SELECT content FROM derived WHERE kind = ?",
                           ("topics",)).fetchall()
        blob = " ".join(str(r[0] or "") for r in rows).lower()
        hit_keys = [w for w in toks if w in blob]
    has_topic = bool(key_tok) and key_tok in blob

    if verbose:
        print('  库里相关 %d 条 · 关键词 %r → %s'
              % (len(hits), key_tok,
                 '库里有这个主题' if has_topic else '库里没有这个主题'))

    collected = None
    if (not has_topic) or len(hits) < target:
        if verbose:
            print('  库里不够 → 去站内搜集…' if has_topic
                  else '  库里没有这个主题 → 去站内搜集…')
        # ★ need 要夹住下限。
        #
        # 此前是 target - len(hits)，而「库里没有主题」这条路里 len(hits) 常常
        # 比 target 大（最近邻总有结果）—— 于是 need 为负，
        # fresh[:min(-5, 6)] 变成 fresh[:-5]（去掉最后 5 个），实际抓 0 条。
        # 实测：站内找到 4 条、未收录 4 条，而「本次抓 0 条」。
        #
        # 语义上：库里没有这个主题时，该抓的是【一批】新素材（按 target 计），
        # 而不是「补齐到 target 条」——因为库里那些最近邻本来就不算数。
        need = max(1, target - len(hits)) if has_topic else target
        collected = collect(con, topic, need, verbose=verbose)
        hits = local_hits(con, topic)
        if verbose:
            print('  搜集后库里相关 %d 条' % len(hits))

    # 合成：两条都要给。
    #   tier=''      不限分级 —— 新抓的条目还在 cache 档，
    #                而 synthesize 默认只取 knowledge 档，会看不到刚抓的东西。
    #   uids=[...]   用【语义检索召回的条目】限定范围，而不是靠 topic 关键词。
    #                实测：抓了五条同一技术主题的视频，提炼后主题词全是
    #                「浏览器/性能优化/知识科普」——都不含 WebAssembly，
    #                按 topic 过滤时刚抓的素材一条都用不上。
    #                语义检索能正确召回它们（看内容不看标签），所以用它的结果。
    uids = [h.get('item_uid') for h in hits if h.get('item_uid')]
    r = sy.synthesize(con, kind='report', tier='', uids=uids,
                      limit=40, verbose=verbose)
    if r.get('error'):
        return {'topic': topic, 'n_local': len(hits), 'collected': collected,
                'report': None, 'ok': False, 'note': r['error']}
    return {'topic': topic, 'n_local': len(hits), 'collected': collected,
            'report': r, 'ok': True}


def main() -> int:
    import argparse
    from bili_digest import paths as _p
    _p.enable_utf8_stdout()
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB
    ap = argparse.ArgumentParser(description='按需研究：不够就去搜集再总结')
    ap.add_argument('topic')
    ap.add_argument('--target', type=int, default=DEFAULT_TARGET)
    ap.add_argument('--quiet', action='store_true')
    a = ap.parse_args()
    con = connect(DB)
    try:
        r = research(con, a.topic, target=a.target, verbose=not a.quiet)
        print()
        if r['ok']:
            import json as _j
            print(_j.dumps(r['report'], ensure_ascii=False, indent=2)[:2000])
        else:
            print('  未产出综述：%s' % r.get('note'))
    finally:
        con.close()


if __name__ == "__main__":
    main()