#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bili-shelf —— B站收藏夹同步、搜索添加、AI 整理

定位：BiliShelf（浏览器扩展）管「收藏关系」，本模块管「内容」。
      BiliShelf 有 UI、标签、标题检索；这里补它没有的部分：
      节流安全的批量同步 + AI 两阶段整理 + 搜索自主添加 + 接内容级 RAG。

节流策略吸收自 TLRKFXE/BiliShelf 的 favorites-sync-throttle：
  · 瞬时失败：指数退避 2s 起（2^attempt），封顶 5min，抖动 0.75~1.25
  · 风控命中：15min 起（2^riskCount，最多翻 3 次），封顶 2h，抖动 0.9~1.1
  · 压力自适应：收藏夹越大 / 响应越慢 → 页间隔越长
  · 冷却：每处理 N 个视频强制休息
  · 断点续传：同步进度落盘，中断后从上次位置继续

AI 整理同样吸收其两阶段设计：
  · 阶段1 生成分类体系（每类带 include/exclude 边界描述）
  · 阶段2 逐视频归类（带 confidence 与 reason）
  · 低置信度 → __review__ 待审夹，不污染主结构
  · 先出方案，确认后事务应用，并保留 undo 快照

用法：
  python bili_shelf.py folders                     列出收藏夹
  python bili_shelf.py sync [--folder ID] [--all]  同步收藏夹到本地库
  python bili_shelf.py search "关键词" [--min-play N] [--min-dur S]
  python bili_shelf.py add --folder ID --bv BV1xxx 收藏视频
  python bili_shelf.py organize --folder ID         AI 整理（出方案）
  python bili_shelf.py organize --folder ID --apply-方案 FILE
  python bili_shelf.py stats                        本地库统计
