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

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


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
from bili_digest.paths import SHELF_DB as DB_PATH
# folder_id 的语义（收藏夹 / 稍后再看 / 专栏 / 私信 / 合集）只在 source_policy
# 定义一处；这里 import 名字，是为了让它继续能按旧名访问（多处写入点在用）。
from bili_digest.ingest.source_policy import (  # noqa: E402
    ARTICLES_FOLDER_ID, SEASON_ID_BASE, SHARE_FOLDER_ID, TOVIEW_FOLDER_ID)

# 在 import 时改全局输出流是副作用，而且不所有流都有 reconfigure ——
# 被 redirect_stdout 换成 StringIO（测试）或接进管道时，这里会直接抛。
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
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


def dbg(msg: str) -> None:
    if DEBUG:
        print(f"[dbg] {msg}", file=sys.stderr)


# ─────────────────────── 凭证 ───────────────────────
def load_credential(explicit: str | None = None) -> dict:
    """取得登录态 —— 来源显式指定，不自动扫描

    优先级：explicit 参数 → KB_BILI_HIVE → KB_BILI_SESSDATA。
    解析逻辑与 bili_digest 共用（同一套 hive 格式）。
    """
    from bili_digest.ingest import fetcher as _bd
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

    # ★ 最后回落到 fetcher.load_credential —— 它会读项目根的 .env。
    #
    #   曾经这里是直接 raise，而 fetcher 那边读 .env 能拿到登录态，
    #   于是出现「同一个进程里两个模块结论相反」：
    #     bili_inbox --check  → 凭据有、能读私信 21 条
    #     bili_shelf sync     → 未提供登录态
    #   A 排查字幕 bug 时正是被这个坑误导，把「每 P 返回空轨」归因成「凭证失效」（nav 其实是 -101）。
    #   凭据来源只该有一套，这里直接复用。
    try:
        fallback = _bd.load_credential()
        if fallback and fallback.get("sessdata"):
            return fallback
    except SystemExit:
        pass
    except Exception:
        pass

    raise SystemExit(
        "未提供登录态。三种方式任选：\n"
        "  1) 命令行加 --sessdata <你的 SESSDATA>\n"
        f"  2) export {BILI_SESSDATA_ENV}=<你的 SESSDATA>\n"
        f"  3) export {BILI_HIVE_ENV}=/path/to/account.hive"
        "（用客户端的话，指向它的登录态文件）")


# ── wbi 签名 ──
#
# 为什么需要：B站的空间类接口（/x/space/**）在 2023 年后要求 wbi 签名，
# 不带签名一律 -403 访问权限不足。实测确认过：
#     /x/relation/followings      默认 referer 即可通（code=0）
#     /x/space/wbi/arc/search     必须带 w_rid，否则 -403
#
# 算法（img_key/sub_key 来自 /x/web-interface/nav 的 wbi_img）：
#   1. raw = img_key + sub_key
#   2. mixin_key = 按 MIXIN_KEY_ENC_TAB 重排 raw，取前 32 位
#   3. 参数按 key 排序拼接，末尾加 wts（当前秒）
#   4. w_rid = md5(排序后的查询串 + mixin_key)
#
# 这张表是 B 站固定的 64 项索引。它必须准确 —— 错一位签名就失效，
# 而失效的表现只是 -403，看不出是表错了。校验方式：它必须是 0..63 的
# 一个排列（实测确认）。
MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]

_wbi_cache: dict = {}


def wbi_mixin_key(cred: dict, throttle: "Throttle | None" = None,
                  max_age: int = 3600) -> str:
    """取（并缓存）mixin_key —— 它只随时间缓慢变化，不必每请求都取"""
    import time as _t
    now = _t.time()
    if _wbi_cache.get("key") and now - _wbi_cache.get("at", 0) < max_age:
        return _wbi_cache["key"]
    d = request_json("https://api.bilibili.com/x/web-interface/nav",
                     cred, throttle=throttle)
    wbi = (d.get("data") or {}).get("wbi_img") or {}

    def _stem(u: str) -> str:
        return (u or "").rsplit("/", 1)[-1].split(".")[0]

    raw = _stem(wbi.get("img_url")) + _stem(wbi.get("sub_url"))
    if len(raw) < 64:
        return ""
    key = "".join(raw[i] for i in MIXIN_KEY_ENC_TAB)[:32]
    _wbi_cache.update({"key": key, "at": now})
    return key


