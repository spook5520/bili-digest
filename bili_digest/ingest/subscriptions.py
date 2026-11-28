#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""订阅合集 —— 只同步「我自己订阅的合集」，只做更新提醒，不整季提炼。

用户规则（2026-11-28）：

    「全部合集只保留我自己订阅的合集」
    「不完全提炼合集所有视频，只看订阅合集有无更新提醒我即可」
    「合集只保留必要信息比如所属作者和合集大概是什么类型」

数据来源（2026-11-28 实测，live 账号）：

    GET https://api.bilibili.com/x/v3/fav/folder/collected/list
        ?up_mid=<自己的 mid>&pn=<页>&ps=20&platform=web

    → data.count=104，每项是一个「我收藏/订阅的容器」：
        type=21 且 fid=0    UGC 视频合集订阅（season），102 个
        type=11 且 fid!=0   收藏的收藏夹，2 个 —— 不是合集，本模块不收
    实测同一账号 x/v3/fav/season/list 返回 HTTP 404、
    x/space/fav/season/list 返回 code -400，都不可用；
    x/polymer/web-space/seasons_series_list 只能列某个 UP 自己建的合集，
    不是「我订阅的」。

存储：shelf.db.folder 一行一个订阅合集（列见 bili_shelf.ensure_schema）。

    id              -(1000000 + season_id)（见 source_policy）
    title           合集名
    upper_mid/upper_name  所属作者
    kind            粗略类型（标题关键词启发式，见 rough_kind）
    media_count     接口声明的条数
    mtime           接口给的「合集最后更新时间」—— 更新提醒的判据
    last_total      上次报告时的条数，用来算「新增几条」
    update_seen_at  首次发现更新的时刻；shelf_cli 报告后清空

