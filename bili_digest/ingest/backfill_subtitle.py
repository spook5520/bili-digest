"""backfill_subtitle —— 只补字幕，不补评论/弹幕

为什么需要（2026-11-04）：

「无正文」的 860 个条目，探测发现 90% 其实有字幕（抽样 30/30）。
而用 `fetch` 命令去补是【净负】的 —— 实测补 100 条的结果：
```
  字幕    +573 块（subtitle）· +504 块（subtitle_seg）
  评论    +15,565 块
  -> 密度 1.70% -> 1.75%，几乎没动
     因为分母涨了 8%，而分子只涨了 14%
```
**而评论+弹幕已经占可搜池 96.3%（158,215 + 69,840 / 236,844）。**
再补评论是「增噪」，不是「增信」。

所以这个模块只做一件事：**取字幕、写 subtitle 块**。不碰评论、不碰弹幕。
它调的是 `fetch_subtitles_all`（`adapters.py:172` 那条路），不是 `step_fetch`。

⚠ 三个坑（这一夜全踩过）：
  1. `load_credential()` 返回 dict，而 `http_get(url, cookie: str)` 要字符串 ——
     必须过 `cookie_header()`。传 dict 会 TypeError，被内部 catch 成「无字幕」。
  2. `fetch_item` 的 meta 顶层【没有 aid/cid】（在 extras 里），而
     `_subtitle_of_cid` 读 `meta["aid"]` —— 必须提到顶层。
  3. B站的 62012（稿件不可见）以 `SystemExit` 抛出，而它不是 `Exception` 的子类。

用法
    python -m bili_digest.ingest.backfill_subtitle --limit 50          # 前 50 条
    python -m bili_digest.ingest.backfill_subtitle --limit 0           # 全部
    python -m bili_digest.ingest.backfill_subtitle --dry               # 只看会补哪些
"""

import sqlite3
import sys
import time


def pending(con: sqlite3.Connection, limit: int = 0) -> list:
    q = ("SELECT i.uid, i.item_id FROM item i WHERE i.platform='bilibili' "
         "AND NOT EXISTS(SELECT 1 FROM content_block WHERE item_uid=i.uid "
         "               AND kind IN ('subtitle','subtitle_seg','body')) "
         "ORDER BY i.item_id")
    if limit:
        q += " LIMIT %d" % limit
    return [(r[0], r[1]) for r in con.execute(q)]


def backfill(con, rows: list, verbose: bool = True) -> dict:
    """只写 subtitle 块。返回统计。"""
    from bili_digest.adapters import adapters as ad
    from bili_digest.ingest import fetcher
    from bili_digest.schema import core_schema as cs
    ap = ad.get_adapter("bilibili")
    ck = fetcher.cookie_header(fetcher.load_credential())
    wrote = skipped = dead = err = 0
    blocks = 0
    t0 = time.time()
    for i, (uid, bv) in enumerate(rows, 1):
        try:
            m = ap.fetch_item(bv)
            ex = m.get("extras") or {}
            meta = dict(m, aid=ex.get("aid"), cid=ex.get("cid"), bvid=bv)
            if not meta.get("cid"):
                skipped += 1
                continue
            subs = fetcher.fetch_subtitles_all(meta, ck) or {}
            # 返回结构是 {page_no: {cid, duration, lines}} —— lines 才是字幕数组。
            # 我第一版写的是 for _cid, arr in subs.items(): lines.extend(arr)，
            # 而 arr 是 dict（键为 cid/duration/lines）—— 对 dict 做 extend 拿到的是键名。
            # 于是写进了 2,394 个内容为 "cid" / "duration" / "lines" 的垃圾块，
            # 而它们还通过了 add_block 的去重（hash 不同），污染了检索。
            lines = []
            for _no, box in (subs.items() if isinstance(subs, dict) else []):
                if isinstance(box, dict):
                    lines.extend(box.get("lines") or [])
            if not lines:
                skipped += 1
                continue
            # add_block 是单条写入（同 (item,kind,hash) 已存在则跳过，可重复跑）
            n = 0
            for _i, _ln in enumerate(lines):
                _txt = (_ln.get("text") if isinstance(_ln, dict) else str(_ln)) or ""
                _txt = _txt.strip()
                if not _txt:
                    continue
                _off = None
                if isinstance(_ln, dict):
                    _off = _ln.get("from")
                if cs.add_block(con, uid, "subtitle", _txt,
                                offset_sec=_off, seq=_i) is not None:
                    n += 1
            con.commit()
            blocks += n
            wrote += 1
            if verbose and wrote <= 5:
                print("  ✓ %s  %d 条" % (bv, n), flush=True)
        except SystemExit:
            dead += 1
        except Exception:
            err += 1
        if verbose and i % 50 == 0:
            print("  ... %d/%d 写入 %d 条 (%d 块) %.0fs" %
                  (i, len(rows), wrote, blocks, time.time() - t0), flush=True)
    return {"total": len(rows), "wrote": wrote, "skipped": skipped,
            "dead": dead, "err": err, "blocks": blocks,
            "seconds": round(time.time() - t0, 1)}


def main() -> int:
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")
    argv = sys.argv[1:]
    limit = 50
    if "--limit" in argv:
        limit = int(argv[argv.index("--limit") + 1])
    con = connect(DB)
    rows = pending(con, limit)
    print("待补字幕: %d 条" % len(rows))
    if "--dry" in argv:
        for uid, bv in rows[:10]:
            print("  ", bv)
        return 0
    r = backfill(con, rows)
    print()
    print("补入 %d 条 / %d 块字幕 · 跳过 %d · 稿件失效 %d · 出错 %d · %.0fs" %
          (r["wrote"], r["blocks"], r["skipped"], r["dead"], r["err"], r["seconds"]))
    if r["blocks"]:
        print("下一步：python -m bili_digest.distill.seg_boundary --build --incremental")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())