def wbi_sign(url: str, cred: dict, throttle: "Throttle | None" = None) -> str:
    """给带查询串的 URL 加上 wts 与 w_rid，返回新 URL

    参数要用【原样的字符串】参与签名（不能先 urlencode 再解回来），
    否则签出来的 w_rid 对不上 —— 而失败表现仍是 -403。
    """
    import hashlib
    import time as _t
    import urllib.parse as _up

    mixin = wbi_mixin_key(cred, throttle)
    if not mixin:
        return url
    parts = _up.urlsplit(url)
    q = dict(_up.parse_qsl(parts.query, keep_blank_values=True))
    q["wts"] = str(int(_t.time()))
    items = sorted(q.items())
    query = _up.urlencode(items)
    q["w_rid"] = hashlib.md5((query + mixin).encode("utf-8")).hexdigest()
    new_query = _up.urlencode(sorted(q.items()))
    return _up.urlunsplit((parts.scheme, parts.netloc, parts.path,
                           new_query, parts.fragment))


def cookie(cred: dict) -> str:
    p = [f"SESSDATA={cred['sessdata']}"]
    if cred.get("bili_jct"):
        p.append(f"bili_jct={cred['bili_jct']}")
    if cred.get("dedeuserid"):
        p.append(f"DedeUserID={cred['dedeuserid']}")
    return "; ".join(p)


# ─────────────────────── 节流器（核心，吸收 BiliShelf）───────────────────────
#: 单次风控退避超过这个时长就【放弃本轮】，而不是原地等。
#:
#: 为什么需要（2026-11-25 实测）：
#:   risk_delay_ms 的退避是 15min 起、翻倍、封顶 2h。它是【同步 time.sleep】，
#:   于是整个进程陪着睡 —— 实测一次 --sync 卡在 1757s（第 2 次风控，约 29 分钟）
#:   里，期间 shelf.db 一个字节没写、superagent 面板一直显示「正在同步…」。
#:
#:   退避本身不能缩短（那会真被封号），但「等 29 分钟」和「等完之后还能不能
#:   干成事」是两件事：风控计数已经翻倍，接着等大概率还会撞。
#:   正确做法是保留已抓到的、本轮到此为止、下一轮再来 ——
#:   而 intervalDays=1 意味着下一轮很快。
MAX_RISK_WAIT_MS = 600_000      # 10 分钟


