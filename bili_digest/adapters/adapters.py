#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
adapters —— 平台适配层

为什么要有这一层：
  采集逻辑天然平台相关（B站用 seg.so 取弹幕、用 wbi 搜索），
  但存储与检索是平台无关的。把这层隔离出来，
  接 YouTube / 知乎 时只需实现一个新的 Adapter，不动 schema 与检索。

契约（Adapter 必须实现）：
  platform              平台标识，进 uid 前缀
  fetch_item(id)        取元数据 → dict（字段名对齐 core_schema.upsert_item）
  fetch_blocks(id)      取内容块 → list[dict]（对齐 add_block）
  search(query)         搜索 → list[dict]（元数据形态）
  list_collections()    列收藏夹 → list[dict]
  fetch_collection(id)  取收藏夹内容 → list[dict]

已实现：BilibiliAdapter（复用 fetcher.py / bili_shelf.py 的既有函数，
        不重写采集逻辑，避免重复维护两套解析）
未实现：YouTubeAdapter / ZhihuAdapter（占位，接口已定）

导入器 import_digest()：把 bili_digest 的输出（raw.sqlite）导入通用知识库，
过程中执行屏蔽过滤与生命周期分级 —— 被屏蔽的内容根本不入库。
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
from urllib.parse import urlparse
import tempfile
import subprocess

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

HERE = Path(__file__).parent

from bili_digest.distill.classify import norm_tags
from bili_digest.schema.core_schema import (KIND_BODY, KIND_COMMENT, KIND_DANMAKU, KIND_META, KIND_SUBTITLE,
                         add_block, add_tag, connect, is_blocked, load_blocklist,
                         log_job, make_uid, upsert_item)
from bili_digest.quality.lifecycle import decide

SUB_WINDOW_SEC = 30        # 字幕合并窗口：单条太碎，合并后语义完整


class Adapter:
    """平台适配器基类（契约）"""
    platform = "generic"
    # ★ 实现类显式置 True。占位类不实例化能力探测：cmd_adapter 过去先调
    #   get_adapter()，而基类没有 __init__ 会先抛 TypeError，被通用 except
    #   吞成「需要凭证」，真正写的「占位（接口已定）」分支永远走不到。
    implemented = False

    def __init__(self, cred: dict | None = None):
        self.cred = cred

    def fetch_item(self, item_id: str) -> dict:
        raise NotImplementedError

    def fetch_blocks(self, item_id: str) -> list[dict]:
        raise NotImplementedError

    def search(self, query: str, page: int = 1) -> list[dict]:
        raise NotImplementedError

    def list_collections(self) -> list[dict]:
        raise NotImplementedError

    def fetch_collection(self, collection_id: str, page: int = 1) -> list[dict]:
        raise NotImplementedError

    def list_followings(self, uid: str = "", limit: int = 50) -> list[dict]:
        """这个账号【关注】的人 —— 用于「主动汲取」

        与 list_collections 的区别：收藏夹是「已经决定要留的」，
        关注列表是「值得持续看的」—— 后者才能发现【还没收藏】的新内容。
        """
        raise NotImplementedError

    def list_uploads(self, author_uid: str, page: int = 1) -> list[dict]:
        """某个 UP 的投稿列表 —— 返回与 search 相同的归一格式

        归一格式的意义见 do_search 的注释：调用方不必知道平台字段名
        （bvid / mid / play / "12:34" 那些差异都收敛在这一层）。
        """
        raise NotImplementedError


