#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bili-digest —— B站视频多源整合摘要

可自主选择数据源，整合字幕/弹幕/评论，按广告段剔除广告时间段的字幕，
输出压缩后的整合视图（省 token），全量数据同时落盘可回溯。

依赖：仅 Python 3.10+ 标准库
凭证：自动从客户端的本地 hive 读取（也可 --sessdata 手动指定，或设 KB_BILI_HIVE）
"""

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


import argparse
import json
import os
import re
import sqlite3
import sys
import time
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from bili_digest.paths import EMBED_MODEL as _PATHS_EMBED_MODEL, EMBED_DIM as _PATHS_EMBED_DIM
from bili_digest._native_bridge import NATIVE as _NATIVE  # Rust 可选加速，缺失则回落

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        sys.stderr.reconfigure(encoding="utf-8")   # 否则 debug 输出的中文在控制台是乱码
    except Exception:
        pass

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36"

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
from bili_digest.paths import AD_SERVER  # noqa: E402  (可配置：KB_AD_SERVER)
SEG_MS = 60 * 6 * 1000          # 弹幕分段长度：6 分钟

# ─────────────────────── 调试开关 ───────────────────────
DEBUG = False


def dbg(msg: str) -> None:
    """调试输出（--debug 时打印到 stderr，不污染 stdout 的正文）"""
    if DEBUG:
        print(f"[dbg] {msg}", file=sys.stderr)


# ─────────────────────────── 凭证 ───────────────────────────
def _parse_hive(hive: "Path") -> dict:
    """从客户端登录态文件里解析出 SESSDATA / bili_jct / DedeUserID

    各家客户端把登录态存成什么格式都不同，这里只覆盖「hive 文件」这一种 ——
    用别的客户端/浏览器的人应该走 KB_BILI_SESSDATA 或 --sessdata，
    而不是期待这里能认出来。
    """
    try:
        raw = hive.read_bytes()
    except PermissionError:
        # 客户端正在运行时文件被占用 → 复制一份再读
        import shutil
        import tempfile
        tmp = Path(tempfile.gettempdir()) / "_bili_acct.hive"
        shutil.copyfile(hive, tmp)
        raw = tmp.read_bytes()
        tmp.unlink(missing_ok=True)

    # hive 是二进制，取其中的可打印文本段做正则匹配
    text = "".join(chr(b) if 32 <= b < 127 else "." for b in raw)
    sess = re.search(r"([0-9a-fA-F]{8}%2C\d{10}%2C[0-9a-fA-F]{8})", text)
    jct = re.search(r"[0-9a-f]{32}", text)
    # UID 的形态因客户端版本而异，逐个退：JSON 字段 → 带前缀 → 裸长整数
    uid = None
    for pat in (r'"DedeUserID"\s*:\s*"?(\d{5,})',
                r"DedeUserID\D{0,6}(\d{5,})",
                r"\b(\d{15,19})\b"):
        m = re.search(pat, text)
        if m:
            uid = m.group(1)
            break
    if not sess:
        raise SystemExit(
            f"未能从 {hive} 解析出 SESSDATA。\n"
            "若不是客户端 hive 文件，请改用 --sessdata 或 KB_BILI_SESSDATA。")
    return {
        "sessdata": sess.group(1),
        "bili_jct": jct.group(0) if jct else "",
        "dedeuserid": uid or "",
    }


def _env_file_value(name: str) -> str | None:
    """从项目目录 / 数据目录的 .env 里取一个键

    与 extract._load_env_file 同一套最小解析（KEY=VALUE 或 KEY: VALUE、
    # 注释、引号）。qrlogin.py 把扫码拿到的凭证写到这里，所以这里要能读 ——
    否则扫码登录「只接了一半」：凭证写进了文件，而取凭据的路看不到它。
    """
    try:
        from bili_digest.distill.extract import _load_env_file
        return _load_env_file().get(name)
    except Exception:
        return None


def load_credential(explicit: str | None = None) -> dict:
    """取得登录态 —— 来源显式指定，不自动扫描

    优先级：explicit 参数 → KB_BILI_HIVE → KB_BILI_SESSDATA → .env
    （最后一项给 qrlogin.py 用：它把扫码结果写进 .env）
    """
    if explicit:
        return {"sessdata": explicit, "bili_jct": "", "dedeuserid": ""}

    import os
    src = os.environ.get(BILI_HIVE_ENV)
    if src:
        hive = Path(src).expanduser()
        if not hive.exists():
            raise SystemExit(f"{BILI_HIVE_ENV} 指向的文件不存在：{hive}")
        return _parse_hive(hive)

    sess = os.environ.get(BILI_SESSDATA_ENV)
    if sess:
        # ★ 必须一起读 DedeUserID / bili_jct（2026-11-02 修）：
        #   只返回 sessdata 时，list_folders 拿 up_mid="" 请求
        #   /x/v3/fav/folder/created/list-all?up_mid= → **-400 请求错误**，
        #   而错误信息看着像凭证失效，实际是「凭证只带了一半」。
        #   同一份 .env 里三个变量本来就在（KB_BILI_SESSDATA / JCT / DEDEUSERID）。
        return {"sessdata": sess,
                "bili_jct": os.environ.get("KB_BILI_JCT", ""),
                "dedeuserid": os.environ.get("KB_BILI_DEDEUSERID", "")}

    # 扫码登录写进来的 .env
    env_sess = _env_file_value(BILI_SESSDATA_ENV)
    if env_sess:
        return {"sessdata": env_sess,
                "bili_jct": _env_file_value("KB_BILI_JCT") or "",
                "dedeuserid": _env_file_value("KB_BILI_DEDEUSERID") or ""}

    raise SystemExit(
        "未提供登录态。四种方式任选：\n"
        "  1) python qrlogin.py                 扫码登录（推荐，写入 .env）\n"
        "  2) 命令行加 --sessdata <你的 SESSDATA>\n"
        f"  3) export {BILI_SESSDATA_ENV}=<你的 SESSDATA>\n"
        f"  4) export {BILI_HIVE_ENV}=/path/to/account.hive"
        "（用客户端的话，指向它的登录态文件）")


def cookie_header(cred: dict) -> str:
    parts = [f"SESSDATA={cred['sessdata']}"]
    if cred.get("bili_jct"):
        parts.append(f"bili_jct={cred['bili_jct']}")
    if cred.get("dedeuserid"):
        parts.append(f"DedeUserID={cred['dedeuserid']}")
    return "; ".join(parts)


# ─────────────────────────── HTTP ───────────────────────────
def http_get(url: str, cookie: str | None = None, referer: str | None = None,
             raw: bool = False, timeout: int = 20):
    if DEBUG:
        dbg(f"GET {url[:120]}{'…' if len(url) > 120 else ''}")
    req = urllib.request.Request(url)
    req.add_header("User-Agent", UA)
    req.add_header("Referer", referer or "https://www.bilibili.com/")
    if cookie:
        # ★ 裸值必须补 SESSDATA= 前缀。load_credential() 返回的是【值】
        #   （47fd77…%2C1），不是 "SESSDATA=值"。把值直接塞进 Cookie 头，
        #   B站 视为未登录 —— 实测 player 接口：裸值 0 轨 / 带前缀 1 轨 / 不带 0 轨。
        #   后果是多P 逐 P 抓字幕时每 P 都返回空，看起来像「B站不给字幕」，
        #   而实际原因是请求没带登录态（Princeton 8P：修前 0 行，修后 9506 行）。
        req.add_header("Cookie", cookie if "=" in cookie else "SESSDATA=" + cookie)
    # ⚠ 重试（2026-11-06 TAOCP 审计）：原实现一次 urlopen 就抛，不区分
    #   「暂时性网络抖动」与「资源不存在」—— 而同文件 seg.so 的路径有 3 次退避重试。
    #   **同一项目两套策略，是遗漏不是设计。**
    #
    #   只对【可重试】的失败重试：连接异常（URLError/Timeout/socket）与
    #   429/500/502/503/504。404 / 403 / 业务 code≠0 一律立刻抛 ——
    #   重试它们不会变好，只会让「资源真的没了」看起来像网络问题。
    _RETRY_CODES = (429, 500, 502, 503, 504)
    _BACKOFF = (0.6, 1.8, 4.0)          # 三次，总最坏等 6.4 秒
    last = None
    for _attempt, _wait in enumerate(_BACKOFF + (None,)):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = r.read()
                if DEBUG:
                    dbg(f"  → HTTP {r.status}  {len(data)} 字节  "
                        f"ctype={r.headers.get('Content-Type')} "
                        f"cenc={r.headers.get('Content-Encoding')}")
            break
        except urllib.error.HTTPError as e:
            last = e
            retryable = e.code in _RETRY_CODES
            dbg(f"  ✗ HTTPError {e.code} {e.reason}  url={url[:100]}"
                + (f"  (第{_attempt+1}次，可重试)" if retryable and _wait else ""))
            if not retryable or _wait is None:
                raise
        except Exception as e:
            last = e
            # 区分「可能下次就好」与「永远不行」：
            #
            #   socket.gaierror（DNS 解析失败）  永久 —— 重试 4 次只多花 22 秒
            #   其余 URLError / timeout / OSError  暂时 —— 值得退避重试
            #
            # 实测（2026-11-06）：不可解析域名在未区分前耗时 **28.23 s**
            # （4 次 DNS 尝试各 ~5.5 s + 6.4 s 退避）。DNS 失败要么是域名错、
            # 要么是本机网络断了 —— 两种都不会因为等 4 秒而变好。
            import socket as _sock
            _reason = getattr(e, "reason", None)
            _dns_fail = isinstance(_reason, _sock.gaierror) or isinstance(e, _sock.gaierror)
            retryable = (not _dns_fail) and isinstance(
                e, (urllib.error.URLError, TimeoutError, OSError))
            dbg(f"  ✗ {type(e).__name__}: {e}  url={url[:100]}"
                + (f"  (第{_attempt+1}次，可重试)" if retryable and _wait else ""))
            if not retryable or _wait is None:
                raise
        if _wait:
            time.sleep(_wait)
    if raw:
        return data
    try:
        return json.loads(data.decode("utf-8"))
    except Exception as e:
        dbg(f"  ✗ JSON 解析失败: {e}  前 120 字节={data[:120]!r}")
        return None


# ─────────────────────────── 数据源 ───────────────────────────
def fetch_meta(bvid: str, ck: str) -> dict:
    j = http_get(f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}", ck)
    if not j or j.get("code") != 0:
        raise SystemExit(f"取视频信息失败：{j.get('message') if j else 'network error'}")
    d = j["data"]
    owner = d.get("owner") or {}
    # 补 owner_mid / pubdate / tname：屏蔽库按 UP 与分区过滤需要，
    # 生命周期按发布时间算新鲜度。tags 由 view 接口不返回，另取。
    tags = ""
    try:
        tj = http_get(f"https://api.bilibili.com/x/tag/archive/tags?bvid={bvid}", ck)
        if tj and tj.get("code") == 0:
            tags = ",".join(t.get("tag_name", "") for t in (tj.get("data") or []))
    except Exception:
        pass
    return {
        "bvid": bvid, "aid": d["aid"], "cid": d["cid"],
        "title": d["title"], "owner": owner.get("name", ""),
        "owner_mid": owner.get("mid", ""),
        "pubdate": d.get("pubdate", ""),
        "tname": d.get("tname", ""),
        "tags": tags,
        "duration": d["duration"], "desc": d.get("desc", ""),
        # pages：每个分P的 cid 与时长。
        #
        # 为什么必须带出来：`duration` 是【总时长】（所有分P之和），
        # 而抓取时用的是【单个 cid】—— 所以「字幕跨度 / duration」这个
        # 覆盖率判据对多P视频系统性偏低，会误杀正常字幕。
        # 实测：某个多P视频是 P1 横屏 + P2 竖屏，duration=1862s，
        # 而 P1 的字幕跨度 830s → 44.6% < 50% → 被校验丢弃。
        # 有了 pages 就能用「当前 cid 对应的时长」做判据。
        "pages": [{"cid": p.get("cid"), "page": p.get("page"),
                   "part": p.get("part"), "duration": p.get("duration")}
                  for p in (d.get("pages") or [])],
        "view": d["stat"]["view"], "like": d["stat"]["like"],
        "reply": d["stat"]["reply"], "danmaku": d["stat"]["danmaku"],
    }


def page_duration(meta: dict) -> int:
    """当前 cid 对应的分P时长；拿不到就退回总时长

    用途：字幕/弹幕的覆盖率判据该以【分P时长】为分母，
    否则多P视频会被系统性误判（见 fetch_meta 里 pages 的说明）。
    """
    cid = meta.get("cid")
    for p in (meta.get("pages") or []):
        if p.get("cid") == cid and p.get("duration"):
            return int(p["duration"])
    return int(meta.get("duration") or 0)


def fetch_subtitle(meta: dict, ck: str, verbose: bool = False) -> list[dict]:
    """对外接口：全部 P 的字幕拼成一个扁平列表，每条带 page_no

    ★ 为什么保留这个名字：调用方（fetcher.py:1141 与其它入口）把返回值当【列表】用
      （`len(subs)`），改成 dict 会打破所有下游。所以这里做扁平化，
      而「P 的边界」通过每条记录的 `page_no` 保留下来 —— 结构信息不丢。

    ★ offset 是【P 内相对值】，没有加全局偏移。要看全局时间轴请用 page_no +
      page_duration 自己算（渲染层的事）。在抓取层加偏移会污染源头事实。

    ★ 单 P 视频行为完全不变（pages 只有一项，结果与旧版一致），
      所以这个改动对已有条目无影响。
    """
    per_page = fetch_subtitles_all(meta, ck, verbose)
    out = []
    for no in sorted(per_page):
        d = per_page[no] or {}
        for x in (d.get("lines") or []):
            out.append({**x, "page_no": no, "page_duration": d.get("duration") or 0})
    return out

def _subtitle_of_cid(meta: dict, ck: str, cid: int, verbose: bool = False) -> list[dict]:
    """抓【指定 cid】的字幕 → 选「条目最多的中文轨」

    ★ 2026-11-02 修的强制 bug：本函数第一版按「优先级排序取第一条」，
      而 B 站同一视频常有多套中文字幕——
        · UP 上传的 zh-CN 常常残缺（甚至只有 1 条）
        · AI 生成的 ai-zh 才是完整的（实测某课 P1 有 1340 条）
      于是「取第一条」会在大多数视频上拿到几乎空的结果：
      8 个 P 的课只回来 193 行，而手动逐 P 探测 P1+P3 就有 2800 条。
      原版 fetch_subtitle() 的注释早就写了这一点（「选条目最多的」），
      这段逻辑在抽 _subtitle_of_cid 时被我丢了 —— 典型的「重构时丢了一条规则」。

    ★ 上限 4 条：避免对同一视频发太多请求；B 站一次最多返回 8 条轨，
      但中文轨通常 1~3 条，4 条足够覆盖「残缺 + 完整 + 双语」。
    """
    subs = {}
    for path in ("player/wbi/v2", "player/v2"):
        j = http_get(f"https://api.bilibili.com/x/{path}"
                     f"?aid={meta['aid']}&cid={cid}", ck)
        subs = ((j or {}).get("data") or {}).get("subtitle") or {}
        if subs.get("subtitles"):
            break
    items = subs.get("subtitles") or []
    if not items:
        if verbose:
            print("      cid=%s 无字幕轨（接口返回 0 条）" % cid)
        return []
    if verbose:
        print("      cid=%s 轨道：" % cid + "、".join(
            "%s(%s)" % (s.get("lan"), s.get("lan_doc", "")) for s in items))

    def is_zh(s):
        lan = (s.get("lan") or "").lower()
        return lan.startswith("zh") or lan.startswith("ai-zh")

    cands = [s for s in items if is_zh(s)] or items
    best, best_n, picked = [], -1, ""
    for cand in cands[:4]:
        url = cand.get("subtitle_url") or ""
        if url.startswith("//"):
            url = "https:" + url
        if not url:
            continue
        try:
            body = http_get(url, ck, raw=True)
            data = json.loads((body or b"").decode("utf-8"))
            entries = [{"from": round(float(x["from"]), 2),
                        "to": round(float(x["to"]), 2),
                        "text": (x.get("content") or "").strip()}
                       for x in (data.get("body") or [])
                       if (x.get("content") or "").strip()]
        except Exception as e:
            dbg(f"字幕轨 {cand.get('lan')} 下载/解析失败: {type(e).__name__}: {e}")
            continue
        if len(entries) > best_n:
            best, best_n, picked = entries, len(entries), cand.get("lan", "")
    if verbose:
        print("      cid=%s 选中 %s（%d 条）" % (cid, picked or "无", max(best_n, 0)))
    return best


def fetch_subtitles_all(meta: dict, ck: str, verbose: bool = False) -> dict:
    """遍历【全部 P】抓字幕 → {page_no: {cid, duration, lines}}

    ★ 为什么必须有（2026-11-02）：fetch_subtitle() 只用 meta['cid']（P1）。
      于是所有多 P 视频（长课/系列教程/合集）只抓到第一个 P：
        某算法课 8 P / 627 分钟 → max offset 75 分（= P1 时长）
        某前端长课 26 P / 276 分钟 → max offset 8 分（= P1 时长）

    ★ offset 保留【P 内相对值】，这里不加全局偏移 —— 全局时间轴是渲染层的事，
      在抓取层加偏移会把「P 内时间」这个源头事实永久污染。
    """
    pages = meta.get("pages") or [{"cid": meta.get("cid"), "page": 1,
                                   "duration": page_duration(meta)}]
    out = {}
    for p in pages:
        no = int(p.get("page") or 1)
        cid = p.get("cid")
        if not cid:
            continue
        lines = _subtitle_of_cid(meta, ck, cid, verbose=verbose)
        out[no] = {"cid": cid, "duration": p.get("duration") or 0, "lines": lines}
        if verbose:
            n_char = sum(len(x["text"]) for x in lines)
            print("      P%-3d cid=%-14s %5s 秒 · %3d 行 · %5d 字"
                  % (no, cid, p.get("duration") or "?", len(lines), n_char))
    return out


def _fetch_subtitle_one(meta: dict, ck: str, verbose: bool = False) -> list[dict]:
    """单个 cid 的字幕：player/v2 → subtitle_url（JSON，带时间戳）

    视频可能有多条字幕轨（AI 中文／UP 上传／多语言），接口返回顺序不保证稳定，
    因此按固定优先级选择，避免同一视频两次跑出不同结果。
    """
    # 接口选择很关键：player/v2 是"渐进式"返回（实测连续 8 次分别为 1/1/1/2/0/8/8/8 条轨），
    # 而 player/wbi/v2 稳定返回全部轨道。优先用后者，失败再回退。
    subs = {}
    for path in ("player/wbi/v2", "player/v2"):
        j = http_get(f"https://api.bilibili.com/x/{path}"
                     f"?aid={meta['aid']}&cid={meta['cid']}", ck)
        subs = ((j or {}).get("data") or {}).get("subtitle") or {}
        if subs.get("subtitles"):
            break
    items = subs.get("subtitles") or []
    if not items:
        return []
    if verbose:
        print("      可用字幕轨：" + "、".join(
            f"{s.get('lan')}({s.get('lan_doc', '')})" for s in items))

    # B站同一视频可能存在多套中文字幕：UP 上传的 zh-CN 常常残缺（甚至只有 1 条），
    # AI 生成的 ai-zh 才是完整的；且接口每次返回的轨道清单不稳定。
    # 因此把所有候选中文轨都取一遍，选条目最多的。
    def is_zh(s):
        lan = (s.get("lan") or "").lower()
        return lan.startswith("zh") or lan.startswith("ai-zh")

    cands = [s for s in items if is_zh(s)] or items
    best, best_n, picked_lan = None, -1, ""
    for s in cands[:4]:                       # 最多试 4 条，避免过度请求
        url = s.get("subtitle_url", "")
        if url.startswith("//"):
            url = "https:" + url
        if not url:
            continue
        try:
            body = http_get(url, ck, raw=True)
            data = json.loads((body or b"").decode("utf-8"))
            entries = [{"from": round(x["from"], 2), "to": round(x["to"], 2),
                        "text": x["content"].strip()}
                       for x in data.get("body", []) if x.get("content", "").strip()]
        except Exception as e:
            dbg(f"字幕轨 {s.get('lan')} 下载/解析失败: {type(e).__name__}: {e}")
            continue
        if DEBUG:
            dbg(f"字幕轨 {s.get('lan')} → {len(entries)} 条")
        if len(entries) > best_n:
            best, best_n, picked_lan = entries, len(entries), s.get("lan", "")
    if verbose and best is not None:
        print(f"      选中：{picked_lan}（{best_n} 条，取各中文轨中最完整的一条）")

    # 源头校验：跨度与视频时长是否合理 —— 不合理就丢弃，不返回
    #
    # 为什么在抓取环节就拦：实测 B站的 player/v2 对【没有 AI 字幕的视频】
    # 会返回无关的字幕（每次调用内容还不同）：
    #   某个 1363s 的视频
    #     第一次调用 → 438 条，内容「哈喽」「我现在在南京」（生活 vlog）
    #     第二次调用 →  31 条，内容「♪ 我的心 ♪」（歌词）
    #   两个都不是这个视频的。
    # 这类数据入库后虽然后续会被 select_evidence 排除（跨度判据），
    # 但白占了存储、白建了索引、还会干扰完整性检查。不如在源头丢掉。
    #
    # 判据与 extract.subtitle_suspect 一致：跨度 > 时长×1.5，或长视频覆盖 < 50%。
    #
    # 分母用【当前分P的时长】而不是总时长 —— 这是踩过的坑：
    #   duration 是多P视频的【总时长】，而字幕只覆盖当前分P。
    #   实测 一个多P视频（P1 横屏 + P2 竖屏，总时长 1862s）：
    #   P1 的字幕跨度 830s，用总时长算 ratio=44.6% < 50% → 正常字幕被丢弃。
    #   改用 page_duration(meta) 后，分母是 P1 的实际时长，判据才成立。
    dur = page_duration(meta)
    if best and dur > 0:
        last = max((x["from"] for x in best), default=0)
        ratio = last / dur
        if ratio > 1.5:
            dbg(f"字幕跨度 {last:.0f}s 远超时长 {dur}s（{ratio:.1f}x）→ 丢弃"
                f"（B站对无字幕视频会返回无关字幕）")
            return []
        if dur > 180 and ratio < 0.5:
            dbg(f"字幕仅覆盖 {ratio*100:.0f}%（{last:.0f}s / {dur}s）→ 丢弃"
                f"（可能是无关字幕或只抓到了片段）")
            return []

    return best or []


def _read_varint(buf: bytes, i: int):
    result, shift = 0, 0
    while True:
        b = buf[i]; i += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            break
        shift += 7
    return result, i


def parse_danmaku_protobuf(buf: bytes) -> list[dict]:
    """零依赖解析 DanmakuElem 序列（field 2=progress, 3=mode, 6=midHash, 7=content）"""
    out, i, n = [], 0, len(buf)
    while i < n:
        tag, i = _read_varint(buf, i)
        if (tag & 7) != 2:
            break
        ln, i = _read_varint(buf, i)
        elem, i = buf[i:i + ln], i + ln
        progress = mode = 0
        content = uid = ""
        j = 0
        while j < len(elem):
            t2, j = _read_varint(elem, j)
            f, w = t2 >> 3, t2 & 7
            if w == 0:
                v, j = _read_varint(elem, j)
                if f == 2:
                    progress = v
                elif f == 3:
                    mode = v
            elif w == 2:
                l2, j = _read_varint(elem, j)
                s = elem[j:j + l2]; j += l2
                if f == 7:
                    content = s.decode("utf-8", "replace")
                elif f == 6:
                    uid = s.decode("utf-8", "replace")
            elif w == 5:
                j += 4
            elif w == 1:
                j += 8
            else:
                break
        if content:
            out.append({"t": progress, "text": content, "mode": mode, "uid": uid})
    return out


def fetch_danmaku(meta: dict, ck: str, verbose: bool = False,
                  max_workers: int = 4) -> list[dict]:
    """弹幕：按 6 分钟分段遍历 seg.so 拿全

    并发策略：段数 > 4 时用线程池（长视频 40+ 段串行太慢），
    并发数限制在 4 并把间隔放在锁外，避免触发风控。

    注意：seg.so 偶尔返回 HTTP 304（B站的条件请求行为），需要重试；
    空段返回约 195 字节的合法空 protobuf，属正常（该段确实没弹幕）。
    """
    segs = int(meta["duration"] // (SEG_MS / 1000)) + 1
    ref = f"https://www.bilibili.com/video/av{meta['aid']}"

    def fetch_one(idx: int) -> list[dict]:
        url = (f"https://api.bilibili.com/x/v2/dm/web/seg.so"
               f"?type=1&oid={meta['cid']}&segment_index={idx}")
        for attempt in range(3):
            try:
                buf = http_get(url, ck, ref, raw=True, timeout=25)
                parsed = parse_danmaku_protobuf(buf or b"")
                if DEBUG and not parsed:
                    dbg(f"seg {idx} → 空（{len(buf or b'')} 字节，该段无弹幕属正常）")
                return parsed
            except urllib.error.HTTPError as e:
                if e.code == 304 and attempt < 2:      # 条件缓存 → 退避重试
                    dbg(f"seg {idx} → 304，第 {attempt + 1} 次重试")
                    time.sleep(1.0 * (attempt + 1))
                    continue
                dbg(f"seg {idx} → 放弃（HTTP {e.code}）")
                return []
            except Exception as e:
                dbg(f"seg {idx} → 放弃（{type(e).__name__}: {e}）")
                return []
        return []

    all_dm = []
    if segs <= 4:
        for idx in range(1, segs + 1):
            all_dm.extend(fetch_one(idx))
            time.sleep(0.25)                           # 温和限速
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as ex:
            for res in ex.map(fetch_one, range(1, segs + 1)):
                all_dm.extend(res)

    if verbose:
        print(f"      （共 {segs} 段，{'并发' if segs > 4 else '串行'}拉取）")
    # 去重：只处理【分段边界重叠】，不处理「同秒同话多人发」。
    #
    #   为什么 key 要带 uid（2026-11-06 TAOCP 审计）：
    #
    #     原 key = (t // 1000, text) —— 同一秒 + 同一文本就算重复。
    #     而那会吃掉「同一秒里不同用户发了同一句话」：
    #     「666」「前方高能」「这里笑了」这类，一秒内几十人是常态。
    #
    #     **而对弹幕来说，重复本身就是热度信号** —— 十条「666」说明那一刻
    #     好看，一条说明不了。原写法把 10 条压成 1 条，于是
    #     `highlights` / 弹幕密度 / 时间桶全部偏低。
    #
    #   而真正要治的是「分段边界重叠」：同一个 segment_index 因重试被取两次，
    #   那时 uid 也相同 —— 带上 uid 仍能挡住，且不会误伤。
    seen, dedup = set(), []
    for d in all_dm:
        key = (d["t"] // 1000, d["text"], d.get("uid") or "")
        if key in seen:
            continue
        seen.add(key)
        dedup.append(d)
    return dedup


def fetch_sub_replies(meta: dict, ck: str, root: str, ps: int = 10) -> list[dict]:
    """楼中楼：/x/v2/reply/reply（root 为一级评论 rpid）"""
    url = (f"https://api.bilibili.com/x/v2/reply/reply"
           f"?type=1&oid={meta['aid']}&root={root}&pn=1&ps={ps}")
    try:
        j = http_get(url, ck)
    except Exception:
        return []
    if not j or j.get("code") != 0:
        return []
    out = []
    for r in ((j.get("data") or {}).get("replies") or []):
        out.append({
            "user": (r.get("member") or {}).get("uname", ""),
            "text": ((r.get("content") or {}).get("message") or "").strip(),
            "like": r.get("like", 0),
        })
    return out


def fetch_replies(meta: dict, ck: str, limit: int = 200,
                  with_sub: bool = True, max_workers: int = 6) -> list[dict]:
    """评论：一级翻页 + 楼中楼并发拉取

    楼中楼只对 rcount>0 的评论取（限 25 条），并发数受限以避免触发风控。
    """
    out, pn = [], 1
    while len(out) < limit:
        url = (f"https://api.bilibili.com/x/v2/reply?type=1&oid={meta['aid']}"
               f"&pn={pn}&ps=20&sort=2")
        j = http_get(url, ck)
        if not j or j.get("code") != 0:
            if DEBUG:
                dbg(f"评论页 {pn} 终止: code={(j or {}).get('code')} "
                    f"msg={(j or {}).get('message')}")
            break
        replies = (j.get("data") or {}).get("replies") or []
        if not replies:
            dbg(f"评论页 {pn} 无数据，翻页结束")
            break
        for r in replies:
            out.append({
                "user": (r.get("member") or {}).get("uname", ""),
                "text": ((r.get("content") or {}).get("message") or "").strip(),
                "like": r.get("like", 0),
                "rcount": r.get("rcount", 0),
                "rpid": str(r.get("rpid", "")),
                "subs": [],
            })
        pn += 1
        time.sleep(0.35)

    if with_sub:
        targets = [x for x in out if x["rcount"] > 0][:25]
        if targets:
            with ThreadPoolExecutor(max_workers=max_workers) as ex:
                futs = {ex.submit(fetch_sub_replies, meta, ck, x["rpid"]): x for x in targets}
                for f in as_completed(futs):
                    try:
                        futs[f]["subs"] = f.result()
                    except Exception:
                        pass
    return out


def fetch_ad_segments(meta: dict) -> list[dict]:
    """广告段：bsbsb.top（SponsorBlock 众包数据，免费无需登录）

    注意：该服务校验 User-Agent，缺失时返回 403。
    """
    url = f"{AD_SERVER}/api/skipSegments?videoID={meta['bvid']}&cid={meta['cid']}"
    try:
        req = urllib.request.Request(url)
        req.add_header("User-Agent", UA)          # 必需，否则 403
        req.add_header("origin", "bili-digest")
        with urllib.request.urlopen(req, timeout=12) as r:
            data = json.loads(r.read().decode("utf-8"))
        if DEBUG:
            dbg(f"广告段 API → {len(data) if isinstance(data, list) else '?'} 个段")
    except Exception as e:
        dbg(f"广告段 API 失败（不影响其他数据源）: {type(e).__name__}: {e}")
        return []
    if not isinstance(data, list):
        return []
    out = []
    for seg in data:
        s = seg.get("segment") or []
        if len(s) >= 2:
            out.append({"start": round(float(s[0]), 2), "end": round(float(s[1]), 2),
                        "category": seg.get("category", ""),
                        "action": seg.get("actionType", "skip")})
    return sorted(out, key=lambda x: x["start"])


# ─────────────────────────── 处理 ───────────────────────────
def norm_text(s: str) -> str:
    """归一化：去空白与中英标点、折叠连续重复字（用于相似去重）"""
    if _NATIVE is not None:
        return _NATIVE.norm_text(s)
    s = re.sub(r"[\s，。！？、；：,.!?;:~…《》()（）\[\]【】\"'“”‘’\-—]", "", s)
    return re.sub(r"(.)\1{2,}", r"\1", s)


# ─────────────────────── RAG 层（本地向量检索）───────────────────────
# 依赖：sqlite-vec（0.3MB）+ fastembed + onnxruntime
# 嵌入模型：跟随 paths.EMBED_MODEL（当前 Qwen3-Embedding-0.6B-Q，1024 维）
# 说明：嵌入是"推理"不是"训练" —— 用现成模型编码文本，CPU 即可；
#       Qwen 的批量吞吐实测约 4.2 条/秒（batch=32），不要把 bge 的速度写死。
# 与 paths.EMBED_MODEL / paths.EMBED_DIM 保持一致
EMBED_MODEL = _PATHS_EMBED_MODEL
EMBED_DIM = _PATHS_EMBED_DIM
RAG_MODEL_DIR = Path(__file__).parent / "models"


def _load_rag():
    """懒加载向量依赖（没装也不影响主流程）"""
    try:
        os.environ.setdefault("HF_ENDPOINT", paths.HF_ENDPOINT)  # 国内镜像
        import sqlite_vec
        import numpy as np
        from fastembed import TextEmbedding
        model = TextEmbedding(model_name=EMBED_MODEL, cache_dir=str(RAG_MODEL_DIR))
        return sqlite_vec, np, model
    except ImportError as e:
        dbg(f"RAG 依赖缺失: {e}")
        raise SystemExit(
            "需要 RAG 依赖，请先安装：\n"
            "  pip install -i https://mirrors.aliyun.com/pypi/simple/ "
            "--trusted-host mirrors.aliyun.com sqlite-vec fastembed"
        )


def build_rag_index(db_path: Path, meta: dict, batch: int = 256) -> dict:
    """把弹幕/评论/字幕编码成向量，写入 sqlite-vec 虚拟表

    分块策略（带时间戳，便于定位引用）：
      · 弹幕：逐条（本身短，天然是块）
      · 评论：逐条（含楼中楼）
      · 字幕：按 30 秒窗口合并（单条字幕太碎，合并后语义完整）
    """
    sqlite_vec, np, model = _load_rag()
    con = sqlite3.connect(db_path)
    con.enable_load_extension(True)
    sqlite_vec.load(con)
    con.enable_load_extension(False)

    stats = {}
    plan = [
        ("danmaku",  "SELECT t_ms, text FROM danmaku",                       "danmaku"),
        ("reply",    "SELECT likes, text FROM reply",                        "reply"),
        ("subtitle", "SELECT t_from, text FROM subtitle",                    "subtitle"),
    ]
    for name, sql, mode in plan:
        rows = con.execute(sql).fetchall()
        if not rows:
            stats[name] = 0
            continue

        if mode == "subtitle":
            # 字幕按 30 秒窗口合并
            merged, cur_start, buf = [], None, []
            for t, txt in rows:
                if cur_start is None:
                    cur_start = t
                if t - cur_start > 30 and buf:
                    merged.append((cur_start, "".join(buf)))
                    cur_start, buf = t, []
                buf.append(txt)
            if buf:
                merged.append((cur_start, "".join(buf)))
            items = merged
        else:
            items = [(t, txt) for t, txt in rows if txt and txt.strip()]

        texts = [x[1] for x in items]
        metas = [x[0] for x in items]

        con.execute(f"DROP TABLE IF EXISTS vec_{name}")
        con.execute(
            f"CREATE VIRTUAL TABLE vec_{name} USING vec0("
            f"  emb float[{EMBED_DIM}] distance_metric=cosine,"
            f"  +meta float, +text text)"
        )
        n = 0
        for i in range(0, len(texts), batch):
            chunk = texts[i:i + batch]
            vecs = np.array(list(model.embed(chunk)), dtype=np.float32)
            con.executemany(
                f"INSERT INTO vec_{name}(emb, meta, text) VALUES (?,?,?)",
                [(v.tobytes(), float(metas[i + j]), chunk[j]) for j, v in enumerate(vecs)]
            )
            n += len(chunk)
        stats[name] = n
        if DEBUG:
            dbg(f"索引 {name}: {n} 条")
    con.commit()
    con.close()
    return stats


def rag_query(db_path: Path, question: str, top_k: int = 10,
              sources: list[str] | None = None) -> list[dict]:
    """检索：把问题编码后在 vec 表里找最相近的块"""
    sqlite_vec, np, model = _load_rag()
    con = sqlite3.connect(db_path)
    con.enable_load_extension(True)
    sqlite_vec.load(con)
    con.enable_load_extension(False)

    qv = np.array(list(model.query_embed([question]))[0], dtype=np.float32)
    hits = []
    for src in (sources or ["danmaku", "reply", "subtitle"]):
        try:
            rows = con.execute(
                f"SELECT text, meta, distance FROM vec_{src} "
                f"WHERE emb MATCH ? AND k = ? ORDER BY distance",
                (qv.tobytes(), top_k)
            ).fetchall()
        except Exception as e:
            dbg(f"检索 {src} 失败: {e}")
            continue
        for text, meta_val, dist in rows:
            hits.append({"source": src, "text": text,
                         "meta": meta_val, "score": 1.0 - dist})
    con.close()
    hits.sort(key=lambda x: -x["score"])
    return hits[:top_k]



# 规则分类参考 jnxyp/Bilibili-Block-List（440★ 的正则屏蔽列表）的分类思路，
# 但只保留"结构性"噪声特征 —— 原库 2018 年停更，具体梗与政治敏感项已过时，
# 照抄会误杀。这里过滤的是与内容无关的刷屏/灌水/无信息项。
NOISE_RULES = [
    (r"^[\s\?\!\.。，、~～…！？；：'\"“”\-—_=+*#@￥$%^&()（）\[\]{}<>《》|\\/]+$", "纯符号"),
    (r"^\W*(.)\1{4,}\W*$", "单字重复"),
    (r"^[\U0001F000-\U0001FAFF\u2190-\u21FF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D\s]+$", "纯emoji"),
    (r"^.{0,5}第[\d一二三四五六七八九十百千万零两俩]{1,5}.{0,5}$", "抢前排"),
    (r"^(前|沙发|板凳|路过|飘过|打卡|签到|来了|前排|马克|顶|留名)[\s!！~～。]{0,3}$", "灌水"),
    (r"^\d{1,2}[:：]\d{2}([:：]\d{2})?$", "时间打卡"),
    (r"^(233+|666+|www+|hhh+|awa|qwq|orz|QAQ|OTZ|TAT)[\s!！~～。]{0,4}$", "无意义梗"),
    (r"^[\U0001F300-\U0001FAFF]{0,3}$", "空"),
]
# 单字但通常有意义的，不按"过短"处理
SHORT_OK = set("好顶赞牛妙稳中典绝真实对错是否神强快慢高低大小多少")


def noise_reason(text: str) -> str | None:
    """返回噪声类型；None 表示保留"""
    t = text.strip()
    if not t:
        return "空"
    for pat, name in NOISE_RULES:
        if re.match(pat, t, re.UNICODE):
            return name
    # 2 字以内：少数有意义单字放行，其余视为无信息
    core = re.sub(r"[\s\W_]", "", t)
    if len(core) <= 1 and core not in SHORT_OK:
        return "过短"
    return None


# 中文虚词/口水词，做关键词提取时排除
STOPWORDS = {
    # 代词 / 指示
    "这个", "那个", "什么", "怎么", "我们", "你们", "他们", "自己", "这些", "那些",
    "这样", "那样", "一样", "这里", "那里", "这是", "那是", "家伙", "事儿",
    # 连词 / 副词 / 动词虚化
    "因为", "所以", "但是", "如果", "还是", "已经", "可能", "应该", "真的", "其实",
    "而且", "然后", "不过", "只是", "虽然", "即使", "没有", "知道", "感觉", "可以",
    # 泛化名词
    "视频", "弹幕", "评论", "东西", "地方", "事情", "问题", "时候", "现在", "感觉",
    # 口水应答
    "哈哈", "哈哈哈", "算了", "不是", "就是", "于是", "一下子",
}
# 语气/虚字符：短词里含这些字，多半是口水组合，不是语义焦点
STOP_CHARS = set("吗呢吧啊哦嗯哈嘿诶唉呀哇咦哟的了吧着过很就也还都才又要会能可不")


def extract_keywords(texts: list[str], top_n: int = 20) -> list[tuple[str, int]]:
    """提取语义焦点词

    思路：弹幕里反复出现的实词，正是"大家在讨论什么"——这些词与 LLM 的
    词元高度重合，是压缩时最该保留的信号。用 2-6 字中文滑窗做频次统计，
    并排除含语气字的短词组合（否则"我吗""是吧"这类口水词会混进来）。
    """
    from collections import Counter
    c = Counter()
    for t in texts:
        # 按标点/空格切成短语，避免固定滑窗把长句截断（如"这家伙在说什"）
        for seg in re.split(r"[，。！？、；：,\.!\?;:~\s（）()\[\]【】《》\"'“”‘’]+", t):
            seg = seg.strip()
            if not (2 <= len(seg) <= 12):
                continue
            if seg in STOPWORDS:
                continue
            if all(ch in STOP_CHARS for ch in seg):
                continue
            if len(seg) <= 3 and any(ch in STOP_CHARS for ch in seg):
                continue
            c[seg] += 1
    # 过滤被更长词包含的短词（"若娜"被"若娜瓦"包含）
    items = [(w, n) for w, n in c.most_common(top_n * 5) if n >= 3]
    keep = []
    for w, n in items:
        if any(w != o and w in o and on >= n for o, on in items):
            continue
        keep.append((w, n))
        if len(keep) >= top_n:
            break
    return keep


def compress_danmaku(dms: list[dict], per_bucket: int = 8, verbose: bool = False) -> dict:
    """弹幕压缩流水线：噪声过滤 → 去重 → 高频聚合 → 关键词 → 时间轴分桶"""
    if not dms:
        return {"buckets": [], "top": [], "keywords": [], "noise": {}, "stats": {}}

    # ① 噪声过滤（颜文字/单字刷屏/灌水/抢前排等）
    noise = Counter()
    kept = []
    for d in dms:
        reason = noise_reason(d["text"])
        if reason:
            noise[reason] += 1
        else:
            kept.append(d)

    # ② 去重（精确 + 归一化）
    exact = Counter(d["text"] for d in kept)
    norm_groups = Counter()
    for text, cnt in exact.items():
        norm_groups[norm_text(text)] += cnt

    # ③ 高频聚合（>=3 次只留一条 + 次数）
    top = [(t, c) for t, c in exact.most_common() if c >= 3]

    # ④ 语义焦点词（与 LLM 词元重合的部分）
    keywords = extract_keywords([d["text"] for d in kept], top_n=20)

    # ⑤ 时间轴分桶（复用弹幕天然的 6 分钟分段边界）
    buckets = {}
    for d in kept:
        buckets.setdefault(int(d["t"] // SEG_MS), []).append(d)
    bucket_out = []
    for b in sorted(buckets):
        items = buckets[b]
        cnt = Counter(x["text"] for x in items)
        picked = []
        for text, c in cnt.most_common(per_bucket):
            picked.append({"t": round(next(x["t"] for x in items if x["text"] == text) / 1000, 1),
                           "text": text, "n": c})
        bucket_out.append({
            "range": f"{b * 360 // 60}:00-{(b + 1) * 360 // 60}:00",
            "count": len(items), "uniq": len(cnt), "samples": picked,
        })

    return {
        "buckets": bucket_out,
        "top": top[:20],
        "keywords": keywords,
        "noise": dict(noise),
        "stats": {
            "raw": len(dms), "noise": sum(noise.values()), "kept": len(kept),
            "exact_uniq": len(exact), "norm_uniq": len(norm_groups),
            "chars_raw": sum(len(d["text"]) for d in dms),
            "chars_kept": sum(len(d["text"]) for d in kept),
            "chars_uniq": sum(len(t) for t in exact),
        },
    }


def strip_ad_from_danmaku(dms: list[dict], ads: list[dict]) -> tuple[list[dict], int]:
    """按广告段剔除弹幕（弹幕时间单位是毫秒）"""
    if not ads or not dms:
        return dms, 0
    kept, removed = [], 0
    for d in dms:
        sec = d["t"] / 1000.0
        if any(a["start"] <= sec <= a["end"] for a in ads):
            removed += 1
        else:
            kept.append(d)
    return kept, removed


def strip_ad_from_subtitle(subs: list[dict], ads: list[dict]) -> tuple[list[dict], list[dict]]:
    """按广告段剔除字幕；返回 (干净字幕, 被剔除的条目)"""
    if not ads or not subs:
        return subs, []
    kept, removed = [], []
    for s in subs:
        mid = (s["from"] + s["to"]) / 2
        hit = next((a for a in ads if a["start"] <= mid <= a["end"]), None)
        if hit:
            removed.append({**s, "ad_category": hit["category"]})
        else:
            kept.append(s)
    return kept, removed


def compress_replies(reps: list[dict], top_n: int = 40, sub_top: int = 3) -> dict:
    """评论压缩：去重 + 按热度排序 + 楼中楼折叠（楼中楼只留赞数最高的几条）"""
    if not reps:
        return {"top": [], "stats": {}}
    by_like = sorted(reps, key=lambda x: x["like"], reverse=True)
    seen, picked = set(), []
    for r in by_like:
        key = norm_text(r["text"])[:40]
        if key in seen or not r["text"]:
            continue
        seen.add(key)
        item = dict(r)
        subs = sorted(r.get("subs") or [], key=lambda x: x.get("like", 0), reverse=True)
        item["subs"] = subs[:sub_top]
        item["subs_total"] = len(r.get("subs") or [])
        picked.append(item)
        if len(picked) >= top_n:
            break
    n_subs = sum(len(r.get("subs") or []) for r in reps)
    return {
        "top": picked,
        "stats": {
            "total": len(reps), "uniq": len(seen), "subs": n_subs,
            "chars_raw": (sum(len(r["text"]) for r in reps)
                          + sum(len(s["text"]) for r in reps for s in (r.get("subs") or []))),
        },
    }


# ─────────────────────────── 输出 ───────────────────────────
def save_sqlite(path: Path, meta, subs, dms, reps, ads, sources=None):
    con = sqlite3.connect(path)
    c = con.cursor()
    c.executescript("""
        DROP TABLE IF EXISTS meta; DROP TABLE IF EXISTS subtitle;
        DROP TABLE IF EXISTS danmaku; DROP TABLE IF EXISTS reply;
        DROP TABLE IF EXISTS reply_sub; DROP TABLE IF EXISTS ad;
        CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);
        CREATE TABLE subtitle(t_from REAL, t_to REAL, text TEXT);
        CREATE TABLE danmaku(t_ms INTEGER, text TEXT, mode INTEGER, uid TEXT);
        CREATE TABLE reply(rpid TEXT, user TEXT, text TEXT, likes INTEGER, rcount INTEGER);
        CREATE TABLE reply_sub(root_rpid TEXT, user TEXT, text TEXT, likes INTEGER);
        CREATE TABLE ad(t_start REAL, t_end REAL, category TEXT);
    """)
    rows = [(k, str(v)) for k, v in meta.items()]
    # 完成标记：记下【本次实际抓了哪些源】。
    #
    # 为什么需要它（实测踩到）：下游用「raw.sqlite 存在」判断「已抓」，
    # 但抓取中途失败会留下残档 —— 表建好了、meta 有数据、其它表全空
    # （实测某条抓残档：32KB、meta 15 行、四张内容表 0 行）。
    # 于是它被判「已抓」，永远不会补 —— 一条静默的永久缺口。
    #
    # 而「内容表为空」又不能单独作为判据：有的视频本来就没字幕（纯画面/音乐），
    # 那类会被误判成「抓残」而无限重抓。
    #
    # 所以让抓取端自己说清楚：【我跑完了，抓的是这几路】。
    # 有了它，「本来就没有」与「没抓到」就能区分开。
    if sources:
        rows.append(("_done_sources", ",".join(sorted(sources))))
    elif isinstance(meta, dict) and "_done_sources" in meta:
        rows.append(("_done_sources", str(meta["_done_sources"])))
    c.executemany("INSERT INTO meta VALUES(?,?)", rows)
    c.executemany("INSERT INTO subtitle VALUES(?,?,?)", [(s["from"], s["to"], s["text"]) for s in subs])
    c.executemany("INSERT INTO danmaku VALUES(?,?,?,?)", [(d["t"], d["text"], d["mode"], d["uid"]) for d in dms])
    c.executemany("INSERT INTO reply VALUES(?,?,?,?,?)",
                  [(r.get("rpid", ""), r["user"], r["text"], r["like"], r.get("rcount", 0)) for r in reps])
    sub_rows = [(r.get("rpid", ""), s["user"], s["text"], s.get("like", 0))
                for r in reps for s in (r.get("subs") or [])]
    if sub_rows:
        c.executemany("INSERT INTO reply_sub VALUES(?,?,?,?)", sub_rows)
    c.executemany("INSERT INTO ad VALUES(?,?,?)", [(a["start"], a["end"], a["category"]) for a in ads])
    con.commit()
    con.close()


def build_digest(meta, subs, clean_subs, removed_subs, dm_c, rep_c, ads, sources,
                 dm_removed: int = 0) -> str:
    L = []
    A = L.append
    A(f"# {meta['title']}")
    A("")
    A(f"- UP：{meta['owner']}　时长：{meta['duration']}s　"
      f"播放：{meta['view']}　点赞：{meta['like']}　"
      f"评论：{meta['reply']}　弹幕：{meta['danmaku']}")
    A(f"- 数据源：{'、'.join(sources)}")
    A("")

    if ads and "ad" in sources:
        A("## 广告/非正片段落（已按此排除字幕与弹幕）")
        for a in ads:
            A(f"- {a['start']:.0f}s – {a['end']:.0f}s　[{a['category']}]　action={a['action']}")
        A(f"- 字幕剔除 {len(removed_subs)} 条（{len(subs)} → {len(clean_subs)}）"
          f"　弹幕剔除 {dm_removed} 条")
        A("")

    if "sub" in sources and clean_subs:
        A("## 正片字幕（主干）")
        for s in clean_subs:
            A(f"[{int(s['from']) // 60:02d}:{int(s['from']) % 60:02d}] {s['text']}")
        A("")

    if "dm" in sources and dm_c.get("buckets"):
        st = dm_c["stats"]
        A("## 弹幕")
        A(f"- 原始 {st['raw']} 条 → 滤除噪声 {st['noise']} 条 → 保留 {st['kept']} 条")
        if dm_c.get("noise"):
            detail = "、".join(f"{k} {v}" for k, v in
                              sorted(dm_c["noise"].items(), key=lambda x: -x[1]))
            A(f"- 噪声分布：{detail}")
        A(f"- 精确去重后 {st['exact_uniq']} 种　归一化后 {st['norm_uniq']} 种")
        A(f"- 字符数 {st['chars_raw']} → {st['chars_kept']}（过滤后）"
          f" → {st['chars_uniq']}（去重后）")
        A("")

        if dm_c.get("keywords"):
            A("### 语义焦点词（高频实词，压缩时最该保留的信号）")
            A("　" + "　".join(f"{w}({n})" for w, n in dm_c["keywords"]))
            A("")

        if dm_c["top"]:
            A("### 高频弹幕（≥3 次，只留一条 + 次数）")
            A("　" + "　".join(f"{t}({c})" for t, c in dm_c["top"]))
            A("")

        A("### 时间轴代表弹幕")
        for b in dm_c["buckets"]:
            A(f"**[{b['range']}]** {b['count']}条/{b['uniq']}种")
            for sp in b["samples"]:
                n = f" ×{sp['n']}" if sp["n"] > 1 else ""
                A(f"  - {sp['t']}s {sp['text']}{n}")
        A("")

    if "reply" in sources and rep_c.get("top"):
        st = rep_c["stats"]
        A("## 评论精选")
        A(f"- 抓取 {st['total']} 条（含楼中楼 {st.get('subs', 0)} 条），"
          f"去重后按热度取前 {len(rep_c['top'])} 条")
        for r in rep_c["top"]:
            rc = f"（{r['rcount']} 回复）" if r.get("rcount") else ""
            A(f"- 👍{r['like']} **{r['user']}**{rc}：{r['text'][:200]}")
            for s in r.get("subs") or []:
                A(f"    └ 👍{s.get('like', 0)} {s['user']}：{s['text'][:120]}")
        A("")
    return "\n".join(L)


# ─────────────────────────── 主流程 ───────────────────────────
def main() -> int:
    ap = argparse.ArgumentParser(description="B站视频多源整合摘要")
    ap.add_argument("target", help="BV 号 / av 号 / 完整 URL")
    ap.add_argument("--sources", default="meta,sub,dm,reply,ad",
                    help="数据源（逗号分隔）：meta,sub,dm,reply,ad")
    ap.add_argument("--strip-ad", action="store_true", help="按广告段排除字幕与弹幕")
    ap.add_argument("--dm-per-bucket", type=int, default=8, help="每个时间桶保留弹幕数")
    ap.add_argument("--reply-limit", type=int, default=200, help="评论抓取上限")
    ap.add_argument("--reply-top", type=int, default=40, help="评论精选条数")
    ap.add_argument("--sub-reply-top", type=int, default=3, help="每条评论保留的楼中楼条数")
    ap.add_argument("--no-sub-reply", action="store_true", help="不抓楼中楼")
    ap.add_argument("--sessdata", default=None, help="手动指定 SESSDATA")
    ap.add_argument("--out", default=None, help="输出根目录（默认 ./bili-digest-out）")
    ap.add_argument("--debug", action="store_true",
                    help="打印请求/异常细节到 stderr（排查用，不影响正常输出）")
    # ── RAG 层（本地向量检索，需 sqlite-vec + fastembed）──
    ap.add_argument("--build-index", action="store_true",
                    help="建立向量索引（弹幕/评论/字幕编码入库，可重复执行覆盖）")
    ap.add_argument("--ask", default=None, metavar="问题",
                    help="对已建索引的视频提问，检索相关片段")
    ap.add_argument("--top-k", type=int, default=10, help="检索返回条数")
    ap.add_argument("--rag-sources", default="danmaku,reply,subtitle",
                    help="检索范围：danmaku,reply,subtitle")
    args = ap.parse_args()

    global DEBUG
    DEBUG = args.debug
    if DEBUG:
        print("[dbg] debug 模式开启", file=sys.stderr)

    # 解析目标
    m = re.search(r"(BV[0-9A-Za-z]{10})", args.target)
    if not m:
        raise SystemExit("未能从参数中识别 BV 号")
    bvid = m.group(1)
    sources = [s.strip() for s in args.sources.split(",") if s.strip()]

    cred = load_credential(args.sessdata)
    ck = cookie_header(cred)
    print(f"[1/5] 凭证就绪（SESSDATA 长度 {len(cred['sessdata'])}）")

    # 元数据（始终需要：拿 aid/cid/时长）
    meta = fetch_meta(bvid, ck)
    print(f"[2/5] {meta['title']}　{meta['duration']}s　弹幕声明 {meta['danmaku']} 条")

    base = Path(args.out) if args.out else Path("bili-digest-out")
    outdir = base / bvid
    outdir.mkdir(parents=True, exist_ok=True)

    subs, dms, reps, ads = [], [], [], []
    # 四个数据源互不依赖（都只吃 meta），并发抓取。
    # 原先串行：字幕 + 弹幕 + 评论 + 广告逐个等待，耗时是四者之和；
    # 它们的瓶颈都是网络往返，串行等于把延迟累加。
    # 注意：并发时各源的 verbose 输出会交错，所以统一在抓完后打印。
    # ★ 专栏（cv 号）走另一条 API：它没有字幕轨，正文要从 /x/article/view 取。
    #
    # 此前 bili_shelf.sync_up_articles 只写 video/membership 表（标题、summary、
    # 播放量），而正文抓取函数 fetch_article_text 写好了却零引用 —— 于是专栏进了库
    # 但一个内容块都没有，检索里完全不可见（实测库里那条专栏块数为 0）。
    #
    # 接在这里而不是 sync 阶段：sync 只搬元数据、不该出网；正文属于「采集」，
    # 与字幕/评论/弹幕同级，正好由 sources 控制。
    _is_cv = str(bvid).lower().startswith("cv")
    if _is_cv and "sub" in sources:
        try:
            from bili_digest.ingest import bili_shelf as _shelf
            # 注意传 cred（dict）不是 ck（cookie 字符串）——
            # fetch_article_text 走 request_json(cred=...)，与 fetch_subtitle 的
            # 签名（ck: str）不同。这里传错过一次，TypeError 会在抓取时才暴露。
            subs = _shelf.fetch_article_text(cred, str(bvid)[2:])
        except Exception as e:
            print(f"  [!] 专栏正文抓取失败: {type(e).__name__}: {str(e)[:60]}")

    jobs = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        if "sub" in sources and not _is_cv:
            jobs["sub"] = ex.submit(fetch_subtitle, meta, ck, False)
        if "dm" in sources:
            jobs["dm"] = ex.submit(fetch_danmaku, meta, ck, False)
        if "reply" in sources:
            jobs["reply"] = ex.submit(fetch_replies, meta, ck,
                                      args.reply_limit, not args.no_sub_reply)
        if "ad" in sources:
            jobs["ad"] = ex.submit(fetch_ad_segments, meta)

        # 逐源收结果：任一源失败不影响其它源（原串行版会直接中断整轮）
        failed = []
        for key, fut in jobs.items():
            try:
                r = fut.result()
            except Exception as e:
                failed.append((key, f"{type(e).__name__}: {str(e)[:70]}"))
                continue
            if key == "sub":
                subs = r
            elif key == "dm":
                dms = r
            elif key == "reply":
                reps = r
            elif key == "ad":
                ads = r

    # 统一打印（并发抓完后，顺序稳定）
    if "sub" in sources:
        print(f"[3/5] 字幕 {len(subs)} 条")
    if "dm" in sources:
        print(f"[4/5] 弹幕 {len(dms)} 条（声明 {meta['danmaku']} 条，"
              f"拿全率 {round(len(dms) / max(meta['danmaku'], 1) * 100)}%）")
    if "reply" in sources:
        n_subs = sum(len(r.get("subs") or []) for r in reps)
        print(f"[5/5] 评论 {len(reps)} 条（楼中楼 {n_subs} 条）")
    if "ad" in sources:
        print(f"      广告段 {len(ads)} 个")
    for key, msg in failed:
        print(f"      [!] {key} 抓取失败（其余源继续）: {msg}")

    # 按广告段排除：字幕与弹幕都排除（不只是字幕）
    if args.strip_ad and ads:
        clean_subs, removed_subs = strip_ad_from_subtitle(subs, ads)
        clean_dms, dm_removed = strip_ad_from_danmaku(dms, ads)
    else:
        clean_subs, removed_subs = subs, []
        clean_dms, dm_removed = dms, 0

    dm_c = compress_danmaku(clean_dms, args.dm_per_bucket)
    rep_c = compress_replies(reps, args.reply_top, args.sub_reply_top)

    # 入库用全量（一条不丢、可回溯）；digest 用过滤+去广告后的压缩视图
    save_sqlite(outdir / "raw.sqlite", meta, subs, dms, reps, ads,
                sources=sources)

    # ── RAG 层 ──
    if args.build_index:
        print("  [RAG] 建立向量索引…")
        t0 = time.time()
        try:
            st = build_rag_index(outdir / "raw.sqlite", meta)
            total = sum(st.values())
            print(f"  [RAG] 索引完成：{total} 条向量（{time.time()-t0:.1f}s）"
                  f"  明细 {st}")
        except SystemExit as e:
            print(f"  [RAG] 跳过：{e}")

    if args.ask:
        try:
            rag_srcs = [s.strip() for s in args.rag_sources.split(",") if s.strip()]
            hits = rag_query(outdir / "raw.sqlite", args.ask,
                             top_k=args.top_k, sources=rag_srcs)
            print(f"\n【检索】{args.ask}")
            if not hits:
                print("  无结果（索引尚未建立？先跑 --build-index）")
            for h in hits:
                if h["source"] == "danmaku":
                    m, s = divmod(int(h["meta"] / 1000), 60)
                    loc = f"[{m:02d}:{s:02d}]"
                elif h["source"] == "reply":
                    loc = f"[👍{int(h['meta'])}]"
                else:
                    m, s = divmod(int(h["meta"]), 60)
                    loc = f"[{m:02d}:{s:02d}]"
                print(f"  {h['score']:.3f} {loc:>10}  {h['text'][:90]}")
        except SystemExit as e:
            print(f"  [RAG] 跳过：{e}")

    digest = build_digest(meta, subs, clean_subs, removed_subs, dm_c, rep_c, ads,
                          sources, dm_removed)
    (outdir / "digest.md").write_text(digest, encoding="utf-8")
    (outdir / "stats.json").write_text(json.dumps({
        "meta": meta, "sources": sources,
        "subtitle": {"raw": len(subs), "kept": len(clean_subs),
                     "stripped": len(removed_subs)},
        "danmaku": {**dm_c["stats"], "ad_stripped": dm_removed,
                    "noise_detail": dm_c.get("noise", {})},
        "danmaku_keywords": dm_c.get("keywords", []),
        "reply": rep_c["stats"], "ad_segments": ads,
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n输出目录：{outdir}")
    print(f"  raw.sqlite   全量数据（可回溯任意一条）")
    print(f"  digest.md    整合视图 {len(digest)} 字符")
    print(f"  stats.json   统计摘要")


if __name__ == "__main__":
    main()