class SyncPaused(RuntimeError):
    """本轮同步被风控叫停 —— 不是失败，是「现在别继续」。

    与普通 RuntimeError 区分开：调用方要能把「暂停」和「出错」分开，
    暂停时保留进度、正常退出；出错时才报 WARN。
    """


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
                 throttle: Throttle | None = None, retries: int = 3,
                 referer: str | None = None) -> dict:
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
            # Referer 默认指向主站，但【空间类接口要指向 space.bilibili.com/<mid>】——
            # 写死会导致 /x/space/... 一律 412。实测踩到过：
            # 关注列表（/x/relation/...）用默认 referer 就能通（code=0），
            # 而 UP 投稿（/x/space/wbi/arc/search）必须换 referer。
            req.add_header("Referer", referer or "https://www.bilibili.com/")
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
                if wait > MAX_RISK_WAIT_MS:
                    # 不睡。保留已抓的，交给调用方正常收尾。
                    print(f"  [!] 命中风控（code={code} {msg}），"
                          f"第 {throttle.risk_count} 次，需等 {wait/1000:.0f}s"
                          f" > {MAX_RISK_WAIT_MS/1000:.0f}s 上限 → 本轮停止（已抓到的保留）")
                    raise SyncPaused(
                        "风控退避 %ds 超过上限 %ds，本轮放弃"
                        % (wait // 1000, MAX_RISK_WAIT_MS // 1000))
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
    # ★ timeout + WAL（2026-11-25 修）。
    #
    #   实测：superagent 的 shelf-watch 跑 --sync 时抛
    #     sqlite3.OperationalError: database is locked
    #   而同一个命令手动跑却是成功的。区别是当时还有别的 python 进程
    #   （MCP server、一个残留的 unittest）在同一个 shelf.db 上活动。
    #
    #   根因：sqlite3.connect 默认 timeout=5.0 秒，同时默认 journal 模式是
    #   delete —— 写会阻塞所有读，读也会阻塞写。5 秒不够就直接抛。
    #
    #   WAL 正是这个场景的解：一写多读不互相阻塞，写入者只在【写入瞬间】
    #   加排他锁。shelf.db 的访问模式就是「一个同步任务写、读几乎随时发生」，
    #   用 delete 模式等于每次写都把所有人挡在门外。
    #
    #   timeout 提到 30 秒是第二道保险：WAL 下写冲突已经少很多，
    #   但两个同步任务撞在一起仍要排队。
    con = sqlite3.connect(DB_PATH, timeout=30)
    try:
        con.execute("PRAGMA journal_mode=WAL")
    except sqlite3.OperationalError:
        pass          # 别的连接正在写时切不了模式，但下次会成功，不阻塞本次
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


# 「稍后再看」在 folder 表里的约定 id ——
#
# 它和收藏夹是【两种不同的意图】：
#   收藏夹  = 「我决定要留的」（已经过一轮筛选）
#   稍后再看 = 「我打算看的」（还没看，意图更弱）
# 两者都该进库，但不该混成一堆 —— 所以给稍后再看一个固定的负数 id，
# 复用 folder/video/membership 三张表，来源天然可区分（folder_id = -1）。
# 取值定义在 source_policy（与合集 / 专栏 / 私信同一处），这里不再重复赋值。

# 「私信发来的视频」的固定 folder id（2026-11-25 加）。
#
# ★ 为什么需要它：私信里的分享卡片此前【被直接丢弃】—— inbox_cli 的注释写着
#   「A share card is somebody forwarding a video, not asking the agent for work;
#    keep it out of the event stream so it never becomes a Trigger」。
#   那个判断对了一半：它确实不是「请求」，所以不该产生 Trigger；
#   但它同时是【视频来源】—— 别人发给我、我大概想看的视频。
#   丢掉它等于把三个来源里的一个整个删了（另两个是收藏夹和稍后再看）。
#
#   所以分开处理：不产生 Trigger（判断是对的），但要记进 shelf（判断漏的）。
#
# ★ 为什么用 -3：-1 是稍后再看、-2 是专栏，都是既有约定。
#   负数 id 是「B站没有对应收藏夹、但确实是视频来源」的那一类，
#   沿用它保持同一套心智，也不用改 schema。取值见 source_policy。


def list_toview(cred: dict, throttle: "Throttle | None" = None) -> list[dict]:
    """取「稍后再看」列表（/x/v2/history/toview）

    实测（2026-10）：code=0，返回 data.list，每条含 bvid/title/owner/
    duration/add_at。不需要 wbi 签名，默认 referer 即可。
    """
    d = request_json("https://api.bilibili.com/x/v2/history/toview",
                     cred, throttle=throttle)
    if d.get("code") != 0:
        raise SystemExit(f"取稍后再看失败：{d.get('code')} {d.get('message')}")
    return ((d.get("data") or {}).get("list")) or []


def record_share(con: sqlite3.Connection, bvid: str, title: str = "",
                 upper: str = "", ts: int = 0) -> bool:
    """把一条「私信发来的视频」记进 shelf —— 只记来源，不产生 Trigger。

    返回 True 表示新插入；已存在返回 False（幂等，私信会重复拉取同一段历史）。

    ★ 与 sync_toview / sync_folder 的区别：这里没有网络请求，也不写 video 的
      完整元数据（只有 BV、标题、UP 名）。后续 refine 抓取时会补齐 ——
      shelf 的职责是「知道有这个视频」，不是「存它的全部字段」。
    """
    if not bvid:
        return False
    now = ts or int(time.time())
    con.execute(
        "INSERT INTO folder(id,title,media_count,attr,fav_time,synced_at) "
        "VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
        "synced_at=excluded.synced_at",
        (SHARE_FOLDER_ID, "私信发来", 0, 0, 0, now))
    cur = con.execute(
        "INSERT OR IGNORE INTO video(bvid,title,upper,fav_time,fetched_at) "
        "VALUES(?,?,?,?,?)", (bvid, title[:200], upper[:80], now, now))
    if cur.rowcount == 0:
        return False
    con.execute("INSERT OR IGNORE INTO membership(folder_id,bvid) VALUES(?,?)",
                (SHARE_FOLDER_ID, bvid))
    con.execute(
        "UPDATE folder SET media_count=(SELECT COUNT(*) FROM membership "
        "WHERE folder_id=?) WHERE id=?", (SHARE_FOLDER_ID, SHARE_FOLDER_ID))
    con.commit()
    return True


def sync_toview(cred: dict, con: sqlite3.Connection,
                throttle: "Throttle | None" = None) -> int:
    """把「稍后再看」同步进 shelf.db（folder_id = -1）

    ★ 多账号共用同一个 -1（2026-11-25 定：因为两个号是同一个人，内容同源，
      不按账号拆 folder —— 拆了要改 schema，而换来的「哪条是哪个号收的」
      对检索没有行动价值）。

      但「共用」带来一个真 bug：原 upsert 用
        media_count = excluded.media_count
      于是第二个账号同步时，把第一个账号的计数**覆盖**成自己的——
      实测：账号 B 4 条先写、账号 A 333 条后写，folder.media_count 变成 333，
      而 membership 里实际有 337 条。两个数不一致，且没人会去核。

      改成同步【之后】按 membership 实际行数回写 —— 那才是这个字段的定义。
    """
    items = list_toview(cred, throttle)
    con.execute(
        "INSERT INTO folder(id,title,media_count,attr,fav_time,synced_at) "
        "VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
        "synced_at=excluded.synced_at",
        (TOVIEW_FOLDER_ID, "稍后再看", len(items), 0, 0, 0))
    n = 0
    for v in items:
        bv = v.get("bvid")
        if not bv:
            continue
        owner = v.get("owner") or {}
        add_at = v.get("add_at") or 0
        # type 要填（2=视频）。首版漏了它，于是这 4 条在 shelf.db 里
        # type 为 NULL —— 而 video.type 是「内容形态」的唯一记录处
        # （库里已有 2=视频 1091 条、24=影视 2 条），缺了就分不出形态。
        con.execute(
            "INSERT OR REPLACE INTO video(bvid,title,intro,upper_mid,upper,"
            "fav_time,pubtime,duration,play,type) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (bv, v.get("title"), v.get("desc") or "",
             str(owner.get("mid") or ""), owner.get("name") or "",
             # ↑ 注意：这是【UP 主】的 mid，不是收藏者。收藏者身份见下方 account 说明。
             add_at, v.get("ctime") or 0, v.get("duration") or 0,
             (v.get("stat") or {}).get("view") or 0, 2))
        con.execute("INSERT OR REPLACE INTO membership(folder_id,bvid,fav_time) "
                    "VALUES(?,?,?)", (TOVIEW_FOLDER_ID, bv, add_at))
        n += 1
    # 同步后按 membership 实际行数回写 media_count：
    # 两个账号共用一个 -1 时，各自的 len(items) 都不是这个夹的真实规模，
    # 而 membership 行数是（同一条被两个号都收的，只存一行）。
    total = con.execute("SELECT COUNT(*) FROM membership WHERE folder_id=?",
                        (TOVIEW_FOLDER_ID,)).fetchone()[0]
    con.execute("UPDATE folder SET media_count=? WHERE id=?",
                (total, TOVIEW_FOLDER_ID))
    con.commit()
    return n


# ── 专栏（图文文章）──
#
# 与视频的差别：id 是 cvid（数字）而不是 bvid，正文是 HTML 而非字幕。
# 存进同一张 video 表，用 type=21 区分（B站的内容类型码：
#   2=视频 · 21=专栏 · 24=影视，库里已有 2 与 24 两种）。
# bvid 列存 "cv<cvid>" —— 它本就是文本主键，前缀可辨形态。
ARTICLE_TYPE = 21
# 专栏在 folder 表里的归属 id（与稍后再看 -1、合集 <-1000000 都不冲突）。
# 取值定义在 source_policy。


def list_up_articles(cred: dict, mid: str, ps: int = 30,
                     throttle: "Throttle | None" = None) -> list[dict]:
    """某个 UP 的专栏列表（/x/space/wbi/article）

    实测（2026-10）：code=0，data.articles + data.count。
    该接口需要 wbi 签名（与 UP 投稿列表同族），referer 指向 space。
    """
    url = wbi_sign(f"https://api.bilibili.com/x/space/wbi/article"
                   f"?mid={mid}&ps={ps}&pn=1", cred, throttle)
    d = request_json(url, cred, throttle=throttle,
                     referer=f"https://space.bilibili.com/{mid}")
    if d.get("code") != 0:
        return []
    data = d.get("data") or {}
    return data.get("articles") or []


def sync_up_articles(cred: dict, con: sqlite3.Connection, mids: list[str],
                     throttle: "Throttle | None" = None) -> int:
    """把若干 UP 的专栏同步进 shelf.db（type=21）"""
    n = 0
    con.execute(
        "INSERT OR REPLACE INTO folder(id,title,media_count,attr,fav_time,"
        "synced_at) VALUES(?,?,?,?,?,?)",
        (ARTICLES_FOLDER_ID, "专栏", 0, 0, 0, 0))
    for mid in mids:
        for a in list_up_articles(cred, mid, throttle=throttle):
            cvid = a.get("id") or a.get("cvid")
            if not cvid:
                continue
            author = (a.get("author") or {})
            bv = f"cv{cvid}"
            con.execute(
                "INSERT OR REPLACE INTO video(bvid,title,intro,upper_mid,upper,"
                "fav_time,pubtime,duration,play,type) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (bv, a.get("title"), a.get("summary") or "",
                 str(a.get("mid") or mid), author.get("name") or "",
                 a.get("publish_time") or 0, a.get("publish_time") or 0,
                 0, (a.get("stats") or {}).get("view") or 0, ARTICLE_TYPE))
            # 也要进 membership —— import_collections 是遍历 folder 与
            # membership 的，只写 video 的话专栏进不了 knowledge.db
            # （实测：视频 100% 进了，专栏 0%）。
            con.execute(
                "INSERT OR REPLACE INTO membership(folder_id,bvid,fav_time) "
                "VALUES(?,?,?)",
                (ARTICLES_FOLDER_ID, bv, a.get("publish_time") or 0))
            n += 1
    con.commit()
    return n


