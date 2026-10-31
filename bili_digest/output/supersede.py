#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
supersede —— 同一项目的新旧版本：旧的那篇标一行「已有更新版本」

为什么只做这一条
    上一轮量过「同主题冲突」（docs-冲突规模.md）：候选 172 对、抽样 25 对里真冲突 0。
    矛盾检测被证否。但抽样里出现了另一种关系，而且是真的：
    某项目有两篇（旧版 0.1.1 与新版 v0.1.8），旧的没有任何提示，
    读者可能照旧版本操作。（真实项目名用 AppName 代指，不写进代码。）

    这不是「检测」而是「不让旧版本冒充最新做法」——KOS 的 supersession chain
    同源，但落到这里只是一条渲染规则：不写库、不判语义、不调 LLM。

识别规则（三条，都是为了压误判）
    1 项目名 = 标题里的驼峰词 ∪ 要点里的驼峰词
      （驼峰 = 含「小写接大写」或「字母接数字」的拉丁串：AppName / ToolX）
      旧版标题常省略项目名（形如『0.1.1 发布…』），所以必须从要点补。
    2 平台名不算项目名（PLATFORMS 表）：MacOS / CurseForge / NeoForge / Windows…
      它们出现在标题里是「支持哪些平台」，不是「项目叫什么」。
    3 版本号只从标题取，且两篇必须不同；版本号能解析就比版本，
      不能解析就比发布时间，都没有就不提示 —— 没有任何依据时宁可不提示。

实测（1271 条，2026-11-01）
    标题带版本号的条目 60；按上面三条筛完，只剩 1 对真的。
    不加排除表会多出 3 组误判：macOS（两篇无关）、CurseForge（两个不同 MC 模组）、
    NeoForge（两篇都是游戏版本 1.20.1）。