"""

import argparse
import hashlib
import json
import os
import random
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from paths import SHELF_DB as DB_PATH

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

BASE_DIR = Path(__file__).parent
STATE_PATH = BASE_DIR / "shelf-state.json"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

# ─────────────── 登录态来源 ───────────────
# 三种显式来源，不做自动扫描：
#
#   1) --sessdata <值>           直接给 SESSDATA
#   2) KB_BILI_SESSDATA 环境变量  同上，便于脚本/CI
#   3) KB_BILI_HIVE 环境变量      指向客户端的 account.hive，内部解析出 SESSDATA
#
# 为什么不做「自动查找客户端数据目录」：
#   · 各家客户端存的格式不同（hive / cookie 数据库 / 明文 json），
#     写死一种等于只为那一种客户端服务 —— 对别人没用；
#   · 扫 AppData 之类的目录树是在枚举用户其它应用的数据，越界且慢。
# 所以让使用者显式告诉我登录态在哪，而不是我去猜。
BILI_HIVE_ENV = "KB_BILI_HIVE"
BILI_SESSDATA_ENV = "KB_BILI_SESSDATA"
DEBUG = False

# ── 节流参数（吸收 BiliShelf，按秒计便于阅读）──
RETRY_BASE_MS = 2_000          # 瞬时重试基数
RETRY_MAX_MS = 300_000         # 瞬时重试封顶 5min
RISK_BASE_MS = 15 * 60_000     # 风控退避基数 15min
RISK_MAX_MS = 2 * 60 * 60_000  # 风控退避封顶 2h
REVIEW_FOLDER_KEY = "__review__"


def dbg(msg: str) -> None:
    if DEBUG:
        print(f"[dbg] {msg}", file=sys.stderr)


# ─────────────────────── 凭证 ───────────────────────
def load_credential(explicit: str | None = None) -> dict:
    """取得登录态 —— 来源显式指定，不自动扫描

    优先级：explicit 参数 → KB_BILI_HIVE → KB_BILI_SESSDATA。
    解析逻辑与 bili_digest 共用（同一套 hive 格式）。
    """
    import bili_digest as _bd
    import os

    if explicit:
        return {"sessdata": explicit, "bili_jct": "", "dedeuserid": ""}

    src = os.environ.get(BILI_HIVE_ENV)
    if src:
        hive = Path(src).expanduser()
        if not hive.exists():
            raise SystemExit(f"{BILI_HIVE_ENV} 指向的文件不存在：{hive}")
        return _bd._parse_hive(hive)

    sess = os.environ.get(BILI_SESSDATA_ENV)
    if sess:
        return {"sessdata": sess, "bili_jct": "", "dedeuserid": ""}

    raise SystemExit(
        "未提供登录态。三种方式任选：\n"
        "  1) 命令行加 --sessdata <你的 SESSDATA>\n"
        f"  2) export {BILI_SESSDATA_ENV}=<你的 SESSDATA>\n"
        f"  3) export {BILI_HIVE_ENV}=/path/to/account.hive"
        "（用客户端的话，指向它的登录态文件）")


def cookie(cred: dict) -> str:
    p = [f"SESSDATA={cred['sessdata']}"]
    if cred.get("bili_jct"):
        p.append(f"bili_jct={cred['bili_jct']}")
    if cred.get("dedeuserid"):
        p.append(f"DedeUserID={cred['dedeuserid']}")
    return "; ".join(p)


# ─────────────────────── 节流器（核心，吸收 BiliShelf）───────────────────────
class Throttle:
    """自适应节流：保证 1076 个视频的批量同步不被风控"""

    def __init__(self):
        self.pages_fetched = 0
        self.videos_processed = 0
        self.slow_streak = 0
        self.last_ms = 0
        self.risk_count = 0
        self.attempt = 0

    # ── 压力自适应间隔 ──
    def page_gap_ms(self, folder_media_count: int) -> int:
        """页间隔：收藏夹越大、响应越慢 → 等越久

        基线 600ms；每 200 个视频 +320ms；连续慢响应每次 +500ms。
        """
        base = 600
        base += min(folder_media_count // 200, 6) * 320
        base += self.slow_streak * 500
        return int(base * random.uniform(0.85, 1.15))

    def folder_gap_ms(self) -> int:
        """收藏夹之间额外停顿"""
        return int(random.uniform(1_800, 3_200))

    def cooldown_policy(self) -> tuple[int, int]:
        """返回 (每处理多少视频冷却一次, 冷却毫秒)"""
        if self.videos_processed < 200:
            return (200, 22_000)
        if self.videos_processed < 800:
            return (150, 35_000)
        return (100, 50_000)

    # ── 退避策略 ──
    def transient_delay_ms(self, retry_after: int | None = None) -> int:
        if retry_after and retry_after > 0:
            return retry_after
        exp = min(RETRY_BASE_MS * (2 ** min(self.attempt, 20)), RETRY_MAX_MS)
        return int(exp * random.uniform(0.75, 1.25))

    def risk_delay_ms(self) -> int:
        """风控退避：15min 起，riskCount 每次翻倍，封顶 2h"""
        base = min(RISK_BASE_MS * (2 ** min(self.risk_count, 3)), RISK_MAX_MS)
        return int(base * random.uniform(0.90, 1.10))

    def note_response(self, ms: int) -> None:
        self.last_ms = ms
        # 响应超过 1.5s 视为慢，累计压力
        if ms > 1500:
            self.slow_streak = min(self.slow_streak + 1, 6)
        else:
            self.slow_streak = max(0, self.slow_streak - 1)

    def note_success(self) -> None:
        """成功后退避降级（BiliShelf: resolveSuccessfulRetryAttempt = attempt-1）"""
        self.attempt = max(0, self.attempt - 1)


def request_json(url: str, cred: dict, method: str = "GET", data: dict | None = None,
                 throttle: Throttle | None = None, retries: int = 3) -> dict:
    """带节流与重试的请求

    重试区分两类（这是 BiliShelf 的关键设计）：
      风控（code -412 / 412 / 消息含"风控"）→ 长退避，risk_count 累加
      瞬时（网络抖动、5xx）              → 指数退避
    """
    body = urllib.parse.urlencode(data).encode() if data else None
    for attempt in range(1, retries + 1):
        if throttle:
            throttle.attempt = attempt
        t0 = time.time()
        try:
            req = urllib.request.Request(url, data=body, method=method)
            req.add_header("User-Agent", UA)
            req.add_header("Referer", "https://www.bilibili.com/")
            req.add_header("Cookie", cookie(cred))
            if body:
                req.add_header("Content-Type", "application/x-www-form-urlencoded")
            with urllib.request.urlopen(req, timeout=30) as r:
                payload = json.loads(r.read().decode("utf-8"))
            ms = int((time.time() - t0) * 1000)
            if throttle:
                throttle.note_response(ms)

            code = payload.get("code", 0)
            msg = str(payload.get("message", ""))
            if code == 0:
                if throttle:
                    throttle.note_success()
                return payload

            riskish = (code in (-412, -352, -509, 412)
                       or "风控" in msg or "risk" in msg.lower()
                       or "频繁" in msg)
            if riskish and throttle:
                throttle.risk_count += 1
                wait = throttle.risk_delay_ms()
                print(f"  [!] 命中风控（code={code} {msg}），"
                      f"第 {throttle.risk_count} 次，等待 {wait/1000:.0f}s")
                time.sleep(wait / 1000)
            elif attempt < retries:
                wait = throttle.transient_delay_ms() if throttle else 2000 * attempt
                dbg(f"code={code} {msg} → 退避 {wait}ms 后重试")
                time.sleep(wait / 1000)
            else:
                return payload
        except urllib.error.HTTPError as e:
            ms = int((time.time() - t0) * 1000)
            if throttle:
                throttle.note_response(ms)
            if e.code in (412, 429) and throttle:
                throttle.risk_count += 1
                wait = throttle.risk_delay_ms()
                print(f"  [!] HTTP {e.code}，第 {throttle.risk_count} 次，"
                      f"等待 {wait/1000:.0f}s")
                time.sleep(wait / 1000)
            elif attempt < retries:
                wait = throttle.transient_delay_ms() if throttle else 2000 * attempt
                dbg(f"HTTP {e.code} → 退避 {wait}ms")
                time.sleep(wait / 1000)
            else:
                raise
        except Exception as e:
            if attempt < retries:
                wait = throttle.transient_delay_ms() if throttle else 2000 * attempt
                dbg(f"{type(e).__name__} → 退避 {wait}ms")
                time.sleep(wait / 1000)
            else:
                raise
    return {"code": -1, "message": "重试耗尽"}


# ─────────────────────── 本地库 ───────────────────────
def connect() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH)
    con.executescript("""
        CREATE TABLE IF NOT EXISTS folder (
            id          INTEGER PRIMARY KEY,
            title       TEXT,
            media_count INTEGER,
            attr        INTEGER,
            fav_time    INTEGER,
            synced_at   INTEGER
        );
        CREATE TABLE IF NOT EXISTS video (
            bvid      TEXT PRIMARY KEY,
            title     TEXT,
            intro     TEXT,
            upper_mid INTEGER,
            upper     TEXT,
            fav_time  INTEGER,
            pubtime   INTEGER,
            duration  INTEGER,
            play      INTEGER,
            danmaku   INTEGER,
            cover     TEXT,
            attr      INTEGER,
            type      INTEGER,
            fetched_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS membership (
            folder_id INTEGER,
            bvid      TEXT,
            fav_time  INTEGER,
            PRIMARY KEY (folder_id, bvid)
        );
        CREATE INDEX IF NOT EXISTS idx_mem_folder ON membership(folder_id);
        CREATE INDEX IF NOT EXISTS idx_mem_bvid ON membership(bvid);
        CREATE INDEX IF NOT EXISTS idx_video_upper ON video(upper_mid);
    """)
    return con


def save_progress(done: dict) -> None:
    STATE_PATH.write_text(json.dumps(done, ensure_ascii=False), encoding="utf-8")


def load_progress() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


# ─────────────────────── 收藏夹 ───────────────────────
def list_folders(cred: dict, throttle: Throttle) -> list[dict]:
    uid = cred.get("dedeuserid")
    d = request_json(
        f"https://api.bilibili.com/x/v3/fav/folder/created/list-all?up_mid={uid}",
        cred, throttle=throttle)
    if d.get("code") != 0:
        raise SystemExit(f"取收藏夹失败：{d.get('code')} {d.get('message')}")
    return (d.get("data") or {}).get("list") or []


def do_folders(cred: dict) -> None:
    th = Throttle()
    folders = list_folders(cred, th)
    con = connect()
    for f in folders:
        con.execute(
            "INSERT INTO folder(id,title,media_count,attr,fav_time,synced_at) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
            "title=excluded.title, media_count=excluded.media_count, attr=excluded.attr",
            (f["id"], f["title"], f.get("media_count", 0), f.get("attr", 0),
             f.get("fav_time", 0), 0))
    con.commit()
    print(f"共 {len(folders)} 个收藏夹：")
    for f in folders:
        priv = "私密" if f.get("attr", 0) & 2 else "公开"
        print(f"  {f['id']:<12} {f['title'][:24]:<26} {f.get('media_count',0):>5} 个  {priv}")
    con.close()


def sync_folder(cred: dict, con: sqlite3.Connection, folder: dict,
                throttle: Throttle, start_page: int = 1, max_pages: int = 0) -> int:
    """同步单个收藏夹（分页 + 压力自适应 + 冷却 + 断点续传）

    返回处理到的页码。
    """
    fid, fname = folder["id"], folder["title"]
    total = folder.get("media_count", 0)
    ps = 20
    page = start_page
    got = 0
    last_page = max(1, (total + ps - 1) // ps)

    while True:
        if max_pages and page > max_pages:
            print(f"    （达 --max-pages {max_pages}，暂停）")
            break
        url = (f"https://api.bilibili.com/x/v3/fav/resource/list"
               f"?media_id={fid}&pn={page}&ps={ps}&platform=web&order=mtime")
        d = request_json(url, cred, throttle=throttle)
        if d.get("code") != 0:
            print(f"    第 {page} 页失败：{d.get('code')} {d.get('message')}")
            break
        data = d.get("data") or {}
        medias = data.get("medias") or []
        if not medias:
            break

        for m in medias:
            bvid = m.get("bvid")
            if not bvid or m.get("title") == "已失效视频":
                continue
            up = m.get("upper") or {}
            ci = m.get("cnt_info") or {}
            con.execute(
                "INSERT INTO video(bvid,title,intro,upper_mid,upper,fav_time,pubtime,"
                "duration,play,danmaku,cover,attr,type,fetched_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(bvid) DO UPDATE SET title=excluded.title, "
                "intro=excluded.intro, upper=excluded.upper, "
                "cover=excluded.cover, play=excluded.play, danmaku=excluded.danmaku, "
                "fetched_at=excluded.fetched_at",
                (bvid, m.get("title"), m.get("intro"), up.get("mid"), up.get("name"),
                 m.get("fav_time"), m.get("pubtime"), m.get("duration"),
                 ci.get("play", 0), ci.get("danmaku", 0), m.get("cover"),
                 m.get("attr", 0), m.get("type", 0), int(time.time())))
            con.execute(
                "INSERT OR REPLACE INTO membership(folder_id,bvid,fav_time) "
                "VALUES(?,?,?)", (fid, bvid, m.get("fav_time", 0)))
            got += 1
            throttle.videos_processed += 1

            # 冷却检查（BiliShelf 的 cooldown policy）
            threshold, delay = throttle.cooldown_policy()
            if throttle.videos_processed % threshold == 0:
                print(f"    [冷却] 已处理 {throttle.videos_processed} 个，"
                      f"休息 {delay/1000:.0f}s")
                con.commit()
                time.sleep(delay / 1000)

        con.commit()
        throttle.pages_fetched += 1
        prog = load_progress()
        prog[str(fid)] = page
        save_progress(prog)

        print(f"    第 {page}/{last_page} 页  +{len(medias)}  "
              f"（本次累计 {got}）")

        if page >= last_page:
            break
        page += 1
        gap = throttle.page_gap_ms(total)
        time.sleep(gap / 1000)

    return page


def do_sync(cred: dict, folder_ids: list[int] | None, resume: bool = True,
            max_pages: int = 0) -> None:
    th = Throttle()
    con = connect()
    folders = list_folders(cred, th)

    if folder_ids:
        folders = [f for f in folders if f["id"] in folder_ids]
    if not folders:
        raise SystemExit("没有匹配的收藏夹")

    done = load_progress() if resume else {}
    total_new = 0
    for i, f in enumerate(folders, 1):
        start = (done.get(str(f["id"]), 0) + 1) if resume and done.get(str(f["id"])) else 1
        print(f"\n[{i}/{len(folders)}] {f['title']}  "
              f"({f.get('media_count',0)} 个)"
              + (f"  从第 {start} 页续传" if start > 1 else ""))
        before = con.execute("SELECT COUNT(*) FROM membership WHERE folder_id=?",
                             (f["id"],)).fetchone()[0]
        sync_folder(cred, con, f, th, start_page=start, max_pages=max_pages)
        after = con.execute("SELECT COUNT(*) FROM membership WHERE folder_id=?",
                            (f["id"],)).fetchone()[0]
        total_new += after - before
        con.execute("UPDATE folder SET synced_at=? WHERE id=?", (int(time.time()), f["id"]))
        con.commit()
        done[str(f["id"])] = 0            # 完成后重置进度
        save_progress(done)

        if i < len(folders):
            gap = th.folder_gap_ms()
            dbg(f"收藏夹间隔 {gap}ms")
            time.sleep(gap / 1000)

    print(f"\n同步完成：新增/更新 {total_new} 条收藏关系")
    print(f"本地库：{con.execute('SELECT COUNT(*) FROM video').fetchone()[0]} 个视频")
    print(f"风控累计：{th.risk_count} 次")
    con.close()


# ─────────────────────── 搜索 ───────────────────────
def search_video(cred: dict, keyword: str, page: int = 1,
                 throttle: Throttle | None = None) -> list[dict]:
    """搜索视频（用 wbi 接口，实测无签名也可用；退到旧接口会 412）"""
    q = urllib.parse.quote(keyword)
    url = (f"https://api.bilibili.com/x/web-interface/wbi/search/type"
           f"?search_type=video&keyword={q}&page={page}")
    d = request_json(url, cred, throttle=throttle)
    if d.get("code") != 0:
        dbg(f"搜索失败 {d.get('code')} {d.get('message')}")
        return []
    out = []
    for v in (d.get("data") or {}).get("result") or []:
        out.append({
            "bvid": v.get("bvid"),
            "title": re.sub(r"<[^>]+>", "", v.get("title", "")),
            "author": v.get("author"),
            "mid": v.get("mid"),
            "duration": v.get("duration"),          # "12:34" 形式
            "play": v.get("play"),
            "danmaku": v.get("video_review"),
            "pubdate": v.get("pubdate"),
            "description": re.sub(r"<[^>]+>", "", v.get("description", "")),
            "tag": v.get("tag"),
        })
    return out


def dur_to_sec(s) -> int:
    if isinstance(s, int):
        return s
    if not s:
        return 0
    parts = [int(x) for x in str(s).split(":") if x.isdigit()]
    sec = 0
    for p in parts:
        sec = sec * 60 + p
    return sec


def do_search(cred: dict, keyword: str, pages: int = 1,
              min_play: int = 0, min_dur: int = 0, max_dur: int = 0,
              limit: int = 20) -> None:
    th = Throttle()
    hits = []
    for p in range(1, pages + 1):
        hits += search_video(cred, keyword, p, th)
        if p < pages:
            time.sleep(th.page_gap_ms(0) / 1000)

    if not hits:
        print("无结果")
        return

    print(f"「{keyword}」共 {len(hits)} 条原始结果")
    kept = []
    for h in hits:
        sec = dur_to_sec(h["duration"])
        h["sec"] = sec
        if min_play and (h["play"] or 0) < min_play:
            continue
        if min_dur and sec < min_dur:
            continue
        if max_dur and sec > max_dur:
            continue
        kept.append(h)

    print(f"过滤后 {len(kept)} 条（播放≥{min_play} 时长 {min_dur}~{max_dur or '∞'}s）：\n")
    for i, h in enumerate(kept[:limit], 1):
        m, s = divmod(h["sec"], 60)
        print(f"  [{i:>2}] {h['bvid']:<14} {m:>3}:{s:02d}  "
              f"{h['play']:>8}播放  {h['author'][:14] if h['author'] else '':<16}")
        print(f"       {h['title'][:60]}")

    out = BASE_DIR / f"search-{hashlib.md5(keyword.encode()).hexdigest()[:8]}.json"
    out.write_text(json.dumps(kept, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n结果已存：{out.name}")
    print("下一步：python bili_shelf.py add --folder <ID> --from-search " + out.name)


# ─────────────────────── 收藏操作 ───────────────────────
def do_add(cred: dict, folder_id: int, bvids: list[str]) -> None:
    """批量收藏（POST /x/v3/fav/resource/deal，需 csrf=bili_jct）"""
    if not cred.get("bili_jct"):
        raise SystemExit("缺少 bili_jct，无法执行收藏（写操作需要 csrf）")
    th = Throttle()
    ok, fail = 0, []
    for i, bv in enumerate(bvids, 1):
        d = request_json(
            "https://api.bilibili.com/x/v3/fav/resource/deal",
            cred, method="POST", throttle=th,
            data={"rid": bv, "type": 2, "add_media_ids": str(folder_id),
                  "del_media_ids": "", "csrf": cred["bili_jct"]})
        if d.get("code") == 0:
            ok += 1
            print(f"  [{i}/{len(bvids)}] ✓ {bv}")
        else:
            fail.append((bv, d.get("code"), d.get("message")))
            print(f"  [{i}/{len(bvids)}] ✗ {bv}  {d.get('code')} {d.get('message')}")
        # 收藏是写操作，间隔比读更保守
        time.sleep(random.uniform(1.6, 3.2))
    print(f"\n成功 {ok}，失败 {len(fail)}")
    for bv, c, m in fail:
        print(f"  {bv}: {c} {m}")


def reply_comment(cred: dict, oid: str, message: str,
                  root: str | None = None, parent: str | None = None,
                  throttle: Throttle | None = None,
                  dry_run: bool = True) -> dict:
    """发表评论 / 回复评论

    接口 POST /x/v2/reply/add（实测缺 csrf 返回 -111 CSRF 校验失败）
      参数  oid=视频aid或BV(推荐aid)  type=1(视频)  message=内容
            root=根评论rpid（回复某条评论时必填）
            parent=父评论rpid（楼中楼回复某人时填）
            csrf=bili_jct

    风控要点（写操作比读敏感得多）：
      · 串行 + 长间隔，绝不可并发
      · 单次会话有上限，达到即停（B站对高频评论会静默限流）
      · 默认 dry_run=True：先打印不提交，确认后再 --send
    """
    if not cred.get("bili_jct"):
        raise SystemExit("缺少 bili_jct，写操作必须带 csrf")
    th = throttle or Throttle()

    payload = {"oid": oid, "type": 1, "message": message,
               "csrf": cred["bili_jct"], "plat": 1}
    if root:
        payload["root"] = root
    if parent:
        payload["parent"] = parent

    if dry_run:
        print("  [演练模式] 将提交：")
        for k, v in payload.items():
            if k == "csrf":
                v = v[:6] + "…"
            print(f"    {k} = {v}")
        print("  确认无误后加 --send 实际提交")
        return {"code": 0, "message": "dry-run"}

    d = request_json("https://api.bilibili.com/x/v2/reply/add", cred,
                     method="POST", data=payload, throttle=th)
    if d.get("code") == 0:
        rp = (d.get("data") or {}).get("rpid")
        print(f"  ✓ 已发布  rpid={rp}")
    else:
        print(f"  ✗ 失败  code={d.get('code')}  {d.get('message')}")
    return d


def do_reply(cred: dict, oid: str, message: str, root: str | None,
             parent: str | None, count: int, send: bool) -> None:
    """批量回复（带节流）"""
    th = Throttle()
    if send:
        # 写操作更保守：先做一个可中断的确认
        threshold, delay = th.cooldown_policy()
        print(f"即将发表 {count} 条评论。写操作节流：条间隔 8~15s，"
              f"每 {threshold // 2} 条休息 {delay / 1000:.0f}s")
    ok = 0
    for i in range(count):
        print(f"\n[{i+1}/{count}]")
        d = reply_comment(cred, oid, message, root, parent, th, dry_run=not send)
        if d.get("code") == 0 and send:
            ok += 1
        if i < count - 1:
            # 写操作间隔远大于读：8~15 秒随机
            gap = random.uniform(8.0, 15.0)
            # 每 half-threshold 条插入一次长冷却
            threshold, delay = th.cooldown_policy()
            if send and (i + 1) % max(threshold // 2, 1) == 0:
                gap = delay / 1000
                print(f"  [写冷却] 休息 {gap:.0f}s")
            dbg(f"间隔 {gap:.1f}s")
            time.sleep(gap)
    if send:
        print(f"\n完成：成功 {ok}/{count}，风控累计 {th.risk_count} 次")


def do_stats() -> None:
    con = connect()
    nv = con.execute("SELECT COUNT(*) FROM video").fetchone()[0]
    nm = con.execute("SELECT COUNT(*) FROM membership").fetchone()[0]
    print(f"视频 {nv} 个，收藏关系 {nm} 条\n")
    print("按收藏夹：")
    for t, c in con.execute(
            "SELECT f.title, COUNT(m.bvid) FROM folder f "
            "LEFT JOIN membership m ON m.folder_id=f.id "
            "GROUP BY f.id ORDER BY -COUNT(m.bvid)"):
        print(f"  {t[:26]:<28} {c:>5}")
    print("\nTop UP：")
    for u, c in con.execute(
            "SELECT upper, COUNT(*) FROM video GROUP BY upper "
            "ORDER BY -COUNT(*) LIMIT 10"):
        print(f"  {(u or '?')[:24]:<26} {c:>4}")
    print("\n时长分布：")
    for lo, hi, label in ((0, 60, "<1min"), (60, 300, "1-5min"),
                          (300, 900, "5-15min"), (900, 1800, "15-30min"),
                          (1800, 3600, "30-60min"), (3600, 10**9, ">1h")):
        c = con.execute("SELECT COUNT(*) FROM video WHERE duration>=? AND duration<?",
                        (lo, hi)).fetchone()[0]
        print(f"  {label:<10} {c:>5}")
    con.close()


# ─────────────────────── 主流程 ───────────────────────
def main():
    ap = argparse.ArgumentParser(description="B站收藏夹同步 / 搜索 / AI 整理")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("folders", help="列出收藏夹")

    p_sync = sub.add_parser("sync", help="同步收藏夹到本地库")
    p_sync.add_argument("--folder", type=int, action="append", help="指定收藏夹 ID（可多次）")
    p_sync.add_argument("--max-pages", type=int, default=0, help="每个收藏夹最多翻几页（试跑用）")
    p_sync.add_argument("--no-resume", action="store_true", help="忽略断点，从头同步")

    p_s = sub.add_parser("search", help="搜索视频")
    p_s.add_argument("keyword")
    p_s.add_argument("--pages", type=int, default=1)
    p_s.add_argument("--min-play", type=int, default=0)
    p_s.add_argument("--min-dur", type=int, default=0, help="最短时长（秒）")
    p_s.add_argument("--max-dur", type=int, default=0, help="最长时长（秒）")
    p_s.add_argument("--limit", type=int, default=20, help="显示条数")

    p_a = sub.add_parser("add", help="收藏视频到指定收藏夹")
    p_a.add_argument("--folder", type=int, required=True)
    p_a.add_argument("--bv", action="append", default=[], help="BV 号（可多次）")
    p_a.add_argument("--from-search", default=None, help="从 search 产出的 JSON 读取")

    p_r = sub.add_parser("reply", help="发表评论/回复（默认演练，加 --send 才提交）")
    p_r.add_argument("--oid", required=True, help="视频 aid（数字）；BV 号请先转 aid")
    p_r.add_argument("--message", required=True)
    p_r.add_argument("--root", default=None, help="根评论 rpid（回复某条评论）")
    p_r.add_argument("--parent", default=None, help="父评论 rpid（楼中楼回复某人）")
    p_r.add_argument("--count", type=int, default=1, help="重复条数（默认1）")
    p_r.add_argument("--send", action="store_true", help="实际提交（不加则只演练）")

    sub.add_parser("stats", help="本地库统计")

    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args()

    global DEBUG
    DEBUG = getattr(args, "debug", False)

    cred = load_credential()
    dbg(f"SESSDATA 长度 {len(cred['sessdata'])}, UID {cred.get('dedeuserid')}")

    if args.cmd == "folders":
        do_folders(cred)
    elif args.cmd == "sync":
        do_sync(cred, args.folder, resume=not args.no_resume,
                max_pages=args.max_pages)
    elif args.cmd == "search":
        do_search(cred, args.keyword, args.pages, args.min_play,
                  args.min_dur, args.max_dur, args.limit)
    elif args.cmd == "add":
        bvs = list(args.bv)
        if args.from_search:
            p = Path(args.from_search)
            if not p.exists():
                p = BASE_DIR / args.from_search
            data = json.loads(p.read_text(encoding="utf-8"))
            bvs += [d["bvid"] for d in data if d.get("bvid")]
            print(f"从 {p.name} 读入 {len(bvs)} 个 BV")
        if not bvs:
            raise SystemExit("没有要收藏的 BV")
        do_add(cred, args.folder, bvs)
    elif args.cmd == "reply":
        do_reply(cred, args.oid, args.message, args.root, args.parent,
                 args.count, args.send)
    elif args.cmd == "stats":
        do_stats()


if __name__ == "__main__":
    main()