class BilibiliAdapter(Adapter):
    """B站适配器

    复用既有实现：
      bili_digest.load_credential / fetch_meta / fetch_subtitle /
                 fetch_danmaku / fetch_replies / fetch_ad_segments
      bili_shelf.list_folders / search_video / Throttle
    这样分P、WBI、seg.so 分段的处理只有一份实现。
    """

    platform = "bilibili"
    implemented = True

    def __init__(self, cred: dict | None = None):
        from bili_digest.ingest import fetcher as bd
        from bili_digest.ingest import bili_shelf as bs
        self.bd, self.bs = bd, bs
        self.cred = cred or bd.load_credential()
        self.cookie = bd.cookie_header(self.cred)
        self.throttle = bs.Throttle()

    def fetch_item(self, item_id: str) -> dict:
        """取元数据。

        注意字段来源：bili_digest.fetch_meta 返回的是**扁平**字段
        （owner / owner_mid 都是字符串），不是 B站原始的嵌套 owner 对象。
        早先这里按嵌套写（meta["owner"].get("mid")），因为从未有路径
        走到这一支，错误一直藏着 —— 直到 chain 发现的新条目需要建 item 时暴露。
        """
        meta = self.bd.fetch_meta(item_id, self.cookie)
        return {
            "platform": self.platform,
            "item_id": meta.get("bvid") or item_id,
            "title": meta.get("title"),
            "url": f"https://www.bilibili.com/video/{meta.get('bvid') or item_id}",
            "author_uid": str(meta.get("owner_mid") or ""),
            "author_name": meta.get("owner"),
            "published_at": meta.get("pubdate"),
            "duration_sec": meta.get("duration"),
            "cover": meta.get("pic"),
            "language": "zh",
            "extras": {
                "aid": meta.get("aid"),
                "cid": meta.get("cid"),
                "tname": meta.get("tname"),          # 分区名（屏蔽用）
                "desc": meta.get("desc"),
                "tags": norm_tags(meta.get("tags")),
                "view": meta.get("stat_view") or meta.get("view"),
                "danmaku": meta.get("stat_danmaku") or meta.get("danmaku"),
                "reply": meta.get("stat_reply") or meta.get("reply"),
                "favorite": meta.get("stat_favorite") or meta.get("favorite"),
                # pages / cid 必须带进 extras：
                #   1) subtitle_suspect 要用「分P时长」而不是总时长做覆盖率判据
                #      （多P视频用总时长会系统性误判，见该函数的说明）
                #   2) 抓取与分P定位需要 cid
                "cid": meta.get("cid"),
                "pages": meta.get("pages") or [],
            },
        }

    def fetch_blocks(self, item_id: str) -> list[dict]:
        bd = self.bd
        meta = bd.fetch_meta(item_id, self.cookie)
        bvid = meta.get("bvid") or item_id
        out = []

        # 1) meta 块：标题 + 简介合成。覆盖率 100%，作为第一层检索
        desc = (meta.get("desc") or "").strip()
        meta_text = f"{meta.get('title') or ''}\n{desc}".strip()
        if meta_text:
            out.append({"kind": KIND_META, "text": meta_text, "offset_sec": None,
                        "seq": 0, "author": None,
                        "weight": (meta.get("stat") or {}).get("view")})

        # 2) 字幕：按时间窗口合并
        try:
            # bili_digest 的签名是 (meta, ck, ...) —— 统一收 meta dict，
            # 不是拆开传 (bvid, aid, cid)。这里原先按旧签名调，抛 TypeError
            # 又被下面的 except 吞掉，于是静默降级成「只有 meta 块」。
            subs = bd.fetch_subtitle(meta, self.cookie) or []
        except Exception as e:
            # ★ 这里曾经静默吞掉一切异常，于是「抓字幕失败」表现为「这个视频没字幕」。
            #   实测过一次：fetch_subtitle 直接调能拿 9512 条（8 个 P 全覆盖），
            #   但走 kb fetch 时 blocks=0 —— 因为这里把异常吃了，下游只看到空列表。
            #   现在至少喊出来，否则下次还是同样形状。
            print(f"  [!] 字幕抓取失败：{type(e).__name__}: {str(e)[:100]}")
            subs = []
        # fetch_subtitle 返回 list[dict]：{"from","to","text","page_no","page_duration"}
        #
        # ★ 必须【按 P 分组后各自切窗口】。`from` 是 P 内相对值，8 个 P 都从 0 开始，
        #   混在一起遍历时会出现 from 从 4559 跳回 0 的情况，`t - cur` 变成负数，
        #   于是 `> SUB_WINDOW_SEC` 永远不成立 —— 整段字幕被合并成【一块】。
        #   实测：Princeton 8P 共 9512 条字幕，走这条逻辑只产出 1 块（blocks: 1）。
        #
        # ★ offset 保持 P 内相对值（与抓取层一致），P 的归属靠 `page` 字段带到块上，
        #   全局时间轴由渲染层用 page + page_duration 累加得到。
        by_page: dict[int, list[dict]] = {}
        for s in subs:
            if s.get("text") is None:
                continue
            by_page.setdefault(int(s.get("page_no") or 1), []).append(s)

        for page_no in sorted(by_page):
            cur, buf = None, []
            psubs = sorted(by_page[page_no], key=lambda x: x.get("from") or 0)
            page_dur = 0
            for s in psubs:
                t, txt = s.get("from"), s.get("text")
                page_dur = max(page_dur, int(s.get("page_duration") or 0))
                if cur is None:
                    cur = t
                if t - cur > SUB_WINDOW_SEC and buf:
                    out.append({"kind": KIND_SUBTITLE, "text": "".join(buf),
                                "offset_sec": float(cur), "seq": None,
                                "author": None, "weight": None,
                                "page": page_no})
                    cur, buf = t, []
                buf.append(txt)
            if buf:
                out.append({"kind": KIND_SUBTITLE, "text": "".join(buf),
                            "offset_sec": float(cur), "seq": None,
                            "author": None, "weight": None,
                            "page": page_no})

        # 3) 弹幕
        try:
            dms = bd.fetch_danmaku(meta, self.cookie) or []
        except Exception:
            dms = []
        # 返回结构：{"t": 毫秒, "text": ..., "mode": ..., "uid": ...}
        # 字段名是 t（不是 progress / t_ms），单位仍是毫秒。
        for d in dms:
            t = d.get("t") or d.get("progress") or d.get("t_ms") or 0
            txt = (d.get("text") or d.get("content") or "").strip()
            if txt:
                out.append({"kind": KIND_DANMAKU, "text": txt,
                            "offset_sec": t / 1000.0, "seq": None,
                            "author": d.get("midHash"), "weight": None})

        # 4) 评论（含楼中楼）
        try:
            reps = bd.fetch_replies(meta, self.cookie) or []
        except Exception:
            reps = []
        for i, r in enumerate(reps):
            txt = (r.get("text") or "").strip()
            if txt:
                out.append({"kind": KIND_COMMENT, "text": txt, "offset_sec": None,
                            "seq": i, "author": r.get("user"),
                            "weight": r.get("likes")})
        return out

    def search(self, query: str, page: int = 1) -> list[dict]:
        rs = self.bs.search_video(self.cred, query, page, self.throttle)
        out = []
        for v in rs:
            out.append({
                "platform": self.platform,
                "item_id": v.get("bvid"),
                "title": v.get("title"),
                "url": f"https://www.bilibili.com/video/{v.get('bvid')}",
                "author_uid": str(v.get("mid") or ""),
                "author_name": v.get("author"),
                "published_at": v.get("pubdate"),
                "duration_sec": self.bs.dur_to_sec(v.get("duration")),
                "extras": {"play": v.get("play"), "danmaku": v.get("danmaku"),
                           "description": v.get("description"),
                           "search_tag": v.get("tag")},
            })
        return out

    def list_collections(self) -> list[dict]:
        folders = self.bs.list_folders(self.cred, self.throttle)
        return [{"platform": self.platform,
                 "id": make_uid(self.platform, str(f["id"])),
                 "item_id": str(f["id"]),
                 "name": f["title"], "total": f.get("media_count", 0),
                 "extras": {"attr": f.get("attr"), "fav_time": f.get("fav_time")}}
                for f in folders]

    def list_followings(self, uid: str = "", limit: int = 50) -> list[dict]:
        """关注列表：/x/relation/followings

        与 list_collections 的区别：收藏夹是「已经决定要留的」，
        关注列表是「值得持续看的」—— 只有后者能发现【还没收藏】的新内容。

        实测（2026-10）：用默认 referer（www.bilibili.com）即可通，code=0，
        不需要 wbi 签名。
        """
        # uid 的来源要按顺序找，不能只认 cred ——
        # bili_shelf.load_credential 走 KB_BILI_SESSDATA 分支时【只返回 sessdata】，
        # 不带 dedeuserid；而 .env 里可能同时配了 KB_BILI_DEDEUSERID。
        # 实测踩到过：只认 cred 的话 uid 为空，于是 vmid=? 成了非法参数、
        # 整个关注列表静默返回空。
        import os
        uid = str(uid
                  or self.cred.get("dedeuserid")
                  or os.environ.get("KB_BILI_DEDEUSERID")
                  or "")
        if not uid:
            return []
        rows, pn = [], 1
        while len(rows) < limit and pn <= 4:
            d = self.bs.request_json(
                f"https://api.bilibili.com/x/relation/followings"
                f"?vmid={uid}&ps=50&pn={pn}",
                self.cred, throttle=self.throttle)
            if d.get("code") != 0:
                break
            lst = (d.get("data") or {}).get("list") or []
            if not lst:
                break
            rows.extend(lst)
            pn += 1
        return [{"platform": self.platform,
                 "author_uid": str(u.get("mid")),
                 "author_name": u.get("uname"),
                 "sign": u.get("sign")} for u in rows[:limit]]

    def list_uploads(self, author_uid: str, page: int = 1) -> list[dict]:
        """UP 投稿：/x/space/wbi/arc/search（返回与 search 相同的归一格式）

        ★ referer 必须是 space.bilibili.com/<mid> —— 用主站 referer 会 412。
          request_json 默认写死主站 referer，所以这里显式覆盖。
        """
        mid = str(author_uid).split(":")[-1]
        # 这个接口要求 wbi 签名（实测不带签名是 -403 访问权限不足），
        # 而 referer 也要指向 space 域。两样缺一不可。
        url = self.bs.wbi_sign(
            f"https://api.bilibili.com/x/space/wbi/arc/search"
            f"?mid={mid}&ps=30&pn={page}&order=pubdate",
            self.cred, self.throttle)
        d = self.bs.request_json(
            url, self.cred, throttle=self.throttle,
            referer=f"https://space.bilibili.com/{mid}")
        if d.get("code") != 0:
            return []
        vl = ((d.get("data") or {}).get("list") or {}).get("vlist") or []
        out = []
        for v in vl:
            dur = v.get("length") or ""
            out.append({
                "platform": self.platform,
                "item_id": v.get("bvid"),
                "title": v.get("title"),
                "url": f"https://www.bilibili.com/video/{v.get('bvid')}",
                "author_uid": str(mid),
                "author_name": v.get("author"),
                "published_at": v.get("created"),
                "duration_sec": self.bs.dur_to_sec(dur) if dur else 0,
                "extras": {"play": v.get("play"), "comment": v.get("comment")},
            })
        return out

    def fetch_collection(self, collection_id: str, page: int = 1) -> list[dict]:
        fid = collection_id.split(":")[-1]
        url = (f"https://api.bilibili.com/x/v3/fav/resource/list"
               f"?media_id={fid}&pn={page}&ps=20&platform=web&order=mtime")
        d = self.bs.request_json(url, self.cred, throttle=self.throttle)
        out = []
        for m in (d.get("data") or {}).get("medias") or []:
            if not m.get("bvid") or m.get("title") == "已失效视频":
                continue
            up = m.get("upper") or {}
            ci = m.get("cnt_info") or {}
            out.append({
                "platform": self.platform,
                "item_id": m["bvid"],
                "title": m.get("title"),
                "url": f"https://www.bilibili.com/video/{m['bvid']}",
                "author_uid": str(up.get("mid") or ""),
                "author_name": up.get("name"),
                "published_at": m.get("pubtime"),
                "saved_at": m.get("fav_time"),
                "duration_sec": m.get("duration"),
                "cover": m.get("cover"),
                "extras": {"intro": m.get("intro"), "attr": m.get("attr"),
                           "type": m.get("type"),
                           "play": ci.get("play"), "danmaku": ci.get("danmaku")},
            })
        return out