def fetch_article_text(cred: dict, cvid: str,
                       throttle: "Throttle | None" = None) -> list[dict]:
    """取专栏正文（/x/article/view，返回 HTML → 抽成段落）

    返回与字幕同形的 [{offset_sec, text}]，这样能直接进 content_block，
    复用现有的分块与索引路径。
    """
    import re as _re
    url = f"https://api.bilibili.com/x/article/view?id={cvid}"
    d = request_json(url, cred, throttle=throttle,
                     referer=f"https://www.bilibili.com/read/cv{cvid}")
    content = ((d.get("data") or {}).get("content")) or ""
    if not content:
        return []
    # 只做最小抽取：段落级。不引入 HTML 解析库（项目依赖只 4 个）。
    content = _re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", content,
                      flags=_re.S | _re.I)
    parts = _re.split(r"</(?:p|div|h[1-6]|li|br)\s*/?>|<br\s*/?>", content,
                      flags=_re.I)
    out = []
    for i, p in enumerate(parts):
        txt = _re.sub(r"<[^>]+>", "", p)
        txt = (txt.replace("&nbsp;", " ").replace("&amp;", "&")
                  .replace("&lt;", "<").replace("&gt;", ">")
                  .replace("&quot;", '"').strip())
        if len(txt) >= 12:
            out.append({"offset_sec": None, "text": txt})
    return out