不写 video、不写 membership：合集里的视频不进库，也不参与提炼。
"""

import json
import os
import sqlite3
import sys
import time
from pathlib import Path

from bili_digest.ingest import bili_shelf as bs
from bili_digest.ingest import source_policy as sp

COLLECTED_LIST_URL = "https://api.bilibili.com/x/v3/fav/folder/collected/list"

# 订阅合集属于「用户自己的账号」，不一定是跑 API 的机器人账号。
# 机器人账号的收藏/订阅不是用户的订阅，所以这里允许单独指定凭据文件：
#   KB_BILI_SUB_ENV=/path/.env.accountA;/path/.env.accountB
# 多个账号用 ; 或 , 分隔；每个文件里读 KB_BILI_SESSDATA / KB_BILI_JCT /
# KB_BILI_DEDEUSERID 三个键。订阅合集按账号取并集，清理也只动本账号的行。
SUB_ENV_KEY = "KB_BILI_SUB_ENV"

# UGC 视频合集。B站 的类型码里 21 同时是「专栏」，但这里判的是
# 「收藏/订阅容器」的类型：type=21 且 fid=0 才是合集订阅；
# 收藏的收藏夹是 type=11 且 fid 非 0（实测 104 项里 102/2 正好这样分开）。
SEASON_TYPE = 21

PAGE_SIZE = 20


def _read_cred_env(path: Path) -> dict:
    """从 env 文件读三件登录态；只认这三个键。"""
    vals = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        vals[k.strip()] = v.strip()
    cred = {"sessdata": vals.get("KB_BILI_SESSDATA", ""),
            "bili_jct": vals.get("KB_BILI_JCT", ""),
            "dedeuserid": vals.get("KB_BILI_DEDEUSERID", "")}
    if not cred["sessdata"]:
        raise SystemExit(f"{path} 里没有 KB_BILI_SESSDATA")
    return cred


def load_subscription_credentials() -> list[dict]:
    """订阅同步用的凭据列表。

    KB_BILI_SUB_ENV 可给一个或多个 env 文件（; 或 , 分隔）；
    不给时用默认登录态（一个账号）。同一 mid 只同步一次。
    """
    raw = os.environ.get(SUB_ENV_KEY)
    if not raw:
        try:
            from bili_digest.ingest.fetcher import _env_file_value
            raw = _env_file_value(SUB_ENV_KEY)
        except Exception:
            raw = None

    creds: list[dict] = []
    if raw:
        for part in raw.replace(",", ";").split(";"):
            path = part.strip()
            if not path:
                continue
            p = Path(path).expanduser()
            if not p.exists():
                raise SystemExit(f"{SUB_ENV_KEY} 指向的文件不存在：{p}")
            creds.append(_read_cred_env(p))
    else:
        creds.append(bs.load_credential())

    out, seen = [], set()
    for cred in creds:
        mid = str(cred.get("dedeuserid") or "")
        if mid in seen:
            continue
        seen.add(mid)
        out.append(cred)
    return out


def _is_season_subscription(item) -> bool:
    """该项是不是「订阅的合集」。

    两个条件缺一不可：type 是 UGC 合集、且 fid 为 0。
    收藏的收藏夹 fid 是它自己的 8 位数字 id，不是 0。
    """
    try:
        fid = int(item.get("fid") or 0)
        kind = int(item.get("type") or 0)
    except (TypeError, ValueError):
        return False
    return kind == SEASON_TYPE and fid == 0 and bool(item.get("id"))


def list_subscribed_seasons(cred: dict, throttle=None,
                            max_pages: int = 0) -> list[dict]:
    """列出我订阅的合集。

    分页到 has_more 为假为止；max_pages>0 时只取前 N 页（试跑用）。
    """
    mid = str(cred.get("dedeuserid") or "").strip()
    if not mid:
        raise SystemExit(
            "同步订阅合集需要登录态里的 DedeUserID：设置 KB_BILI_DEDEUSERID，"
            "或让 .env 里带上它（扫码登录会一起写入）")

    out: list[dict] = []
    seen: set[int] = set()
    page = 1
    while True:
        url = (f"{COLLECTED_LIST_URL}?up_mid={mid}&pn={page}"
               f"&ps={PAGE_SIZE}&platform=web")
        d = bs.request_json(url, cred, throttle=throttle,
                            referer=f"https://space.bilibili.com/{mid}/favlist")
        if d.get("code") != 0:
            raise RuntimeError(
                "取订阅合集失败：code=%s message=%s"
                % (d.get("code"), d.get("message")))
        data = d.get("data") or {}
        for item in data.get("list") or []:
            if not _is_season_subscription(item):
                continue
            sid = int(item["id"])
            if sid in seen:
                continue
            seen.add(sid)
            upper = item.get("upper") or {}
            out.append({
                "season_id": sid,
                "title": str(item.get("title") or "").strip(),
                "intro": str(item.get("intro") or ""),
                "upper_mid": upper.get("mid"),
                "upper_name": str(upper.get("name") or "").strip(),
                "media_count": int(item.get("media_count") or 0),
                "mtime": int(item.get("mtime") or 0),
            })
        if not data.get("has_more") or (max_pages and page >= max_pages):
            break
        page += 1
    return out


# ── 粗略类型 ──
#
# 合集接口不带分区字段，而逐季拉 archives 取 tname 是 102 次额外请求 ——
# 与「只看更新」的目的不成比例。所以这里用标题/简介的关键词表，
# 命中最多的一类胜出，平票取表里靠前的（表序即优先级），全不命中为「其他」。
# 它是近似值，不是 B站 分区，命名就叫 kind 而不是 category。
_KIND_RULES = (
    ("AI", ("ai", "大模型", "llm", "deepseek", "机器学习", "深度学习",
            "神经网络", "生成模型", "gpt", "agent", "提示词", "rag",
            "扩散模型", "torch")),
    ("编程", ("编程", "代码", "开发", "从0", "从零", "入门", "教程", "linux",
             "python", "c++", "java", "c语言", "源码", "驱动", "嵌入式",
             "unity", "着色器", "渲染管线", "git", "算法课", "opencv",
             "manim", "编译", "内核", "框架", "html", "css", "javascript",
             "rom", "编码")),
    ("数学", ("数学", "几何", "概率", "统计", "微积分", "线性代数", "数论")),
    ("电子/硬件", ("电路", "芯片", "电子", "pcb", "单片机", "电源", "快充",
                  "显卡", "硬件", "电脑", "显微镜", "外设", "手柄", "晶体管",
                  "电赛", "电力电子", "半导体", "键鼠")),
    ("网络/安全", ("网络", "wi-fi", "wifi", "openwifi", "路由", "漏洞",
                  "安全", "渗透", "src", "通信", "防火墙", "固件", "逆向",
                  "pwn", "ctf", "hack", "ebpf", "黑产", "骗局")),
    ("游戏", ("游戏", "minecraft", "我的世界", "cs2", "csol", "csgo", "网游",
             "模组", "身法", "滑翔", "彩蛋", "mc", "第一人称")),
    ("音乐", ("音乐", "摇滚", "电音", "乐队", "歌", "mv", "原声", "混音",
             "音mad", "hifi", "风格")),
    ("历史/人文", ("历史", "战争", "人物志", "人物传", "考古", "北洋", "军阀",
                  "红军", "中国", "文化", "传记", "往事", "科技史", "科学史",
                  "数学史", "艺术", "美学", "神秘学", "文明", "典故")),
    ("科普", ("科普", "原理", "科学", "为什么", "百科", "知识", "基础",
             "入门科普", "声学", "医学", "健康", "访谈", "图谱")),
    ("软件/数码", ("软件", "工具", "美化", "windows", "mac", "root", "手机",
                  "安卓", "android", "app", "系统")),
    ("学习/课程", ("论文", "精读", "课程", "公开课", "复习", "考试", "考研")),
)


def rough_kind(title: str, intro: str = "") -> str:
    """合集大概是什么类型 —— 只读标题/简介，不发请求。"""
    text = ((title or "") + " " + (intro or "")).lower()
    best, best_hit = "其他", 0
    for name, words in _KIND_RULES:
        hit = sum(1 for w in words if w in text)
        if hit > best_hit:
            best, best_hit = name, hit
    return best


# ── 同步与更新提醒 ──

def _season_rows(con: sqlite3.Connection) -> dict:
    """folder 表里的合集行，按 folder id 索引（位置取值，不依赖 row_factory）。"""
    rows = con.execute(
        "SELECT id,title,media_count,upper_mid,upper_name,kind,mtime,"
        "last_total,update_seen_at,subscribed,sub_account FROM folder "
        "WHERE id <= ?",
        (sp.SEASON_ID_BASE,)).fetchall()
    return {int(r[0]): {
        "title": r[1], "media_count": r[2], "upper_mid": r[3],
        "upper_name": r[4], "kind": r[5], "mtime": r[6],
        "last_total": r[7], "update_seen_at": r[8], "subscribed": r[9],
        "sub_account": r[10],
    } for r in rows}


def _is_invalid(item: dict) -> bool:
    """B站 会把失效订阅留在列表里（标题「该合集已失效」、无作者、0 条）。"""
    return (not item.get("upper_name")) or ("失效" in (item.get("title") or ""))


def sync_subscribed_seasons(cred: dict, con: sqlite3.Connection,
                            throttle=None, now: int | None = None) -> dict:
    """把「我订阅的合集」同步进 shelf.db，并记下哪些有更新。

    返回 stat：
      subscribed  当前订阅合集数
      new         本次新出现的订阅（第一次见到，不算「更新」）
      updated     有更新的合集（含新增条数），交给提醒层
      removed     被清理的、已不再订阅的合集行
      dead        失效的订阅（仍保留一行，标 kind=已失效，方便用户取消订阅）

    更新判据是接口的 mtime（合集最后更新时间）：
      · 首次见到不报更新 —— 否则第一次同步会把 100 多个合集全报一遍；
      · mtime 比上次记录新 → 置 update_seen_at；若此前已有未报告的更新，
        保留最早的时刻与条数基底，让「新增几条」是累计值；
      · mtime 为 0（老行没有基线 / 失效合集）不判更新。
    """
    now = int(now if now is not None else time.time())
    bs.ensure_schema(con)
    account = str(cred.get("dedeuserid") or "").strip()
    subs = list_subscribed_seasons(cred, throttle)
    have = _season_rows(con)

    stat = {"account": account, "subscribed": 0, "new": 0, "updated": [],
            "removed": 0, "dead": 0, "members_cleared": 0}
    keep: set[int] = set()

    for item in subs:
        sid = item["season_id"]
        fid = sp.seasons_folder_id(sid)
        keep.add(fid)
        prev = have.get(fid)
        invalid = _is_invalid(item)
        kind = "已失效" if invalid else rough_kind(item["title"], item["intro"])

        update_seen = None
        last_total = None
        if prev is not None and not invalid:
            # 没有新更新时，把未报告的标记原样带过去 —— 不能被这次 upsert 清掉，
            # 否则「同步一次就把提醒吞了」。
            update_seen = prev["update_seen_at"]
            last_total = prev["last_total"]
            prev_mtime = int(prev["mtime"] or 0)
            if prev_mtime and item["mtime"] and item["mtime"] > prev_mtime:
                if prev["update_seen_at"]:
                    # 已经有未报告的更新：累计，不要用最新一次把基底抬高。
                    update_seen = prev["update_seen_at"]
                    last_total = (prev["last_total"]
                                  if prev["last_total"] is not None
                                  else prev["media_count"])
                else:
                    update_seen = now
                    last_total = prev["media_count"]
                stat["updated"].append({
                    "season_id": sid,
                    "name": item["title"],
                    "author": item["upper_name"],
                    "kind": kind,
                    "total": item["media_count"],
                    "added": max(0, int(item["media_count"] or 0)
                                 - int(last_total or 0)),
                    "last_updated": item["mtime"],
                })

        con.execute(
            "INSERT INTO folder(id,title,media_count,attr,fav_time,synced_at,"
            "upper_mid,upper_name,kind,mtime,last_total,update_seen_at,"
            "subscribed,sub_account) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,1,?) "
            "ON CONFLICT(id) DO UPDATE SET "
            "title=excluded.title, media_count=excluded.media_count, "
            "upper_mid=excluded.upper_mid, upper_name=excluded.upper_name, "
            "kind=excluded.kind, mtime=excluded.mtime, "
            "last_total=excluded.last_total, "
            "update_seen_at=excluded.update_seen_at, subscribed=1, "
            "sub_account=excluded.sub_account, synced_at=excluded.synced_at",
            (fid, item["title"], item["media_count"], 0, 0, now,
             item["upper_mid"], item["upper_name"], kind, item["mtime"],
             last_total, update_seen, account))
        stat["subscribed"] += 1
        if invalid:
            stat["dead"] += 1
        if prev is None:
            stat["new"] += 1

    # 清理：不再是订阅的合集行（历史上按 UP 全量同步进来的那批），
    # 连同它们的成员关系一起删掉 —— 合集的内容不再进库。
    #
    # ★ 只清「本账号」的行（sub_account 为空的旧行视为历史遗留，一并清）。
    #   订阅关系是账号私有的：换个账号同步不该把别的账号的订阅删掉。
    for fid, row in have.items():
        if fid in keep:
            continue
        owner = str(row.get("sub_account") or "")
        if owner and account and owner != account:
            continue
        con.execute("DELETE FROM membership WHERE folder_id=?", (fid,))
        con.execute("DELETE FROM folder WHERE id=?", (fid,))
        stat["removed"] += 1

    # 订阅合集不装视频：成员关系一律清掉（含保留下来的订阅合集）。
    stat["members_cleared"] = con.execute(
        "DELETE FROM membership WHERE folder_id <= ?",
        (sp.SEASON_ID_BASE,)).rowcount or 0

    con.commit()
    stat["updated"].sort(key=lambda u: -(u.get("last_updated") or 0))
    return stat


def sync_subscribed_accounts(con: sqlite3.Connection, throttle=None,
                             now: int | None = None) -> dict:
    """把配置里所有用户账号的订阅合集同步一遍（并集）。

    一个账号的订阅列表私有，所以有几个账号就要分别问几次；
    每个账号只清自己的行（见 sync_subscribed_seasons）。
    """
    creds = load_subscription_credentials()
    stat = {"accounts": [], "subscribed": 0, "new": 0, "removed": 0,
            "dead": 0, "members_cleared": 0, "updated": []}
    for cred in creds:
        one = sync_subscribed_seasons(cred, con, throttle, now=now)
        stat["accounts"].append({k: one.get(k) for k in
                                 ("account", "subscribed", "new", "removed",
                                  "dead", "members_cleared")})
        for key in ("new", "removed", "dead", "members_cleared"):
            stat[key] += one.get(key) or 0
        stat["updated"].extend(one.get("updated") or [])
    stat["subscribed"] = summary(con)["subscribed"]
    stat["updated"].sort(key=lambda u: -(u.get("last_updated") or 0))
    return stat


def _update_entry(row) -> dict:
    total = int(row[2] or 0)
    last_total = row[7]
    return {
        "season_id": sp.season_id_of(row[0]),
        "name": row[1] or "",
        "author": row[4] or "",
        "kind": row[5] or "其他",
        "total": total,
        "added": (max(0, total - int(last_total))
                  if last_total is not None else None),
        "last_updated": row[6] or 0,
    }


def pending_updates(con: sqlite3.Connection) -> list[dict]:
    """尚未报告过的合集更新（update_seen_at 非空）。"""
    bs.ensure_schema(con)
    rows = con.execute(
        "SELECT id,title,media_count,upper_mid,upper_name,kind,mtime,"
        "last_total,update_seen_at FROM folder "
        "WHERE id <= ? AND update_seen_at IS NOT NULL "
        "ORDER BY update_seen_at DESC, mtime DESC",
        (sp.SEASON_ID_BASE,)).fetchall()
    return [_update_entry(r) for r in rows]


def clear_updates(con: sqlite3.Connection, season_ids=None) -> int:
    """报告成功后清空更新标记；传 season_ids 只清这些。"""
    bs.ensure_schema(con)
    if season_ids is None:
        cur = con.execute(
            "UPDATE folder SET update_seen_at=NULL, last_total=NULL "
            "WHERE id <= ? AND update_seen_at IS NOT NULL",
            (sp.SEASON_ID_BASE,))
    else:
        ids = [sp.seasons_folder_id(s) for s in season_ids]
        if not ids:
            return 0
        marks = ",".join("?" for _ in ids)
        cur = con.execute(
            "UPDATE folder SET update_seen_at=NULL, last_total=NULL "
            "WHERE id IN (%s)" % marks, ids)
    con.commit()
    return cur.rowcount


def summary(con: sqlite3.Connection) -> dict:
    """当前订阅合集的概况（数量 + 类型分布 + 来自哪些账号），给提醒输出用。"""
    bs.ensure_schema(con)
    rows = con.execute(
        "SELECT kind, COUNT(*) FROM folder WHERE id <= ? GROUP BY kind",
        (sp.SEASON_ID_BASE,)).fetchall()
    kinds = {str(k or "其他"): int(n) for k, n in rows}
    accounts = {str(a or "?"): int(n) for a, n in con.execute(
        "SELECT sub_account, COUNT(*) FROM folder WHERE id <= ? "
        "GROUP BY sub_account", (sp.SEASON_ID_BASE,))}
    return {"subscribed": sum(kinds.values()), "kinds": kinds,
            "accounts": accounts}


def list_summary(con: sqlite3.Connection, limit: int = 0) -> list[dict]:
    """当前订阅合集清单（必要信息：作者 / 类型 / 条数 / 标题）。"""
    bs.ensure_schema(con)
    q = ("SELECT id,title,media_count,upper_mid,upper_name,kind,mtime,"
         "last_total,update_seen_at FROM folder WHERE id <= ? "
         "ORDER BY upper_name, title")
    if limit:
        q += " LIMIT %d" % int(limit)
    return [_update_entry(r) for r in con.execute(q, (sp.SEASON_ID_BASE,))]


def main() -> int:
    import argparse
    if sys.platform == "win32":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    ap = argparse.ArgumentParser(
        description="同步「我订阅的合集」并检查更新（只记录更新，不抓整季视频）")
    ap.add_argument("--sync", action="store_true", help="联网刷新订阅列表")
    ap.add_argument("--json", action="store_true", help="机器可读输出")
    ap.add_argument("--list", action="store_true", help="列出当前订阅合集")
    a = ap.parse_args()

    con = bs.connect()
    try:
        stat = None
        if a.sync:
            stat = sync_subscribed_accounts(con, bs.Throttle())
        updates = pending_updates(con)
        info = summary(con)
        rows = list_summary(con) if a.list or not a.json else []
    finally:
        con.close()

    if a.json:
        print(json.dumps({"stat": stat, "summary": info, "updates": updates,
                          "collections": rows}, ensure_ascii=False))
        return 0

    if stat is not None:
        who = "，".join("%s %d 个" % (x.get("account") or "?",
                                     x.get("subscribed") or 0)
                       for x in stat.get("accounts") or [])
        print(f"订阅合集共 {stat['subscribed']} 个（{who}；"
              f"新增 {stat['new']}，清理非订阅 {stat['removed']}，"
              f"失效 {stat['dead']}）")
    print(f"当前跟踪订阅合集 {info['subscribed']} 个："
          + "，".join("%s %d" % (k, v) for k, v in
                      sorted(info["kinds"].items(), key=lambda kv: -kv[1])))
    if updates:
        print("\n有更新：")
        for u in updates:
            extra = "" if u["added"] is None else f"（新增 {u['added']} 条）"
            print(f"  [{u['kind']}] {u['name']}{extra}  — {u['author']}"
                  f"  season={u['season_id']}")
    if a.list:
        print("\n订阅合集清单：")
        for c in rows:
            print(f"  [{c['kind']:<6}] {c['name'][:32]:<34} "
                  f"{c['author'][:12]:<14} {c['total']:>4} 条")
    return 0


if __name__ == "__main__":
    sys.exit(main())