# ─────────────────────── 占位适配器（接口已定，实现待补）───────────────────────
class YouTubeAdapter(Adapter):
    """YouTube：item_id = videoId

    差异点（接的时候注意）：
      · 字幕走 timedtext 或 yt-dlp，无弹幕
      · 无「收藏夹」概念，用 playlist 映射到 collection
      · language 字段需要从 API 取，不能假定 zh
    """
    platform = "youtube"

    def fetch_item(self, item_id):
        raise NotImplementedError("YouTube 适配器待实现")

    def fetch_blocks(self, item_id):
        raise NotImplementedError

    def search(self, query, page=1):
        raise NotImplementedError

    def list_collections(self):
        return []

    def fetch_collection(self, collection_id, page=1):
        raise NotImplementedError


class ZhihuAdapter(Adapter):
    """知乎：item_id 是完整 URL（文章 / 回答 / 问题 / 专栏 / 视频任一种）

    ★ 能力边界（2026-11-28 读 zhihu-scraper v4.0.0 源码确认）：
      上游支持 zhuanlan.zhihu.com/p/<id>、zhihu.com/answer/<id>、
      zhihu.com/question/<id>、zhihu.com/column/<token>、zhihu.com/zvideo/<id>；
      明确不支持【作者主页、搜索结果、想法、收藏夹、盐选】。

      因此 search / list_collections / fetch_collection / list_followings /
      list_uploads 五个方法在上游就不存在。这里不返回空列表假装成功 ——
      空列表会让调用方以为「这个账号没有收藏」，而真相是「这个平台不提供」。
      抛 NotImplementedError 并写明原因，错误才能传到位。

      为什么不用纯数字 id：answer_id 与 article_id 都是数字且不同域，
      拿到 '123456' 无法判定它指向哪一种页面，猜错就是抓到别人的内容。
      要 URL，不是刁难，是唯一无歧义的输入。
    """
    platform = "zhihu"
    implemented = True

    # zhihu-scraper 独立仓库，与本项目同级于 _archive/。
    SCRAPER = Path(__file__).resolve().parents[2] / "_archive" / "zhihu-scraper"
    TIMEOUT = 300

    # ★ 用 venv 内的解释器直接跑模块，不走 `uv run`（2026-11-28 实测）。
    #
    #   skill 文档写的是 `uv run zhihu fetch ...`，而这台机器上 uv 根本不存在
    #   （which uv 为空，~/.local/bin、Programs 下都没有）。`subprocess.run(["uv", ...])`
    #   直接抛 FileNotFoundError: [WinError 2] —— 而且是在抓取之前就失败，
    #   看起来像「知乎不通」，实际是入口命令不存在。
    #
    #   venv 是备好的，里面有 zhihu.exe 与 zhihu_scraper 包。用解释器跑模块
    #   比调 .exe 更稳：不依赖脚本是否被 pip 装进 Scripts/。
    @property
    def _launcher(self) -> list[str]:
        venv = self.SCRAPER / ".venv"
        exe = venv / ("Scripts/python.exe" if _os.name == "nt" else "bin/python")
        if exe.exists():
            return [str(exe), "-m", "zhihu_scraper.cli"]
        return ["zhihu"]

    def __init__(self, cred: dict | None = None):
        super().__init__(cred)
        self._cache: dict[str, tuple[dict, list[dict]]] = {}

    # ── 内部 ──────────────────────────────────────────────
    def _fetch_once(self, item_id: str) -> tuple[dict, list[dict]]:
        """抓一次，返回 (item, blocks)；同一 URL 只抓一次。"""
        url = self._require_url(item_id)
        if url in self._cache:
            return self._cache[url]
        if not self.SCRAPER.is_dir():
            raise RuntimeError(f"找不到知乎抓取器：{self.SCRAPER}")
        with tempfile.TemporaryDirectory(prefix="zhihu-") as tmp:
            out = Path(tmp)
            proc = subprocess.run(
                [*self._launcher, "fetch", "--no-media", "--browser", "always",
                 "-o", str(out), url],
                cwd=str(self.SCRAPER), capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=self.TIMEOUT)
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or "").strip()
                raise RuntimeError(f"知乎抓取失败（exit {proc.returncode}）：{err[:200]}")
            mds = sorted(out.rglob("*.md"))
            if not mds:
                raise RuntimeError("知乎抓取成功但没有产出 .md —— 检查 --no-media 与页面类型")
            md = mds[0]
            # 目录名就是 safe_filename(标题)，比解析正文首行可靠。
            title = md.parent.name or md.stem
            text = md.read_text(encoding="utf-8", errors="replace")
        body = self._strip_front(text)
        # item_id 用 slug（p/551340932），不是完整 URL。
        # upsert_item 会调 make_uid(platform, item_id) 拼出 uid —— 直接把 URL 传进去
        # 会得到 'zhihu:https://zhuanlan.zhihu.com/p/551340932'，里面带 :// 与 /，
        # 实测已写成过一条这样的脏记录。url 字段另存完整链接。
        slug = self._slug(url)
        # ★ 发布时间与作者从抓取器的 md 头里取（2026-11-28 修）。
        #   这两行是 zhihu-scraper render.py:637-640 写的：
        #     > 作者：xxx
        #     > 发布时间：2024-01-15
        #   而 _strip_front 会把以 ">" 开头的行当元信息丢掉 —— 所以必须在这之前读。
        #
        #   原来硬编码 published_at: 0，后果实测：zhihu:p/551340932 的时间显示成 "?"，
        #   且 trends.first_mention 按 published_at 排序时它永远排最前（0 最小），
        #   把「谁最早讲了这个」答成最早入库的那条。全库 published_at=0 共 4 条。
        _author, _pub = self._meta_from_text(text)
        item = {
            "uid": "zhihu:" + slug,
            "platform": "zhihu",
            "item_id": slug,
            "title": title,
            "url": url,
            "author_uid": "",
            "author_name": _author,
            "published_at": _pub,
            "duration_sec": None,
            "language": "zh",
            "extras": {"source": "zhihu-scraper", "body_chars": len(body)},
        }
        blocks = [{"kind": KIND_BODY, "text": body, "offset_sec": None,
                   "seq": 0, "author": None, "weight": None}] if body.strip() else []
        self._cache[url] = (item, blocks)
        return item, blocks

    @staticmethod
    def _require_url(item_id: str) -> str:
        s = (item_id or "").strip()
        if not s.startswith("http"):
            raise ValueError(
                f"知乎适配器要完整 URL，收到的是 {s[:40]!r}。"
                "纯数字无法区分 answer_id 与 article_id，猜错会抓到别的页面。")
        if "zhihu.com" not in s:
            raise ValueError(f"不是知乎链接：{s[:60]}")
        return s

    @staticmethod
    def _slug(url: str) -> str:
        parsed = urlparse(url)
        kind = "q" if "/question/" in parsed.path else (
            "a" if "/answer/" in parsed.path else (
                "p" if "/p/" in parsed.path else (
                    "c" if "/column/" in parsed.path else "z")))
        tail = parsed.path.rstrip("/").rsplit("/", 1)[-1]
        return f"{kind}/{tail}"

    @staticmethod
    def _meta_from_text(text: str) -> tuple[str, int]:
        """从抓取器写的 md 头里取 (作者, 发布时间戳)

        格式由 zhihu-scraper/render.py 决定：
            > 作者：张三
            > 发布时间：2024-01-15
        取不到就返回 ("", 0) —— 0 会让 _fmt_date 显示 "?"，那是诚实的结果，
        比编一个当前时间好。
        """
        import datetime as _dt
        import re as _re
        head = text[:2000]
        author = ""
        m = _re.search(r"^>\s*作者[：:]\s*(.+?)\s*$", head, _re.M)
        if m:
            author = m.group(1)[:60]
        pub = 0
        m = _re.search(r"^>?\s*发布时间[：:]\s*(\d{4})-(\d{2})-(\d{2})", head, _re.M)
        if m:
            try:
                pub = int(_dt.datetime(int(m.group(1)), int(m.group(2)),
                                       int(m.group(3))).timestamp())
            except ValueError:
                pub = 0
        return author, pub

    @staticmethod
    def _strip_front(text: str) -> str:
        """去掉抓取器加在正文前的元信息（标题行、来源链接、时间戳等）。"""
        lines = text.splitlines()
        out, seen_blank = [], False
        for line in lines:
            stripped = line.strip()
            if not out:
                # 跳过开头连续的标题/链接/空行
                if not stripped or stripped.startswith("#") or stripped.startswith("[") \
                        or stripped.startswith(">") or stripped.startswith("来源") \
                        or stripped.startswith("作者") or stripped.startswith("发布"):
                    continue
            if not stripped:
                if not seen_blank:
                    out.append("")
                    seen_blank = True
                continue
            seen_blank = False
            out.append(line)
        return "\n".join(out).strip()

    # ── Adapter 契约 ──────────────────────────────────────
    def fetch_item(self, item_id: str) -> dict:
        return self._fetch_once(item_id)[0]

    def fetch_blocks(self, item_id: str) -> list[dict]:
        return self._fetch_once(item_id)[1]

    def search(self, query: str, page: int = 1) -> list[dict]:
        raise NotImplementedError(
            "zhihu-scraper 不提供搜索：它只能抓已知 URL 的单页。"
            "要按关键词找知乎内容，先在浏览器搜到链接，再用 fetch_item 逐条抓。")

    def list_collections(self) -> list[dict]:
        # 上游「不支持收藏夹」。返回空列表会被读成「你没有任何收藏」，那是谎话。
        raise NotImplementedError(
            "zhihu-scraper 不支持收藏夹（见其 SKILL.md「不支持」一节）。"
            "需要归档收藏夹时，请手动导出链接列表，再逐条 fetch_item。")

    def fetch_collection(self, collection_id, page=1):
        raise NotImplementedError("同上：上游无收藏夹读取能力。")

    def list_followings(self, uid: str = "", limit: int = 50) -> list[dict]:
        raise NotImplementedError("zhihu-scraper 不支持作者主页，因此无法枚举关注。")

    def list_uploads(self, author_uid: str, page: int = 1) -> list[dict]:
        raise NotImplementedError("zhihu-scraper 不支持作者主页，因此无法枚举投稿。")