"""

import re

# 出现在标题里表示「支持哪些平台/依赖」，不是项目名
PLATFORMS = {
    "macos", "windows", "linux", "android", "ios", "java", "python",
    "curseforge", "modrinth", "neoforge", "forge", "fabric", "minecraft",
    "obsidian", "github", "gitlab", "steam", "bilibili", "wifi", "usb",
    "html5", "css3", "javascript", "webassembly", "docker", "kvm",
}

# 驼峰：至少一处「小写接大写」或「字母接数字」
_CAMEL = re.compile(
    r"\b(?=[A-Za-z0-9.\-]{3,})[A-Za-z][A-Za-z0-9.\-]*"
    r"(?:[a-z][A-Z]|[A-Za-z][0-9])[A-Za-z0-9.\-]*\b")
_VER = re.compile(
    r"(?<![A-Za-z0-9])[vV]?(\d+\.\d+(?:\.\d+)?(?:-[A-Za-z0-9.]+)?)(?![0-9])")


def _names(text: str) -> set:
    out = set()
    for n in _CAMEL.findall(text or ""):
        n = n.strip(".-")
        low = n.lower()
        if len(n) < 4 or low in PLATFORMS:
            continue
        if re.fullmatch(r"[vV]?\d+(\.\d+)*", n):
            continue
        out.add(low)
    return out


def _vkey(ver: str):
    """版本号 → 可比较的 tuple；不可解析返回 None"""
    m = re.match(r"[vV]?(\d+(?:\.\d+)*)", (ver or "").strip())
    if not m:
        return None
    parts = [int(x) for x in m.group(1).split(".")]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3])


def entries(con) -> list:
    """全库带版本号的条目：{uid,title,ver,names,ts}"""
    import json
    title = {r[0]: (r[1] or "") for r in con.execute("SELECT uid,title FROM item")}
    ts = {r[0]: (r[1] or r[2] or 0) for r in con.execute(
        "SELECT uid,published_at,saved_at FROM item")}
    pts = {}
    try:
        for r in con.execute("SELECT item_uid,content FROM derived WHERE kind='key_points'"):
            try:
                v = json.loads(r[1])
            except Exception:
                continue
            pts[r[0]] = " ".join(str(x.get("point") or "") for x in v
                                 if isinstance(x, dict))
    except Exception:
        pts = {}
    out = []
    for uid, t in title.items():
        vs = _VER.findall(t)
        if not vs:
            continue
        out.append({"uid": uid, "title": t, "ver": vs[0],
                    "names": _names(t) | _names(pts.get(uid, "")),
                    "ts": int(ts.get(uid) or 0)})
    return out


# 配对结果缓存：全量重导要对 1271 条各查一次，每次都扫全库的话
# 实测从 7 秒涨到 51 秒。失效依据取【库状态】(条目数 + 最新 updated_at)，
# 比单纯 id(con) 安全 —— 数据变了会重算。
_CACHE = {}


def pairs(con) -> list:
    """同项目、版本不同且能判先后的 (旧, 新) 对"""
    try:
        st = con.execute("SELECT COUNT(*), COALESCE(MAX(updated_at),0) FROM item").fetchone()
        key = (id(con), int(st[0]), int(st[1] or 0))
    except Exception:
        key = None
    if key is not None and key in _CACHE:
        return _CACHE[key]
    recs = entries(con)
    by_name = {}
    for r in recs:
        for n in r["names"]:
            by_name.setdefault(n, []).append(r)
    out = []
    seen = set()
    for name, g in by_name.items():
        if len({r["uid"] for r in g}) < 2:
            continue
        for i in range(len(g)):
            for j in range(i + 1, len(g)):
                a, b = g[i], g[j]
                if a["uid"] == b["uid"]:
                    continue
                key = tuple(sorted((a["uid"], b["uid"])))
                if key in seen:
                    continue
                seen.add(key)
                ka, kb = _vkey(a["ver"]), _vkey(b["ver"])
                if ka is not None and kb is not None:
                    if ka == kb:
                        continue
                    old, new = (a, b) if ka < kb else (b, a)
                    why = "版本号 %s < %s" % (old["ver"], new["ver"])
                elif a["ts"] and b["ts"] and a["ts"] != b["ts"]:
                    old, new = (a, b) if a["ts"] < b["ts"] else (b, a)
                    why = "版本号不可比，按发布时间"
                else:
                    continue          # 没有任何依据，不提示
                out.append({"name": name, "old": old, "new": new, "why": why})
    if key is not None:
        _CACHE.clear()
        _CACHE[key] = out
    return out


def find(con, uid: str):
    """这条是不是某个更新的旧版？是则返回 {name,old,new,why}"""
    for p in pairs(con):
        if p["old"]["uid"] == uid:
            return p
    return None


def render_lines(con, p: dict) -> list:
    """旧版笔记顶部的一行提示

    写在【笔记】而不是检索结果：检索是块级的，一条条目会被命中多次，
    每次都在结果里弹「已有更新版本」就成了噪音。笔记是一次性阅读的场合，
    在这里说一次就够，且不影响排序（tier 降权已被证否，见 docs-tier进检索.md）。

    纯派生内容：每次重导重建，不碰「我的思考」段，也不写任何表 ——
    撤回就是不再渲染这一行，不留脏数据。
    """
    from bili_digest.output.obsidian_out import note_filename
    new = p["new"]
    row = con.execute("SELECT title,item_id FROM item WHERE uid=?",
                      (new["uid"],)).fetchone()
    if not row:
        return []
    link = note_filename({"title": row[0], "item_id": row[1]})[:-3]
    import datetime
    d = ""
    if new["ts"]:
        d = datetime.date.fromtimestamp(int(new["ts"])).isoformat()
    return [
        "> [!warning] 已有更新版本",
        "> [[%s]]%s" % (link, ("（%s，%s）" % (new["ver"], d)) if d else "（%s）" % new["ver"]),
        "> 本条是 %s%s。依据：%s。" % (
            p["old"]["ver"], ("（%s）" % datetime.date.fromtimestamp(
                int(p["old"]["ts"])).isoformat()) if p["old"]["ts"] else "",
            p["why"]),
    ]
