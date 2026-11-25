"""probe_subtitle —— 查「无正文的条目现在有没有字幕了」

为什么需要（2026-11-04）：

B站的 AI 字幕是【视频发布一段时间后异步生成】的（官方公告原文：
「在稿件对观众发布一段时间后，算法若判定其无字幕，会自动为其添加字幕」）。
所以「无字幕」这个判定会过期 —— 今天没有，三个月后可能有。

历史：曾重扫 1062 条 -> 352 条有字幕（33%），其中 344 条是 ai-zh（97.7%）。
**97.7% 全是 ai-zh 这排除了「当时漏抓」——如果是漏抓，补回来该有 UP 上传的
zh-CN 混着。所以那些字幕在入库时确实不存在。**

而 2026-11-04 再扫一遍剩下的 860 条，结果：
    有字幕 0 (0%) · 无 856 · 稿件失效 4 · 190 秒

**所以「33% 命中」不能外推 —— 那 352 条已经进库了，这 860 条是「重扫过之后
仍然没有」的。补正文的唯一剩余途径是 ASR。**

用法
    python -m bili_digest.quality.probe_subtitle            # 只统计
    python -m bili_digest.quality.probe_subtitle --json x.json   # 导出命中清单
    python -m bili_digest.quality.probe_subtitle --since-days 90 # 只查近 90 天入库的

⚠ 两个坑（都踩过）：
  1. fetch_item 的顶层【没有 cid】，cid 在 extras 里 —— 直接把它当参数传给
     fetch_subtitles_all 会静默返回空（键数 0），看起来像「没字幕」。
  2. B站的 62012（稿件不可见）会以 SystemExit 抛出，而 SystemExit 【不是
     Exception 的子类】—— 只 catch Exception 会让整个批处理静默退出。
"""

import json
import sqlite3
import sys


def pending(con: sqlite3.Connection, since_days: int = 0) -> list:
    """无正文的条目（没有 subtitle_seg 也没有 body）。"""
    q = ("SELECT i.uid, i.item_id, i.duration_sec FROM item i "
         "WHERE i.platform='bilibili' "
         "AND NOT EXISTS(SELECT 1 FROM content_block WHERE item_uid=i.uid "
         "               AND kind IN ('subtitle_seg','body'))")
    if since_days:
        from bili_digest.retrieve.temporal import now_sec
        q += " AND i.created_at >= %d" % (now_sec() - since_days * 86400)
    return list(con.execute(q))


def probe(rows: list, verbose: bool = True) -> dict:
    """逐条查字幕。串行 —— 并发会触发 B站的 412 风控。"""
    import time as _t
    from bili_digest.adapters import adapters as ad
    from bili_digest.ingest import fetcher
    ap = ad.get_adapter("bilibili")
    # ★ 两个坑（2026-11-04 实测踩到，此前整批探测都是假阴性）：
    #   ① load_credential() 返回【dict】，而 http_get(url, cookie: str) 要【字符串】——
    #      传 dict 会抛 TypeError: can only concatenate str (not "dict") to str，
    #      而 fetch_subtitles_all 内部 catch 掉它 → 返回空 → 被读成「无字幕」。
    #      正解是 cookie_header()（Adapter 里就是用它：self.cookie = bd.cookie_header(...)）。
    #   ② fetch_item 返回的 meta 【顶层没有 aid/cid】——它们在 extras 里，
    #      而 _subtitle_of_cid 读的是 meta["aid"] → KeyError → 同样被吞成「无字幕」。
    #      正解是把 extras 的 aid/cid 提到顶层。
    ck = fetcher.cookie_header(fetcher.load_credential())
    hit, dead, miss, err = [], [], 0, 0
    t0 = _t.time()
    for i, r in enumerate(rows, 1):
        bv = r[1] if not hasattr(r, "keys") else r["item_id"]
        uid = r[0] if not hasattr(r, "keys") else r["uid"]
        dur = r[2] if not hasattr(r, "keys") else r["duration_sec"]
        try:
            # cid/aid 在 extras 里，不在顶层 —— 见上面坑 ②
            _m = ap.fetch_item(bv)
            _ex = _m.get("extras") or {}
            meta = dict(_m, aid=_ex.get("aid"), cid=_ex.get("cid"), bvid=bv)
            subs = fetcher.fetch_subtitles_all(meta, ck)
            n = sum(len(v) for v in (subs or {}).values()) if isinstance(subs, dict) else 0
            if n:
                hit.append({"bv": bv, "uid": uid, "n": n, "dur": dur})
                if verbose:
                    print("  ✓ %s  %d 条字幕" % (bv, n), flush=True)
            else:
                miss += 1
        except SystemExit as e:      # 62012 稿件不可见
            dead.append({"bv": bv, "code": str(e)[:40]})
        except Exception as e:
            # ★ 不能静默计数 —— 上一版把所有 TypeError 都算成「无字幕」，
            #   于是整批 860 条探测出 0 命中，看起来像「B站没字幕」。
            err += 1
            if verbose and err <= 3:
                print("  ! %s %s: %s" % (bv, type(e).__name__, str(e)[:60]),
                      flush=True)
        if verbose and i % 100 == 0:
            print("  ... %d/%d 命中 %d %.0fs" % (i, len(rows), len(hit), _t.time() - t0),
                  flush=True)
    return {"total": len(rows), "hit": hit, "dead": dead,
            "miss": miss, "err": err, "seconds": round(_t.time() - t0, 1)}


def main() -> int:
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")
    argv = sys.argv[1:]
    since = 0
    if "--since-days" in argv:
        since = int(argv[argv.index("--since-days") + 1])
    con = connect(DB)
    rows = pending(con, since)
    print("无正文条目: %d 条" % len(rows), flush=True)
    r = probe(rows)
    print()
    print("===== 结果 =====")
    print("探测 %d：有字幕 %d (%.0f%%) · 无 %d · 稿件失效 %d · 出错 %d · %.0fs" %
          (r["total"], len(r["hit"]), 100 * len(r["hit"]) / max(1, r["total"]),
           r["miss"], len(r["dead"]), r["err"], r["seconds"]))
    if "--json" in argv:
        out = argv[argv.index("--json") + 1]
        # newline 必须显式给：Windows 上默认写 \r\n，会让这个 json
        # 在 diff 里显示成「整文件改动」（本会话已因此踩过两次）。
        with open(out, "w", encoding="utf-8", newline="\n") as _fh:
            json.dump(r, _fh, ensure_ascii=False, indent=1)
        print("->", out)
    # ★ 留痕（2026-11-04 加）。
    #
    #   为什么：此前「重扫 1062 条 -> 352 命中」那次是用一次性脚本跑的，没走
    #   任何日志 —— 于是「上次什么时候扫的、扫出多少」现在查不到
    #   （job_log 里 scan/probe/subtitle 全空）。而 health 想加「字幕新鲜度」
    #   这一项，就得知道上次探测是哪天。
    #   这与「drop_lines 删过几次查不到」是同一个病：**批量操作绕过日志。**
    try:
        from bili_digest.retrieve.temporal import now_sec
        con.execute(
            "INSERT INTO job_log(ts,scope,step,status,detail) VALUES(?,?,?,?,?)",
            (now_sec(), "health", "probe_subtitle", "ok",
             json.dumps({"n": r["total"], "hit": len(r["hit"]),
                         "dead": len(r["dead"]), "sec": r["seconds"]},
                        ensure_ascii=False)))
        con.commit()
    except Exception:
        pass
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())