def _strip_douyin_body(text: str) -> str:
    """去掉笔记正文里的标题行与裸 URL。

    标题已在 frontmatter，URL 已是 source_url；留着它们只会让同一句话在检索里
    出现两次，而且标题行的信息量远低于正文。
    """
    keep: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            keep.append("")
            continue
        if s.startswith("#"):
            continue
        if s.startswith(("http://", "https://")) and " " not in s:
            continue
        keep.append(line)
    out: list[str] = []
    for line in keep:
        if line == "" and out and out[-1] == "":
            continue
        out.append(line)
    return "\n".join(out).strip()


def _read_douyin_md(path: Path) -> dict | None:
    """把一篇采集器笔记读成适配器要的记录。

    frontmatter 是固定的 key: "value" 九行，为它引 yaml 依赖不划算，逐行解析即可；
    值两侧的引号要剥掉，否则标题会带引号进 title。
    """
    text = path.read_text(encoding="utf-8", errors="replace")
    if not text.startswith("---"):
        raise ValueError("没有 frontmatter")
    end = text.find("\n---", 3)
    if end < 0:
        raise ValueError("frontmatter 未闭合")
    front, body = text[3:end], text[end + 4:]
    meta: dict[str, str] = {}
    for line in front.splitlines():
        if ":" not in line:
            continue
        k, _, v = line.partition(":")
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        meta[k.strip()] = v
    aid = meta.get("aweme_id", "").strip()
    if not aid:
        return None
    title = meta.get("title", "").strip()
    return {
        "aweme_id": aid,
        "title": title,
        "desc": title,
        "author": {"nickname": meta.get("author", "").strip()},
        "url": meta.get("source_url", "").strip(),
        "observed_at": meta.get("observed_at", "").strip(),
        "body": _strip_douyin_body(body),
        "source": "douyin-md",
    }