# ── 视频合集（season）──
#
# 合集的 id 空间与收藏夹【不重叠】：收藏夹 id 是 10 位数（3177807922），
# 而 season_id 是 7 位（1851693）。但为了绝不含糊（且避开稍后再看占用的 -1），
# 在 folder 表里统一用 -(1000000 + season_id) 作为 id：
#   -1000001 → season_id 1
#   -2851693 → season_id 1851693
# 早期实现用过 -(10000000 + season_id)，所以库里还留着 -10652871 这类旧 id；
# 两者都 <= -1000000，source_policy.is_season_folder 一并覆盖。
# 取值定义在 source_policy（合集不是收藏，见那里的准入规则）。


def seasons_folder_id(season_id) -> int:
    return SEASON_ID_BASE - int(season_id)


def list_up_seasons(cred: dict, mid: str,
                    throttle: "Throttle | None" = None) -> list[dict]:
    """某个 UP 的合集与系列（/x/polymer/web-space/seasons_series_list）

    实测（2026-10）：code=0，data.items_lists.{seasons_list, series_list}，
    每项 meta 含 season_id / name / total。需 wbi 签名 + space referer。

    ★ page_size 上限是 20 —— 传 30 会被 -400 拒掉（实测：同一 mid
    用 20 得 7 个合集、用 30 得 0 个）。这里原本写 30，直接导致取不到。
    """
    url = wbi_sign(
        f"https://api.bilibili.com/x/polymer/web-space/seasons_series_list"
        f"?mid={mid}&page_num=1&page_size=20", cred, throttle)
    d = request_json(url, cred, throttle=throttle,
                     referer=f"https://space.bilibili.com/{mid}")
    if d.get("code") != 0:
        return []
    il = ((d.get("data") or {}).get("items_lists")) or {}
    return list(il.get("seasons_list") or []) + list(il.get("series_list") or [])


