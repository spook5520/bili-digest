#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
discover —— 搜索视频并自主添加到知识库

对应需求原话：「让他去整理收藏夹，和搜索视频自主添加」

为什么分两段（搜索 → 采纳）：
  搜索结果里混着标题党、搬运、低质内容。直接写入会污染知识库，
  而全自动打分无法判断「这个视频讲得对不对」。
  所以：搜索只产出候选（带序号），采纳由人给一个明确的序号集合。
  采纳之后才是全自动（采集 → 提炼 → 索引），那部分不需要人介入。

与收藏夹的关系：
  采纳的条目 source='discover'，归入「自主添加」收藏夹，
  与真实 B站收藏夹（source='shelf'）区分开，便于日后分辨来源。
"""

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


import json
import sqlite3
import sys
from pathlib import Path
from bili_digest.paths import DB, PLATFORM, item_url

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent

from bili_digest.schema.core_schema import connect, make_uid, now_sec, upsert_item

CAND = paths.HERE / "discover_candidates.json"
SELF_COLLECTION = "自主添加"


# 注：此处原有一个 _duration_sec（把 "12:34" 转成秒）——
# 改成走 adapter 后成了死代码：adapter.search 返回的 duration_sec 已经是秒数
# （由 bili_shelf.dur_to_sec 在那个平台边界处完成转换）。
# 删掉它是为了不留「同一件事的第二处实现」——那是本项目反复踩到的坑。

def do_search(keyword: str, page: int = 1, pages: int = 1) -> list[dict]:
    """调 adapter 的搜索 —— 返回【归一格式】而不是平台原始格式

    为什么改成走 adapter（这是一个「有架构但没走」的实例）：
      adapters.py 早就把平台差异收敛好了（fetch_item / search 都返回
      platform / item_id / author_uid / duration_sec / extras 这套统一字段），
      而本文件此前【绕过它】直接调 bili_shelf.search_video，拿到的是 B站 原始
      格式 —— 于是下游全部写成 r.get("bvid") / r.get("mid") / r.get("play")。

      后果：本文件是【平台耦合】的。适配第二个平台时，抓取层可以新增一个
      fetcher 就完事，但这里要逐处改名（而且 duration 的形态也从 "12:34"
      变成秒数）—— 正是「有架构却没用上」的那种漏。
      （项目里同型的例子：sync_derived 有幂等的名义却每次重建、
        discover 这里有 adapter 却直接读原始字段。）

    归一后的字段：platform / item_id / title / url / author_uid /
    author_name / published_at / duration_sec / extras{play,danmaku,...}
    """
    from bili_digest.adapters.adapters import get_adapter
    ad = get_adapter(PLATFORM)
    out = []
    for p in range(page, page + pages):
        res = ad.search(keyword, page=p)
        out.extend(res)
        if not res:
            break
    return out


def do_following(per_up: int = 10, max_ups: int = 50,
                 con=None) -> list[dict]:
    """从【关注的 UP】发现新内容 —— 主动汲取

    与 do_search 的区别：
      --keyword    「我知道要找什么」（主动去搜）
      本函数        「我关注的这些人出了什么新东西」（让源头来找我）

    产出仍是【候选】而不是直接入库，理由与搜索一样（见模块说明）：
    一个 UP 的投稿里也有标题党与低质内容，该由人过一眼。

    只取库里【还没有】的条目 —— 否则每次跑都会把已入库的重新列一遍。
    """
    from bili_digest.adapters.adapters import get_adapter

    ad = get_adapter(PLATFORM)
    fw = ad.list_followings(limit=max_ups)
    if not fw:
        print("  关注列表为空或取不到（检查 KB_BILI_DEDEUSERID）")
        return []
    print(f"  关注 {len(fw)} 个 UP，逐个取最近 {per_up} 条投稿…")

    from bili_digest.schema.core_schema import connect as _cs
    own = con is None
    c = con or _cs(DB)
    have = {r[0] for r in c.execute("SELECT item_id FROM item")}
    if own:
        c.close()

    rows, sampled = [], 0
    for u in fw:
        ups = ad.list_uploads(u["author_uid"], page=1)[:per_up]
        sampled += len(ups)
        for v in ups:
            if v.get("item_id") and v["item_id"] not in have:
                v = dict(v)
                v["found_via"] = f"关注:{u.get('author_name') or u['author_uid']}"
                rows.append(v)
        if rows:
            print(f"    {u.get('author_name') or u['author_uid']}: "
                  f"投稿 {len(ups)} 条，其中新 {len([x for x in rows if x.get('author_uid') == u['author_uid']])} 条")
    print(f"  采样 {sampled} 条投稿 → 库里没有的 {len(rows)} 条")
    return rows


def save_candidates(keyword: str, rows: list[dict]) -> Path:
    data = {"keyword": keyword, "at": now_sec(), "rows": rows}
    CAND.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                    encoding="utf-8")
    return CAND


def load_candidates() -> dict:
    if not CAND.exists():
        return {}
    try:
        return json.loads(CAND.read_text(encoding="utf-8"))
    except Exception:
        return {}


def show_candidates(data: dict, mark_blocked: bool = True):
    rows = data.get("rows") or []
    if not rows:
        print("  没有候选")
        return
    print(f"  关键词「{data.get('keyword')}」  共 {len(rows)} 条候选\n")
    print(f"  {'#':>3}  {'时长':>7}  {'播放':>9}  {'UP':<14} 标题")
    print("  " + "-" * 78)
    blocked_ids = set()
    if mark_blocked:
        try:
            from bili_digest.schema.core_schema import load_blocklist, is_blocked
            con = connect(DB)
            rules = load_blocklist(con)
            for r in rows:
                hit, _ = is_blocked(rules, item_id=r.get("item_id", ""),
                                    author_uid=str(r.get("author_uid") or ""),
                                    text=r.get("title", ""))
                if hit:
                    blocked_ids.add(r.get("item_id"))
            con.close()
        except Exception:
            pass
    for i, r in enumerate(rows, 1):
        # duration_sec 是秒数（adapter 归一后的形态），展示时转成 mm:ss
        _d = r.get("duration_sec")
        dur = f"{int(_d)//60}:{int(_d)%60:02d}" if _d else ""
        play = (r.get("extras") or {}).get("play") or 0
        flag = "  [已屏蔽]" if r.get("item_id") in blocked_ids else ""
        print(f"  {i:>3}  {str(dur):>7}  {play:>9,}  "
              f"{str(r.get('author_name'))[:14]:<14} {str(r.get('title'))[:40]}{flag}")
    print(f"\n  采纳：python discover.py --adopt 1,3,5   （或 --adopt-all）")


def do_adopt(indices: list[int], data: dict, refine_after: bool = False,
             limit: int = None, con: sqlite3.Connection = None) -> dict:
    """把候选写入知识库

    con 为 None 时自建连接并负责关闭；传入时由调用方负责
    （kb.py 已建好连接，避免同一进程开两个连接）。
    """
    rows = data.get("rows") or []
    if not rows:
        return {"error": "没有候选，先跑 --keyword 搜索"}

    if limit:
        rows = rows[:limit]
    picked = []
    for i in indices:
        if 1 <= i <= len(rows):
            picked.append(rows[i - 1])
    if not picked:
        return {"error": f"序号无效（候选 1~{len(rows)}）"}

    own_con = con is None
    if own_con:
        con = connect(DB)
    con.row_factory = sqlite3.Row

    # 建「自主添加」收藏夹
    cid = make_uid(PLATFORM, "self:" + SELF_COLLECTION)
    con.execute("""
        INSERT INTO collection(id,platform,name,total,extras,synced_at)
        VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
            total=excluded.total, synced_at=excluded.synced_at
    """, (cid, PLATFORM, SELF_COLLECTION, len(picked),
          json.dumps({"source": "discover", "keyword": data.get("keyword")}),
          now_sec()))

    added, skipped = 0, 0
    for r in picked:
        bvid = r.get("item_id")
        if not bvid:
            continue
        exists = con.execute("SELECT uid FROM item WHERE item_id=?", (bvid,)).fetchone()
        if exists:
            uid = exists["uid"]
            skipped += 1
        else:
            uid = upsert_item(
                con, platform=PLATFORM, item_id=bvid,
                title=r.get("title"),
                url=item_url(PLATFORM, bvid),
                author_uid=str(r.get("author_uid") or "") or None,
                author_name=r.get("author_name"),
                published_at=r.get("published_at"),
                saved_at=now_sec(),
                duration_sec=r.get("duration_sec"),
                extras={"play": (r.get("extras") or {}).get("play"),
                        "danmaku_count": (r.get("extras") or {}).get("danmaku"),
                        "desc": (r.get("extras") or {}).get("description"),
                        "tags": (r.get("extras") or {}).get("search_tag"),
                        "source": "discover", "keyword": data.get("keyword")})
            added += 1
        con.execute("""
            INSERT INTO collection_member(collection_id,item_uid,added_at)
            VALUES(?,?,?) ON CONFLICT(collection_id,item_uid) DO UPDATE SET
                added_at=excluded.added_at
        """, (cid, uid, now_sec()))

    con.commit()
    if own_con:
        con.close()

    r = {"adopted": len(picked), "new": added, "existing": skipped}
    if refine_after:
        from bili_digest.ingest import refine as _rf
        print(f"\n  开始提炼…")
        r["refine"] = _rf.refine(limit=len(picked), order="saved")
    return r


def add_cli_args(p, *, with_db: bool = True) -> None:
    """声明 CLI 参数；kb.py 复用此定义，保证两边一致"""
    if with_db:
        p.add_argument("--db", default=str(DB))
    p.add_argument("--keyword", help="搜索关键词（联网）")
    p.add_argument("--from-following", action="store_true",
                   help="从关注的 UP 发现新内容（主动汲取；不自动采纳）")
    p.add_argument("--per-up", type=int, default=10,
                   help="--from-following 时每个 UP 取最近 N 条")
    p.add_argument("--max-ups", type=int, default=50,
                   help="--from-following 时最多看前 N 个关注的 UP")
    p.add_argument("--pages", type=int, default=1, help="搜索页数，每页约 20 条")
    p.add_argument("--list", action="store_true", help="显示上次搜索的候选")
    p.add_argument("--adopt", help="采纳指定序号，如 1,3,5")
    p.add_argument("--adopt-all", action="store_true", help="采纳全部候选")
    p.add_argument("--limit", type=int, help="adopt-all 时只取前 N 条")
    p.add_argument("--refine", action="store_true", help="采纳后立即采集+提炼")
    return p


def run(a, con=None) -> dict:
    """业务逻辑（kb.py 与独立入口共用）"""
    # ── WIP 限制 ──
    #
    # 依据 arscontexta 的 behavioral anti-patterns 方法论：
    #   PKM 系统的失败不在工具而在行为模式，而是【结构性】解法 ——
    #   「WIP limits force processing over accumulation」（inbox 满了就只能处理）
    #   「hook enforcement guarantees quality while instruction enforcement
    #     merely suggests it」（强制 vs 建议）
    #
    # 放在这里而不是每个子命令里：discover 是「主动找新内容」的入口
    # （搜索 → 候选 → 采纳），也就是收藏癖最容易发作的地方。
    #
    # 只接这一个入口。同时接多个入口（chain/pursue/import）属于
    # over-engineering —— 用更多机制表达同一个简单意图。
    try:
        from bili_digest.schema.core_schema import backlog_gate, connect as _cs_connect
        from bili_digest.paths import DB as _DB
        _c = con or _cs_connect(_DB)
        _pass = False
        # ★ 例外：这次搜索是【为某个开放问题找答案】时放行。
        #
        # 护栏的本意是「别囤积」，但「我有个问题，去找能回答它的内容」不是囤积 ——
        # 它恰恰是「输出决定输入」的正常运转。不加这个例外，两条路会同时堵死：
        #   · batch_refine --order value  抓的是标题碰巧相关的那几条（空壳标题
        #     往往与内容无关，实测一条都没命中）
        #   · discover --keyword          被护栏拦下
        # 用户因此无法为自己的问题去找任何新内容 —— 这才是真断点。
        if getattr(a, "keyword", None):
            try:
                from bili_digest.quality import agenda as _ag
                _ktok = _ag._content_tokens(_c, a.keyword)
                for _qid, _q in _ag.open_questions(_c):
                    if _ktok & _ag._content_tokens(_c, _q):
                        _pass = True
                        print(f"  ✓ 放行：搜索词与开放问题 #{_qid}「{_q[:28]}」相关"
                              f" —— 这是有目的地找，不是囤积")
                        break
            except Exception:
                pass
        # ★ 第二个例外，也是更基本的那个：搜索与「挑几条采纳」都是【消费】，
        #   不是囤积。护栏要挡的是批量 —— 导入整个收藏夹、adopt-all 那种
        #   「一次把候选全收下」的动作。原来只放行「搜索词撞上开放问题」的情形，
        #   于是任何不在问题池里的查询都被挡死：实测「/i Docker」直接返回护栏文本，
        #   用户看到的不是候选，是警告 —— 站内搜索因此等于不存在，
        #   搜索与入库看起来是两件事，其实是后一件被闸拦了。
        bulk = bool(getattr(a, "adopt_all", False))
        if not bulk:
            _pass = True
        if not _pass:
            backlog_gate(_c, "搜索发现新内容")
    except SystemExit:
        raise
    except Exception:
        pass      # gate 本身不该因为数据库异常而挡住主流程

    if getattr(a, "from_following", False):
        rows = do_following(per_up=a.per_up, max_ups=a.max_ups, con=con)
        save_candidates("关注UP", rows)
        show_candidates({"keyword": "关注UP", "rows": rows})
        return {"found": len(rows)}
    if a.keyword:
        print(f"  搜索「{a.keyword}」…")
        rows = do_search(a.keyword, pages=a.pages)
        save_candidates(a.keyword, rows)
        show_candidates({"keyword": a.keyword, "rows": rows})
        return {"found": len(rows)}
    if a.list:
        data = load_candidates()
        if not data:
            print("  还没有候选，先跑 --keyword <关键词>")
            return {"found": 0}
        show_candidates(data)
        return {"found": len(data.get("rows") or [])}
    if a.adopt or a.adopt_all:
        data = load_candidates()
        if a.adopt_all:
            n = len(data.get("rows") or [])
            if a.limit:
                n = min(n, a.limit)
            idx = list(range(1, n + 1))
        else:
            try:
                idx = [int(x.strip()) for x in a.adopt.split(",") if x.strip()]
            except ValueError:
                raise SystemExit("--adopt 格式应为 1,3,5")
        r = do_adopt(idx, data, refine_after=a.refine, con=con)
        print(f"\n  采纳结果：{json.dumps(r, ensure_ascii=False, default=str)}")
        # 采纳后必须重新分级，否则新条目没有 tier、进不了提炼队列
        if con is not None:
            try:
                from bili_digest.quality import lifecycle as _lc
                _lc.sweep(con, apply=True)
                con.commit()
            except Exception as e:
                print(f"  [!] 重新分级失败（继续）: {type(e).__name__}: {str(e)[:60]}")
        return r
    print("  用法：--keyword <词> | --list | --adopt 1,3 | --adopt-all [--refine]")
    return {}


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="搜索视频并自主添加到知识库")
    add_cli_args(ap)
    a = ap.parse_args(argv)
    run(a)


if __name__ == "__main__":
    main()