class DouyinAdapter(Adapter):
    """抖音：只读 JSONL 或采集器的 Markdown 目录，不做采集。

    ★ 为什么不在这里抓（2026-11-28 决定）：
      抖音 Web 要 a_bogus 签名 + 设备指纹，硬逆接口既脆弱又违规。可行路线是真实
      Chrome 发请求（dsh-douyinxiaoqi 走这条，MediaCrawler 用 Playwright + CDP 走
      另一条），两者都需要扫码登录、必须 headed、必须低频。

      把浏览器塞进主项目会让 kb 的每次安装都背上 Playwright。所以采集与入库解耦：
      外部工具产出 JSONL，本适配器只负责解析入库。主依赖不变，token 只花在提炼阶段。

    ★ JSONL 契约（本项目定义，不绑定某个采集器的输出）：
      每行一个 JSON 对象，必需 aweme_id；其余字段缺了就当没有，不猜：
        aweme_id     字符串，抖音作品 id（item_id 就是它）
        desc         视频描述/文案 → KIND_META
        author       {"uid": "...", "nickname": "..."}
        create_time  unix 秒
        duration     毫秒
        statistics   {"play_count": N, "digg_count": N}，play_count 用作 meta 块权重
        transcript   转写文本（faster-whisper 之类产出）→ KIND_SUBTITLE
        comments     [{"text": "...", "user": "...", "digg_count": N}] → KIND_COMMENT

      抖音没有弹幕，所以 kinds 里永远不会有 KIND_DANMAKU。

    cred 传 {"input": "<jsonl 路径>"}；不传则 fetch_item 一律报错而不是返回空。
    """
    platform = "douyin"
    implemented = True

    def __init__(self, cred: dict | None = None):
        super().__init__(cred)
        self._by_id: dict[str, dict] = {}
        path = (cred or {}).get("input")
        if path:
            p = Path(path)
            # 两种输入：外部采集器的 JSONL，或 douyin-favorites-to-knowledge 产出的
            # Markdown 目录。后者字段更少（没有播放量、没有评论），但那是现成的，
            # 不需要中间再转一道 —— 少一道转换就少一个失败点。
            if p.is_dir():
                self._load_md_dir(p)
            else:
                self._load(p)

    def _load_md_dir(self, root: Path) -> None:
        """读 douyin-favorites-to-knowledge 的 Markdown 目录。

        frontmatter 带 aweme_id / title / author / source_url / observed_at，
        正文是「原始材料」。字段比 JSONL 契约少：没有 statistics 与 comments，
        所以 meta 块权重为空而不是 0 —— 没数据 ≠ 0 播放。
        """
        files = sorted(root.glob("*.md"))
        if not files:
            raise RuntimeError(f"抖音 Markdown 目录里没有 .md：{root}")
        skipped = 0
        for f in files:
            try:
                rec = _read_douyin_md(f)
            except (OSError, ValueError):
                skipped += 1
                continue
            if rec:
                self._by_id[rec["aweme_id"]] = rec
            else:
                skipped += 1
        if not self._by_id:
            raise RuntimeError(
                f"抖音 Markdown 目录里没有可解析的笔记：{root}（{len(files)} 个 .md 全部跳过）")
        self._md_skipped = skipped

    def _load(self, path: Path) -> None:
        if not path.is_file():
            raise RuntimeError(f"抖音数据不存在：{path}")
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError as e:
                raise RuntimeError(f"抖音 JSONL 第 {n} 行不是合法 JSON：{e}") from None
            aid = str(rec.get("aweme_id") or rec.get("item_id") or "").strip()
            if not aid:
                raise RuntimeError(f"抖音 JSONL 第 {n} 行缺 aweme_id")
            self._by_id[aid] = rec

    def _one(self, item_id: str) -> dict:
        aid = str(item_id).strip()
        rec = self._by_id.get(aid)
        if rec is None:
            if not self._by_id:
                raise RuntimeError(
                    "抖音适配器没有数据：get_adapter('douyin', {'input': '<jsonl 路径>'})")
            raise KeyError(f"JSONL 里没有 {aid}（共 {len(self._by_id)} 条）")
        return rec

    def fetch_item(self, item_id: str) -> dict:
        rec = self._one(item_id)
        aid = str(rec.get("aweme_id") or rec.get("item_id")).strip()
        author = rec.get("author") or {}
        return {
            "uid": f"douyin:{aid}",
            "platform": "douyin",
            "item_id": aid,
            "title": (rec.get("title") or rec.get("desc") or "").strip()[:120] or f"抖音 {aid}",
            "url": rec.get("url") or f"https://www.douyin.com/video/{aid}",
            "author_uid": str(author.get("uid") or ""),
            "author_name": author.get("nickname") or "",
            "published_at": rec.get("create_time") or 0,
            "duration_sec": (rec.get("duration") or 0) // 1000 if rec.get("duration") else None,
            "language": "zh",
            "extras": {"statistics": rec.get("statistics") or {},
                       "source": "douyin-jsonl"},
        }

    def fetch_blocks(self, item_id: str) -> list[dict]:
        rec = self._one(item_id)
        stats = rec.get("statistics") or {}
        out: list[dict] = []
        desc = (rec.get("desc") or "").strip()
        if desc:
            out.append({"kind": KIND_META, "text": desc, "offset_sec": None,
                        "seq": 0, "author": None,
                        "weight": stats.get("play_count")})
        # Markdown 输入带整篇正文；JSONL 通常没有。正文与 desc 重复时就不再单列一块，
        # 否则同一段话进两次检索。
        body = (rec.get("body") or "").strip()
        if body and body != desc:
            out.append({"kind": KIND_BODY, "text": body, "offset_sec": None,
                        "seq": len(out), "author": None, "weight": None})
        transcript = (rec.get("transcript") or "").strip()
        if transcript:
            out.append({"kind": KIND_SUBTITLE, "text": transcript, "offset_sec": None,
                        "seq": len(out), "author": None, "weight": None})
        seq = len(out)
        for c in (rec.get("comments") or []):
            text = (c.get("text") or "").strip()
            if not text:
                continue
            out.append({"kind": KIND_COMMENT, "text": text, "offset_sec": None,
                        "seq": seq, "author": c.get("user") or None,
                        "weight": c.get("digg_count")})
            seq += 1
        return out

    def search(self, query: str, page: int = 1) -> list[dict]:
        raise NotImplementedError(
            "抖音适配器只读 JSONL，不联网搜索。要按关键词找，用采集器产出 JSONL 再入库。")

    def list_collections(self) -> list[dict]:
        raise NotImplementedError(
            "抖音收藏要真实 Chrome 读收藏页，不属于本适配器。"
            "采集器导出 JSONL 后用 kb fetch --platform douyin --input 入库。")

    def fetch_collection(self, collection_id, page=1):
        raise NotImplementedError("同上：收藏由采集器负责。")

    def list_followings(self, uid: str = "", limit: int = 50) -> list[dict]:
        raise NotImplementedError("抖音关注列表需要登录态，不属于本适配器。")

    def list_uploads(self, author_uid: str, page: int = 1) -> list[dict]:
        raise NotImplementedError("抖音作者主页需要登录态，不属于本适配器。")