def list_season_archives(cred: dict, mid: str, season_id,
                         page: int = 1, ps: int = 20,
                         throttle: "Throttle | None" = None) -> list[dict]:
    """合集内的视频（/x/polymer/web-space/seasons_archives_list）"""
    url = wbi_sign(
        f"https://api.bilibili.com/x/polymer/web-space/seasons_archives_list"
        f"?mid={mid}&season_id={season_id}&page_num={page}&page_size={ps}",
        cred, throttle)
    # ★ 出错时必须【抛异常】，不能返回空数组。
    #
    #   原写法 `if code != 0: return []` 让上游的 `if not arch: break`
    #   把「风控了」当成「这一页没有数据了」，于是合集永远停在第 1 页 ——
    #   实测 Technicu 合集 89 条只抓到 20 条（正好是 page_size 第一页）。
    #   同一个模式也让默认收藏夹 1076 条只进了 983 条（缺 93）。
    #
    #   「返回空」和「没抓到」是两件事：前者是事实，后者是失败。
    #   把失败伪装成事实，下游就无法区分「真的只有 20 条」和「第 2 页撞了风控」。
    #
    #   风控码退避重试（-412 请求被拦截 / -352 风控校验失败 / -509 超频），
    #   其余非 0 码直接抛 —— 那些是真错误，重试没用。
    import time as _t
    last_code = None
    for _attempt in range(3):
        d = request_json(url, cred, throttle=throttle,
                         referer=f"https://space.bilibili.com/{mid}")
        code = (d or {}).get("code")
        if code == 0:
            return ((d.get("data") or {}).get("archives")) or []
        last_code = code
        if code in (-412, -352, -509) and _attempt < 2:
            _t.sleep(1.5 * (_attempt + 1))   # 退避：1.5s / 3s
            continue
        break
    raise RuntimeError(
        f"合集 {season_id} 第 {page} 页抓取失败（code={last_code}）—— "
        f"不是「没有更多数据」，是请求被拒。上游应保留已有结果并记录缺口。")


