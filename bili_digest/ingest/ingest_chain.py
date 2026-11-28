#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 chain 发现的条目入库并建立关系

流程：清单 → 抓取 + 提炼（逐条，带冷却）→ 打 tag → 建「共有 tag」边

为什么打 tag 而不是新写一种边：
  「原作者」「搬运者」「选题」在结构上是同一件事 —— 一组条目共有某个标签。
  用 tag 表达 + 一个通用的 shared_tag 边，比给每种关系写一个 builder 更省。
  这与项目的降维原则一致（一个机制覆盖多种关系）。

用法：
  python ingest_chain.py --list austin.txt --limit 5     # 试跑 5 条
  python ingest_chain.py --list austin.txt               # 全部
  python ingest_chain.py --list austin.txt --edges-only  # 只建边（已入库后）
"""

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


import argparse
import json
import sys
import time
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent

from bili_digest.paths import DB  # noqa: E402


def ingest(bv_list: list, tag: str, tag_kind: str, cooldown: int,
           verbose: bool = True, platform: str = "bilibili") -> dict:
    """逐条入库 + 打 tag

    流程（照 discover.py 的模式）：
      ① adapter.fetch_item 取元数据（字段已对齐 upsert_item）
      ② upsert_item 建条目 —— 这一步不能省：item 表是条目的身份，
         只抓内容块而不建条目，会得到「有 tag 没有 item」的孤儿
      ③ step_fetch 抓内容（meta/sub/dm/reply）
      ④ add_tag 打标签
    """
    from bili_digest.schema import core_schema as cs
    from bili_digest.ingest import refine
    from bili_digest.adapters.adapters import BilibiliAdapter
    from bili_digest.schema.core_schema import connect

    # 走注册表而不是直构 —— 同文件 discover.py 已是正确写法，这里是遗漏。
    # 直构 BilibiliAdapter 会绕过 get_adapter 的平台分派，将来接第二个平台时静默拿错。
    from bili_digest.adapters.adapters import get_adapter
    # ★ platform 由调用方传入（2026-11-28）。写死 "bilibili" 正是上面注释警告的
    #   「将来接第二个平台时静默拿错」—— 而这行本身就是那处遗漏。
    adapter = get_adapter(platform)
    con = connect(DB)
    con.row_factory = __import__("sqlite3").Row
    ok = fail = skipped = 0
    outs = []

    for n, bv in enumerate(bv_list, 1):
        print(f"\n  [{n}/{len(bv_list)}] {bv}")
        # 已存在？
        ex = con.execute("SELECT uid FROM item WHERE item_id=?", (bv,)).fetchone()
        if ex:
            uid = ex["uid"]
            print(f"      已存在 {uid}")
            skipped += 1
        else:
            try:
                meta = adapter.fetch_item(bv)
            except Exception as e:
                print(f"      取元数据失败 {type(e).__name__}: {str(e)[:50]}")
                fail += 1
                continue
            # ② 建条目（关键步骤）
            uid = cs.upsert_item(
                con, platform=meta["platform"], item_id=meta["item_id"],
                title=meta.get("title"), url=meta.get("url"),
                author_uid=meta.get("author_uid"),
                author_name=meta.get("author_name"),
                published_at=meta.get("published_at"),
                saved_at=meta.get("saved_at"),
                duration_sec=meta.get("duration_sec"),
                language=meta.get("language"), cover=meta.get("cover"),
                extras={**(meta.get("extras") or {}),
                        "source": "chain", "chain_seed": "BVTestExample"})
            con.commit()
            print(f"      建条目 {uid}")

        # ③ 抓内容
        try:
            good, msg = refine.step_fetch(bv, sources="meta,sub,dm,reply")
            print(f"      抓取: {'ok' if good else '失败'} ({msg})")
        except Exception as e:
            print(f"      抓取异常 {type(e).__name__}: {str(e)[:50]}")

        # ④ 打 tag
        try:
            con.execute(
                "INSERT OR REPLACE INTO tag(item_uid,name,kind,source) "
                "VALUES(?,?,?,?)", (uid, tag, tag_kind, "chain"))
            con.commit()
            print(f"      tag: {tag}")
        except Exception as e:
            print(f"      打 tag 失败 {type(e).__name__}")

        outs.append(uid)
        ok += 1
        if n < len(bv_list):
            time.sleep(cooldown)
    con.close()
    return {"ok": ok, "fail": fail, "skipped": skipped, "uids": outs}


def build_shared_tag(con) -> int:
    """共有 tag 的条目相连

    与 shared_topic 的区别：topic 是 LLM 从内容提炼的（语义），
    tag 是外部赋予的（如「原作者:XX」「搬运者:YY」）。
    两者都值得连边 —— 前者是「内容像」，后者是「来源同一」。

    复杂度同样受 max_pairs 闸门控制（同 shared_topic 的理由）。
    """
    from bili_digest.graph import graph as gp
    from bili_digest.schema import core_schema
    ts = core_schema.now_sec()
    con.execute("DELETE FROM edge WHERE kind='shared_tag'")
    pairs = {}
    rows = con.execute("SELECT name, item_uid FROM tag "
                       "WHERE kind IN ('system','custom')").fetchall()
    by_tag = {}
    for r in rows:
        by_tag.setdefault(r["name"], set()).add(r["item_uid"])
    MAX_PAIRS = 200
    for name, uids in by_tag.items():
        uids = sorted(uids)
        if len(uids) < 2:
            continue
        cnt = 0
        for i in range(len(uids)):
            for j in range(i + 1, len(uids)):
                if cnt >= MAX_PAIRS:
                    break
                a, b = uids[i], uids[j]
                pairs[(a, b)] = (name, 1.0)
                pairs[(b, a)] = (name, 1.0)
                cnt += 1
    for (a, b), (note, w) in pairs.items():
        con.execute("INSERT OR REPLACE INTO edge"
                    "(src,dst,kind,weight,note,updated_at) "
                    "VALUES(?,?,?,?,?,?)", (a, b, "shared_tag", w, note, ts))
    con.commit()
    return len(pairs)


def main() -> int:
    ap = argparse.ArgumentParser(description="把 chain 发现的条目入库并建关系")
    ap.add_argument("--list", required=True, help="BV 号清单（一行一个）")
    ap.add_argument("--tag", default="any_austin", help="打的标签名")
    ap.add_argument("--tag-kind", default="system")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 条（0=全部）")
    ap.add_argument("--cooldown", type=int, default=12, help="每条间隔秒数")
    ap.add_argument("--platform", default="bilibili", help="平台（bilibili / zhihu / ...）")
    ap.add_argument("--edges-only", action="store_true")
    a = ap.parse_args()

    bvs = [x.strip() for x in Path(a.list).read_text(encoding="utf-8").splitlines()
           if x.strip() and not x.startswith("#")]
    if a.limit:
        bvs = bvs[:a.limit]
    print(f"═══ 入库 {len(bvs)} 条（tag={a.tag}）═══")

    if not a.edges_only:
        r = ingest(bvs, a.tag, a.tag_kind, a.cooldown, platform=a.platform)
        print(f"\n  入库完成: 成功 {r['ok']} · 失败 {r['fail']}")

    # 建边
    print(f"\n═══ 建「共有 tag」边 ═══")
    from bili_digest.schema.core_schema import connect
    con = connect(DB)
    con.row_factory = __import__("sqlite3").Row
    n = build_shared_tag(con)
    print(f"  shared_tag  {n} 条")
    from bili_digest.graph import graph as gp
    # 顺带重建同搬运者边（新条目会带出新的搬运者关系）
    n2 = gp.build_same_author(con)
    print(f"  same_author {n2} 条")
    # 「同一次刷到的」—— 按收藏时间邻近聚类后组内连边。
    #
    # ★ 这个函数早就写好了（graph/graph.py:210），docstring 里有实测依据：
    #   310 条有 saved_at 的条目里相邻间隔 30 分钟内 101 对（33%），
    #   切分得 131 个批次，批次内主题高度一致（12 条那批全是 PostgreSQL、
    #   10 条的全是网络协议实测……）。它补的是「跟那个一起看的」这种关联线索，
    #   比「同主题」更强 —— 同主题只是内容相似，同批次是【行为证据】。
    #
    # 但此前零调用点：建边只建了 shared_tag 和 same_author 两种。已补上。
    n3 = gp.build_same_batch(con)
    print(f"  same_batch  {n3} 条")
    con.close()


if __name__ == "__main__":
    main()