ADAPTERS = {
    "bilibili": BilibiliAdapter,
    "youtube": YouTubeAdapter,
    "zhihu": ZhihuAdapter,
    "douyin": DouyinAdapter,
}


def get_adapter(platform: str, cred: dict | None = None) -> Adapter:
    cls = ADAPTERS.get(platform)
    if not cls:
        raise SystemExit(f"未知平台 {platform}，已注册 {list(ADAPTERS)}")
    return cls(cred)


# ─────────────────────── 导入器 ───────────────────────
def import_item(con: sqlite3.Connection, adapter: Adapter, item_id: str,
                rules: dict | None = None, fetch_content: bool = True) -> dict:
    """采集单个条目并入库（含屏蔽过滤与分级）

    流程：取元数据 → 屏蔽检查 → 写 item → 取内容块 → 逐块入库 → 分级
    屏蔽在写库之前生效：被屏蔽的内容不占存储、不进索引。
    """
    rules = rules or load_blocklist(con)
    meta = adapter.fetch_item(item_id)

    tags = (meta.get("extras") or {}).get("tags") or []
    partition = (meta.get("extras") or {}).get("tname")

    blocked, why = is_blocked(rules, item_id=meta["item_id"],
                              author_uid=meta.get("author_uid"),
                              partition=partition, tags=tags,
                              text=meta.get("title"))
    if blocked:
        log_job(con, f"{adapter.platform}:{item_id}", "import", "skip", why,
                actor="import", rows=0, reversible=True)
        return {"skipped": True, "reason": why}

    # ★ extras 必须带上 pages / cid / aid（2026-11-02 修）：
    #   fetch_meta 把这三样放在【meta 顶层】，而这里此前只传 meta["extras"]，
    #   于是入库后 item.extras 里没有 pages —— 连锁后果是：
    #     extract.subtitle_suspect 拿不到 pages → 用【总时长】做分母
    #     → 多 P 视频的字幕（只覆盖 P1）被判「覆盖率 15%，不可信」
    #     → select_evidence 丢掉全部字幕 → 提炼只剩 meta/弹幕/评论
    #   实测：Princeton 8P 抓回 1066 块字幕（289062 字），提炼时一条都没用上。
    _extras = dict(meta.get("extras") or {})
    for _k in ("pages", "cid", "aid", "danmaku"):
        if meta.get(_k) is not None and _k not in _extras:
            _extras[_k] = meta[_k]
    uid = upsert_item(
        con, platform=meta["platform"], item_id=meta["item_id"],
        title=meta.get("title"), url=meta.get("url"),
        author_uid=meta.get("author_uid"), author_name=meta.get("author_name"),
        published_at=meta.get("published_at"), saved_at=meta.get("saved_at"),
        duration_sec=meta.get("duration_sec"), language=meta.get("language"),
        cover=meta.get("cover"), extras=_extras)
    for t in tags:
        add_tag(con, uid, t, kind="system", source=adapter.platform)

    n_blocks = 0
    if fetch_content:
        # ★ 用调用方给的 item_id，不是 meta["item_id"]（2026-11-28）。
        #   meta["item_id"] 是归一后的存储标识（知乎是 'p/551340932'），
        #   而取内容的接口要的是可请求的标识（知乎要完整 URL）。bilibili 两者
        #   同为 BV 号所以一直没暴露；知乎第一次真跑就炸在第二次调用上。
        for b in adapter.fetch_blocks(item_id):
            if is_blocked(rules, text=b.get("text"))[0]:
                continue
            # ★ 必须把 page 带进块的 extras —— 否则切段层永远分不清 P 边界。
            #   实测后果：Princeton 8 个 P 的字幕块都没有 page，
            #   seg_boundary 只能 ORDER BY offset_sec 全局排（而 offset 是 P 内相对值），
            #   于是 8 个 P 的开场白被排到一起，切出 1051 个时间轴无意义的段，
            #   而检索定位 / 时间锚 / 笔记里的 00:00 全依赖它。
            _ex = {}
            if b.get("page") is not None:
                _ex["page"] = b.get("page")
            if b.get("page_duration") is not None:
                _ex["page_duration"] = b.get("page_duration")
            if add_block(con, uid, b["kind"], b["text"],
                         offset_sec=b.get("offset_sec"), seq=b.get("seq"),
                         author=b.get("author"), weight=b.get("weight"),
                         extras=_ex or None):
                n_blocks += 1

    d = decide(con, uid, rules, apply=True,
               has_raw=any(True for _ in con.execute(
                   "SELECT 1 FROM content_block WHERE item_uid=? AND kind=? LIMIT 1",
                   (uid, KIND_SUBTITLE))))
    con.commit()
    log_job(con, f"{adapter.platform}:{item_id}", "import", "ok",
            f"blocks={n_blocks} tier={d.get('tier')}",
            actor="import", rows=n_blocks, reversible=True)
    return {"uid": uid, "blocks": n_blocks, "tier": d.get("tier"),
            "score": d.get("score")}