def sync_seasons(cred: dict, con: sqlite3.Connection, mids: list[str],
                 max_per_season: int = 0,
                 throttle: "Throttle | None" = None) -> dict:
    """把若干 UP 的合集同步进 shelf.db

    一个合集动辄一两百个视频（实测有 190/218 的），所以这是【批量来源】——
    比逐个抓省得多。max_per_season>0 时每个合集只取前 N 条（试跑用）。

    ★ 只走显式入口（2026-11-28）：shelf_cli 的自动同步已不再调用本函数
      （合集是 UP 的整季包，不是用户的订阅/收藏；用户："不能这样"）。
      需要某个 UP 的合集时手动跑 `bili_shelf.py seasons --up <MID>`。
      同步进 shelf 不等于进库：搬运 UP 的合集会被 import_collections 与
      shelf_cli.missing 按 source_policy 跳过，其他 UP 的合集照常导入。
    """
    stat = {"seasons": 0, "videos": 0, "gaps": []}
    for mid in mids:
        for s in list_up_seasons(cred, mid, throttle):
            meta = s.get("meta") or {}
            sid = meta.get("season_id") or meta.get("series_id")
            if not sid:
                continue
            fid = seasons_folder_id(sid)
            total = meta.get("total") or 0
            # 标题不要再加前缀 —— B站返回的 name 本身就带「合集·」，
            # 再加一次会变成「合集·合集·XXX」（实测踩到）。
            con.execute(
                "INSERT OR REPLACE INTO folder(id,title,media_count,attr,"
                "fav_time,synced_at) VALUES(?,?,?,?,?,?)",
                (fid, meta.get("name") or str(sid), total, 0, 0, 0))
            stat["seasons"] += 1
            page, got = 1, 0
            gaps = []
            while True:
                # ★ 单个合集失败不许把整个同步带崩（2026-11-25 修）。
                #
                #   list_season_archives 在「请求被拒」（如 code=-404）时抛
                #   RuntimeError，而它的报错原文自己写着契约：
                #     「不是「没有更多数据」，是请求被拒。
                #       上游应保留已有结果并记录缺口。」
                #   —— 但它抛了，而这里没接，于是【一个合集的 404 让整次
                #   --sync 崩掉】，连后面的 sync_up_articles 都跑不到。
                #   实测：合集 5190162 第一页 -404，7 个合集已抓到的
                #   108 条因此都没有落盘。
                #
                #   正确做法就是它自己说的：保留已抓的、记下缺口、继续下一个。
                try:
                    arch = list_season_archives(cred, mid, sid, page,
                                                throttle=throttle)
                except Exception as e:
                    gaps.append((sid, page, str(e)[:120]))
                    break
                if not arch:
                    break
                for a in arch:
                    bv = a.get("bvid")
                    if not bv:
                        continue
                    con.execute(
                        "INSERT OR REPLACE INTO video(bvid,title,intro,"
                        "upper_mid,upper,fav_time,pubtime,duration,play,type) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (bv, a.get("title"), "",
                         str(a.get("mid") or mid), a.get("author") or "",
                         a.get("pubdate") or 0, a.get("pubdate") or 0,
                         a.get("duration") or 0,
                         (a.get("stat") or {}).get("view") or 0, 2))
                    con.execute(
                        "INSERT OR REPLACE INTO membership(folder_id,bvid,fav_time) "
                        "VALUES(?,?,?)", (fid, bv, a.get("pubdate") or 0))
                    got += 1
                    stat["videos"] += 1
                con.commit()
                if max_per_season and got >= max_per_season:
                    break
                page += 1
            if gaps:
                stat["gaps"].extend(gaps)
            # ★ 对账（2026-11-06 TAOCP 审计）：`total` 是接口自己报的条数，
            #   而 `got` 是我们真拿到的。**两者不等就是丢了** —— 而在此之前
            #   没有任何地方比过它们。
            #
            #   实测踩过两次：Technicu 合集 total=89 只拿到 20（正好一页），
            #   默认收藏夹 1076 条只进 983（缺 93）。两次都被 `if not arch: break`
            #   当成「没更多了」。
            #
            #   现在 `list_season_archives` 出错会抛（不会返回空），所以剩下的
            #   可能只有「接口 total 与 archives 不一致」这一种 —— 而那种要让人看见。
            if total and not max_per_season and got < total:
                print(f"  [!] 合集 {meta.get('name') or sid}: total={total} 实际 {got} "
                      f"—— 缺 {total - got} 条（可能撞风控或接口页数上限）",
                      file=__import__("sys").stderr)
                if len(arch) < 30:
                    break
                page += 1
            print("    《%s》%d 条" % (str(meta.get("name"))[:26], got), flush=True)
    return stat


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
        # rid 必须是【数字 aid】，传 BV 会返回 -400 请求错误（2026-11-05 实测：
        # 取消收藏时 7 条全部 -400，换成 aid 后 7/7 成功）。
        # 而这里原来传的就是 bv —— 所以这条收藏路径此前是坏的，
        # 只是没人跑过（或跑了也只看到「B站不让收藏」）。
        rid = bv
        try:
            _m = request_json(
                "https://api.bilibili.com/x/web-interface/view?bvid=%s" % bv,
                cred, throttle=th)
            if _m.get("code") == 0:
                rid = _m["data"]["aid"]
            else:
                print(f"  [{i}/{len(bvids)}] ✗ {bv}  取 aid 失败 {_m.get('code')}")
                fail.append((bv, _m.get("code"), "取 aid 失败"))
                continue
        except Exception as e:
            print(f"  [{i}/{len(bvids)}] ✗ {bv}  取 aid 异常 {type(e).__name__}")
            fail.append((bv, "exc", str(e)[:40]))
            continue
        d = request_json(
            "https://api.bilibili.com/x/v3/fav/resource/deal",
            cred, method="POST", throttle=th,
            data={"rid": rid, "type": 2, "add_media_ids": str(folder_id),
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
def main() -> int:
    ap = argparse.ArgumentParser(description="B站收藏夹同步 / 搜索 / AI 整理")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("folders", help="列出收藏夹")
    sub.add_parser("toview", help="把「稍后再看」同步进本地库（folder_id=-1）")
    p_sea = sub.add_parser("seasons", help="同步指定 UP 的视频合集")
    p_sea.add_argument("--up", action="append", required=True,
                       help="UP 的 mid（可多次）")
    p_sea.add_argument("--max-per-season", type=int, default=0,
                       help="每个合集最多取几条（0=全部，试跑用）")
    p_art = sub.add_parser("articles", help="同步指定 UP 的专栏（type=21）")
    p_art.add_argument("--up", action="append", required=True,
                       help="UP 的 mid（可多次）")
    p_art.add_argument("--from-lib", action="store_true",
                       help="用本地库里出现过的 UP 作为取数范围")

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

    if args.cmd == "seasons":
        cred = load_credential(args.sessdata)
        con = connect()
        th = Throttle()
        mids = list(dict.fromkeys(m for m in (args.up or []) if m))
        print(f"  取 {len(mids)} 个 UP 的合集…")
        st = sync_seasons(cred, con, mids,
                          max_per_season=args.max_per_season, throttle=th)
        con.close()
        print(f"  合集 {st['seasons']} 个 · 视频 {st['videos']} 条")
        return
    if args.cmd == "articles":
        cred = load_credential(args.sessdata)
        con = connect()
        th = Throttle()
        mids = list(args.up or [])
        if args.from_lib:
            rows = con.execute("SELECT upper_mid, COUNT(*) n FROM video "
                               "WHERE upper_mid != '' GROUP BY upper_mid "
                               "ORDER BY n DESC LIMIT 40").fetchall()
            mids += [r[0] for r in rows]
        mids = list(dict.fromkeys(m for m in mids if m))
        n = sync_up_articles(cred, con, mids, th)
        con.close()
        print(f"  同步 {len(mids)} 个 UP 的专栏，共 {n} 条（type=21）")
        return
    if args.cmd == "toview":
        cred = load_credential(args.sessdata)
        con = connect()
        th = Throttle()
        n = sync_toview(cred, con, th)
        con.close()
        print(f"  「稍后再看」同步 {n} 条（folder_id={TOVIEW_FOLDER_ID}）")
        return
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