def import_digest(con: sqlite3.Connection, raw_db: Path,
                  item_meta: dict | None = None,
                  rules: dict | None = None) -> dict:
    """把 bili_digest 的输出（raw.sqlite）导入通用知识库

    适用场景：已有抓取结果，不想重新联网抓一遍。
    比重新采集快得多，且不触发风控。
    """
    rules = rules or load_blocklist(con)
    raw = sqlite3.connect(str(raw_db))
    raw.row_factory = sqlite3.Row

    # bili_digest 的 meta 是键值对表（k,v），不是宽表
    md = {r["k"]: r["v"] for r in raw.execute("SELECT k,v FROM meta")}
    if not md:
        raw.close()
        return {"error": "raw.sqlite 无 meta 记录"}

    bvid = md.get("bvid")
    if not bvid:
        raw.close()
        return {"error": "meta 缺 bvid"}

    # 已知键：bvid aid cid title owner duration desc view like reply danmaku
    # 注意 owner 是 UP 名（不含 mid）；老数据无 pubdate/tname/owner_mid，
    # 新抓的数据（fetch_meta 已补齐）才有，用 .get 容忍缺失。
    def _i(k):
        try:
            return int(float(md.get(k) or 0))
        except (TypeError, ValueError):
            return None

    blocked, why = is_blocked(rules, item_id=bvid,
                              author_uid=md.get("owner_mid"),
                              tags=(md.get("tags") or "").split(",") if md.get("tags") else None,
                              partition=md.get("tname"),
                              text=md.get("title"))
    if blocked:
        raw.close()
        return {"skipped": True, "reason": why}

    uid = upsert_item(
        con, platform="bilibili", item_id=bvid,
        title=md.get("title"),
        url=f"https://www.bilibili.com/video/{bvid}",
        author_uid=md.get("owner_mid"),
        author_name=md.get("owner"),
        published_at=_i("pubdate"), duration_sec=_i("duration"),
        language="zh",
        extras={"aid": _i("aid"), "cid": _i("cid"),
                "tname": md.get("tname"), "desc": md.get("desc"),
                "view": _i("view"), "like": _i("like"),
                "reply_count": _i("reply"), "danmaku_count": _i("danmaku")})

    # meta 块（标题+简介）：覆盖率 100%，作为第一层检索
    # meta 表全部存为字符串，weight 需要转数值
    mt = f"{md.get('title') or ''}\n{(md.get('desc') or '').strip()}".strip()
    n_meta = 1 if add_block(con, uid, KIND_META, mt, seq=0,
                            weight=_i("view")) else 0

    counts = {"meta": n_meta, "subtitle": 0, "danmaku": 0, "comment": 0}

    # 字幕 (t_from REAL, t_to REAL, text TEXT)
    for r in raw.execute("SELECT t_from,text FROM subtitle ORDER BY t_from"):
        if add_block(con, uid, KIND_SUBTITLE, r["text"] or "",
                     offset_sec=float(r["t_from"] or 0)):
            counts["subtitle"] += 1

    # 弹幕 (t_ms INTEGER, text TEXT, mode INTEGER, uid TEXT)
    for r in raw.execute("SELECT t_ms,text,uid FROM danmaku"):
        if add_block(con, uid, KIND_DANMAKU, r["text"] or "",
                     offset_sec=(r["t_ms"] or 0) / 1000.0, author=r["uid"]):
            counts["danmaku"] += 1

    # 评论 (rpid, user, text, likes, rcount)
    for r in raw.execute("SELECT user,text,likes FROM reply"):
        if add_block(con, uid, KIND_COMMENT, r["text"] or "",
                     author=r["user"], weight=r["likes"]):
            counts["comment"] += 1
    # 楼中楼 (root_rpid, user, text, likes)
    try:
        for r in raw.execute("SELECT user,text,likes FROM reply_sub"):
            if add_block(con, uid, KIND_COMMENT, r["text"] or "",
                         author=r["user"], weight=r["likes"]):
                counts["comment"] += 1
    except sqlite3.OperationalError:
        pass

    raw.close()
    has_raw = counts["subtitle"] > 0
    d = decide(con, uid, rules, apply=True, has_raw=has_raw)
    con.commit()
    return {"uid": uid, "blocks": counts, "tier": d.get("tier"),
            "score": d.get("score"), "coverage": d.get("freshness_kind")}


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="平台适配与导入")
    ap.add_argument("db", nargs="?", default="knowledge.db")
    ap.add_argument("--import-digest", metavar="RAW_SQLITE",
                    help="导入 bili_digest 的 raw.sqlite")
    ap.add_argument("--import-all", metavar="DIGEST_DIR",
                    help="批量导入目录下所有 raw.sqlite")
    ap.add_argument("--platforms", action="store_true", help="列出已注册平台")
    a = ap.parse_args()

    if a.platforms:
        for k, v in ADAPTERS.items():
            state = "已实现" if v.__module__ else ""
            try:
                get_adapter(k)
                state = "已实现"
            except Exception:
                state = "占位"
            print(f"  {k:<10} {v.__name__:<20} {state}")
        raise SystemExit

    c = connect(a.db)
    if a.import_digest:
        print(import_digest(c, Path(a.import_digest)))
    elif a.import_all:
        base = Path(a.import_all)
        tot = {}
        for d in sorted(base.iterdir()):
            raw = d / "raw.sqlite"
            if raw.exists():
                r = import_digest(c, raw)
                print(f"  {d.name}: {r}")
        print(f"  汇总: {tot}")
    else:
        print(__doc__)
    c.close()
