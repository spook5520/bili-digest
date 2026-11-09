#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""domain_moc —— 上位类（domain）MOC 生成器

问题：_主题/ 下 100+ 个 MOC 平铺在同一层，Graph View 里是同层星形，没有层次。
  实测规模分布：效率工具 206 / B站短视频 143 / 开源工具 126 / B站弹幕文化 123 /
  Windows 113 / 开源软件 90 —— 前 6 个吃掉 800+ 成员，而尾部 90 个只有 3~37。
  同层并列的结果是「大 MOC 把小而具体的 MOC 淹掉」，且人打开时没有入口可循。

  这一层要补的，正是 GraphRAG 里 entity → community → parent community 的最上层：
  7 个上位类，每个只挂 wikilink，不复制成员。

为什么不并进 write_moc（obsidian_out.py）
----------------------------------------
  write_moc 每轮都重写 _主题/*.md，末尾还会 unlink 掉「已无成员的主题」文件
  （obsidian_out.py:1671-1692）。本模块因此：

    · 只写 _主题/_领域/*.md 子目录，write_moc 的 out.glob("*.md") 不递归，
      扫不到子目录 —— 实测确认（_领域 不被清理）；
    · 不移动、不改名、不重写任何现有 MOC：本模块对 _主题/*.md 只做【读文件名】
      与【读 frontmatter 的 members】，写完不 touch。

幂等
----
  · 整文件覆盖写，不追加；
  · frontmatter 不写时间戳 —— 写了两轮 diff 就脏了，人会误以为结构在变；
  · DOMAINS 里删掉的域名，旧 .md 按 frontmatter generator 标记清理（只删自己人）。

覆盖完整性
----------
  映射表是硬编码的（结构需要人判断，不该让 LLM 每轮重算）。所以必须防「映射表
  漏了某个 MOC」：磁盘上有、DOMAINS 里没有的名字一律报 unmapped 并返回非零，
  绝不静默吞掉。反之 DOMAINS 里有、磁盘上已没的（被 write_moc 清理掉的超类）
  报 stale —— 它们是对账信息，不是错误。
"""

from __future__ import annotations

import re
import sqlite3
import sys
from pathlib import Path

DOMAIN_DIR = "_领域"
MOC_DIR = "_主题"
GENERATOR = "domain_moc/v1"

# ── 上位类 → 下属 MOC ────────────────────────────────────────────────────
# 顺序即 --dry 表格的行序。
#
# 一个 MOC 只属于一个上位类。归属判据不是「名字像什么」，而是「成员是什么」：
#   · 迷你主机 / 3D打印 / 开源硬件 同时像「工具」和「硬件」—— 成员是设备本身
#     （零刻 GTI14、2464 雷电显卡坞、PTS200 烙铁），归硬件；
#   · 笔记本 成员是整机体验，同上归硬件，不归软件；
#   · 历史考据 23 条是《三言二拍》/突厥/文物/微软命名史/VLC 进化史 —— 人文内容，
#     归 B站与文化（「技术专题」的成员是方法，不是历史叙事）；
#   · 数学教育 16 条是数学课程、算法分析、李宏毅机器学习 —— 知识内容，归技术专题；
#   · 电商 4 条（平台对比、浏览器体验、服饰产业、本地小模型替代）
#     是商业观察，7 类里无对应，就近归 B站与文化并在报告里点明；
#   · Any Austin 是游戏考据 UP 主（GTA/辐射/天际细节），归游戏，不单列 UP 类。
#
# 表里有两类名字，判据不同：
#
#   ① 当前没有 MOC、但 topic_member 里还有 1-2 条关系 —— 只是暂时没过
#      min_members=3。保留在表里是为了「回来即自动接上」；_render 会把它们
#      渲染成「本领域暂无对应主题页」的纯文本，零悬空、读者视角通顺。
#      这是【待接上的槽位】，不是漂移。
#
#   ② 被 _EXCLUDE 永久排除的形式词（知识科普/科普/教程/B站短视频/B站弹幕文化）
#      和关系归零的词（网络玩梗）—— 2026-11-09 已删。它们不会再回来：
#      前五个的前提「重建后会回来」被 _EXCLUDE 取消了，最后一个库里已无关系。
#
#   漂移的防线不在这张表：write_domains 有一个「未归类」兜底域，
#   漏掉的 MOC 会被自动收进去，保证 102/102 覆盖，unmapped 只报 warning。
#   这张表从此只负责【归得好不好】，不负责【归没归到】。
DOMAINS: dict[str, list[str]] = {
    "工具与软件": [
        "效率工具", "开源工具", "开源软件", "Windows", "操作系统", "Linux",
        "浏览器", "软件推荐", "输入法", "桌面美化", "系统美化", "系统优化",
        "注册表", "投屏", "远程桌面", "内网穿透", "PPT", "Docker",
        "BIOS", "系统安装", "黑苹果",
        "开源项目",    # 与「开源软件 90」重叠，属被淘汰的重复节点
    ],
    "声乐与虚拟歌手": [
        "歌词翻译",

        "音乐", "翻唱", "洛天依", "虚拟主播", "虚拟歌手", "AI翻唱",
        "歌词", "古风歌曲", "VOCALOID", "音乐翻唱", "二次创作",
    ],
    "游戏与模组": [
        "沉浸感",
        "游戏",

        "Minecraft 模组", "Minecraft", "Minecraft光影", "材质包", "整合包",
        "YSM模型", "游戏优化", "游戏设计", "游戏攻略", "游戏考据",
        "游戏地图设计", "游戏细节", "荒野大镖客2", "赛博朋克2077", "GTA",
        "GTA5", "GTA 4", "R星", "Steam", "开放世界", "反作弊", "Any Austin",
        "游戏模组",       # 与「Minecraft 模组」同义重复
        "Minecraft模组",  # 与「Minecraft 模组」只差一个空格
    ],
    "B站与文化": [
        "供应链",

        "网络迷因", "二次元",
        "猫", "怀旧", "历史考据", "电商",
    ],
    "技术专题": [
        "JavaScript",
        "Shader",
        "编译器",
        "深度学习",
        "嵌入式开发",

        "性能优化", "安卓逆向", "逆向工程", "二进制", "网络安全", "网络协议",
        "后端开发", "检索增强生成", "大模型", "大语言模型", "Java", "Python",
        "数据库", "知识图谱", "前端开发", "注意力机制", "论文解读",
        "AI agent", "Frida", "数学教育", "校园网",
    ],
    "安卓": [
        "安卓", "安卓开发", "安卓模拟器", "刷机", "Root", "KernelSU",
        "Fastboot", "模拟器",
    ],
    "硬件与设备": [
        "硬件评测", "DIY", "VR", "掌机", "迷你主机", "3D打印",
        "开源硬件", "手工制作", "笔记本",
    ],
}

# 两类结构噪音，标在成员行尾，读的人不必自己从规模反推：
#   兜底桶 —— 语义上是超类或形式，不是「内容主题」（知识科普跨 36 个 community、
#             最大只占 12%；安卓下面已经有安卓逆向/安卓开发/安卓模拟器）
#   重复节点 —— 与另一个 MOC 同义，只差名字（游戏模组 = Minecraft 模组）
HUBS = {"知识科普", "科普", "教程", "安卓", "游戏", "供应链"}
ALIASES = {"游戏模组", "Minecraft模组", "开源项目"}

_FM_MEMBERS = re.compile(r"^members:\s*(\d+)", re.M)


def _safe(name: str) -> str:
    """与 obsidian_out.write_moc 同口径的文件名清洗 —— 两处口径不一致会导致
    wikilink 指向一个不存在的文件名，而 Obsidian 不报错。"""
    return re.sub(r'[\\/:*?"<>|]', "_", name).strip() or "未命名主题"


def _yaml(v) -> str:
    s = str(v)
    if not s:
        return '""'
    if re.search(r"[:#\[\]{}&*!|>'\"%@\u0060]|^\s|\s$", s):
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return s


def _width(s: str) -> int:
    """终端显示宽度：中日韩全角算 2，否则表格错位。"""
    import unicodedata
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def _pad(s: str, w: int) -> str:
    return s + " " * max(0, w - _width(s))


def _disk_mocs(moc_root: Path) -> list[str]:
    """_主题 顶层的 MOC 名（不含子目录、不含 _ 开头）。

    刻意不递归：_领域/ 就住在这层，递归会把自家产物当成别人的 MOC。
    """
    if not moc_root.is_dir():
        return []
    return [p.stem for p in sorted(moc_root.iterdir())
            if p.is_file() and p.suffix == ".md" and not p.name.startswith("_")]


def _fm_members(path: Path) -> int | None:
    try:
        head = path.read_text(encoding="utf-8")[:600]
    except OSError:
        return None
    m = _FM_MEMBERS.search(head)
    return int(m.group(1)) if m else None


def _db_counts(con: sqlite3.Connection) -> dict[str, int]:
    try:
        return {r[0]: r[1] for r in con.execute(
            "SELECT topic, COUNT(*) FROM topic_member GROUP BY topic")}
    except sqlite3.OperationalError:
        return {}


def _db_unique(con: sqlite3.Connection, topics: list[str]) -> int | None:
    """域内去重成员数 —— 同一视频会同时属于多个 MOC（知识图谱的常态），
    各 MOC 成员数直接相加会重复计数，读者会以为库里有那么多视频。"""
    if not topics:
        return 0
    ph = ",".join("?" * len(topics))
    try:
        return con.execute(
            "SELECT COUNT(DISTINCT item_uid) FROM topic_member WHERE topic IN (%s)"
            % ph, topics).fetchone()[0]
    except sqlite3.OperationalError:
        return None


def _render(name: str, rows: list[tuple[str, int]], total: int,
            fallback: int, stale: list[str], on_disk: set[str] | None = None) -> str:
    L = ["---", "type: domain", "name: %s" % _yaml(name),
         "mocs: %d" % len(rows), "members: %d" % total,
         "generator: %s" % GENERATOR, "---", "",
         "# %s" % name, "",
         "> 上位类 MOC · %d 个下属 MOC · %d 条视频（跨 MOC 去重）"
         % (len(rows), total), "",
         "## 下属 MOC", ""]
    for moc, n in rows:
        # 与域名同名的成员（安卓）必须带目录：Obsidian 的短链按文件名全局解析，
        # [[安卓]] 写在 _领域/安卓.md 里会解析成【自己】，指向 _主题/安卓.md 的那条链
        # 静默失效 —— 而 Obsidian 不报错。带路径的形式不受同名影响。
        target = ("%s/%s" % (MOC_DIR, moc)) if moc == name else moc
        mark = ""
        if moc in HUBS:
            mark = " · 泛"
        elif moc in ALIASES:
            mark = " · 同义"
        # ★ 没生成 MOC 的主题不能写成双链（2026-11-09）。
        #   实测 _领域 里有 13 个悬空：那些成员的主题成员数 < 3，
        #   write_moc 不给它们建页（「几百个只连一条线的孤儿节点反而把图弄脏」），
        #   于是 [[X]] 指向一个不存在的文件 —— Obsidian 不报错，只在 Graph View
        #   里留一个孤立小点。没有页的写成纯文本，形态信息一样不少。
        if on_disk and moc in on_disk:
            L.append("- [[%s]] · %d 条%s" % (target, n, mark))
        else:
            L.append("- %s · %d 条%s" % (moc, n, mark))
    # ★ 标记改成读者视角（2026-11-09）。原文是
    #   「兜底桶 = 超类/形式，不是具体主题」「重复节点 = 与另一个 MOC 同义」——
    #   那是分类逻辑的内部名字（HUBS / ALIASES 两个集合），
    #   读者看到的是一句需要先懂实现才读得懂的话。
    #   改成：标「泛」表示「这页收的是很宽的一类东西」，标「同义」表示
    #   「这页与另一页说的是同一件事」—— 两者都不需要知道集合叫什么。
    _notes = []
    if HUBS & {m for m, _ in rows}:
        _notes.append("标「泛」的主题涵盖很宽，不是具体话题")
    if ALIASES & {m for m, _ in rows}:
        _notes.append("标「同义」的主题与另一页讲的是同一件事")
    if _notes:
        L += ["", "> %s。保留它们只为链接不断，不代表它们值得单独看。" % "；".join(_notes)]
    if stale:
        # 写进正文而不是只打在终端：文件跟着 vault 走，终端输出不会。
        # ★ 标题不能写内部实现（2026-11-09）。原文是
        #   「## 映射表里有、库里暂无（被 write_moc 清理的超类）」——
        #   读者不知道 write_moc 是什么，也不知道「超类」指什么，
        #   看到的是一个暴露了函数名的调试标签。
        #   改成读者视角：这里列的是「概念上属于本领域、但当前没有笔记的主题」。
        L += ["", "## 本领域暂无对应主题页", "",
              " · ".join("\u0060%s\u0060" % s for s in stale)]
    if fallback:
        L += ["", "> 其中 %d 个 MOC 的成员数取自文件 frontmatter"
              "（topic_member 无该主题）。" % fallback]
    L.append("")
    return "\n".join(L)


def write_domains(con: sqlite3.Connection, vault: str | Path,
                  dry: bool = False) -> dict:
    """生成 7 个上位类 MOC。

    dry=True 只算与打印，不 mkdir、不写、不删。

    返回 {"domains": {域名: {...}}, "covered": n, "total": n,
          "unmapped": [...], "stale": [...], "written": n, "removed": [...]}
    """
    vault = Path(vault)
    moc_root = vault / MOC_DIR
    out_dir = moc_root / DOMAIN_DIR

    disk = _disk_mocs(moc_root)
    on_disk = set(disk)
    counts = _db_counts(con)

    res: dict = {"domains": {}, "covered": 0, "total": len(disk),
                 "unmapped": [], "stale": [], "written": 0, "removed": []}
    seen: set[str] = set()
    rendered: dict[str, str] = {}

    for name, mocs in DOMAINS.items():
        rows: list[tuple[str, int]] = []
        stale: list[str] = []
        fallback = 0
        for moc in mocs:
            if moc not in on_disk:
                stale.append(moc)
                continue
            if moc in seen:
                # 同一 MOC 挂两个域 = 映射表写错，必须炸出来而不是后写覆盖先写
                raise ValueError("MOC 重复归属：%s 同时属于两个上位类" % moc)
            n = counts.get(moc)
            if n is None:
                n = _fm_members(moc_root / (_safe(moc) + ".md"))
                if n is None:
                    n = 0
                else:
                    fallback += 1
            rows.append((moc, n))
            seen.add(moc)
        rows.sort(key=lambda kv: (-kv[1], kv[0]))
        unique = _db_unique(con, [m for m in mocs if m in on_disk])
        if unique is None:
            unique = sum(n for _, n in rows)
        res["domains"][name] = {"mocs": len(rows), "members": unique,
                                "fallback": fallback, "stale": stale,
                                "top": rows[0][0] if rows else ""}
        rendered[name] = _render(name, rows, unique, fallback, stale, on_disk)
        res["covered"] += len(rows)
        res["stale"] += stale

    res["unmapped"] = [m for m in disk if m not in seen]

    # ★ 未归类兜底域（2026-11-09）。
    #
    #   为什么需要：DOMAINS 是手写表，而 MOC 集合每轮重建都在门槛 3 上下浮动 ——
    #   一次 write_moc 就可能冒出新词，手写表追不上。此前漏掉的 MOC 只报
    #   unmapped 并把退出码置 1，于是每轮都要人肉补表。
    #
    #   现在漏掉的照实列进「未归类」：给成员数、给双链，保证 102/102 覆盖。
    #   手写表从此只负责「归得好不好」（分到哪个领域更贴切），
    #   不负责「归没归到」（漏了也不会丢）。硬错误留给真正的结构问题。
    if res["unmapped"]:
        _rows = [(m, counts.get(m, 0)) for m in res["unmapped"]]
        _rows.sort(key=lambda x: (-x[1], x[0]))
        rendered["未归类"] = _render("未归类", _rows, sum(c for _, c in _rows),
                                     len(_rows), [], on_disk)
        res["covered"] += len(_rows)

    if dry:
        _report(res, vault, len(disk), dry=True)
        return res

    out_dir.mkdir(parents=True, exist_ok=True)
    for name, text in rendered.items():
        (out_dir / (_safe(name) + ".md")).write_text(text, encoding="utf-8")
        res["written"] += 1

    # 只删自己人：离开 DOMAINS 的旧域文件，且 frontmatter 带本模块标记。
    # 没标记的 .md 当用户手写内容留下 —— 自动清理误删人的笔记是不可逆的损坏。
    keep = {_safe(n) for n in DOMAINS}
    for p in sorted(out_dir.glob("*.md")):
        if p.stem in keep:
            continue
        try:
            head = p.read_text(encoding="utf-8")[:400]
        except OSError:
            continue
        if "generator: %s" % GENERATOR in head:
            try:
                p.unlink()
                res["removed"].append(p.stem)
            except OSError:
                pass

    _report(res, vault, len(disk), dry=False)
    return res


def _report(res: dict, vault: Path, n_disk: int, dry: bool) -> None:
    tag = "[DRY] " if dry else "  "
    print("%s%s %4s  %8s   %s" % (tag, _pad("域", 14), "MOC", "视频", "最大下属"))
    print("%s%s %s  %s   %s" % (tag, "-" * 14, "----", "--------", "--------"))
    for name, d in res["domains"].items():
        print("%s%s %4d  %8d   %s" % (tag, _pad(name, 14), d["mocs"],
                                      d["members"], d["top"]))
    print("%s%s %4d  %8d" % (tag, _pad("合计", 14), res["covered"],
                             sum(d["members"] for d in res["domains"].values())))
    print("%s覆盖 %d/%d 个 MOC" % (tag, res["covered"], n_disk))
    if res["stale"]:
        print("%s映射表 stale %d 个（库中已无）：%s"
              % (tag, len(res["stale"]), " / ".join(res["stale"])))
    if res["unmapped"]:
        print("%s[!] 未映射 %d 个 MOC（映射表漏了，必须补）：%s"
              % (tag, len(res["unmapped"]), " / ".join(res["unmapped"])))
    if not dry:
        print("  写入 %d 个 → %s" % (res["written"], vault / MOC_DIR / DOMAIN_DIR))
        if res["removed"]:
            print("  清理旧域文件 %d 个：%s"
                  % (len(res["removed"]), " / ".join(res["removed"])))


def main(argv: list[str] | None = None) -> int:
    import argparse
    from bili_digest.schema.core_schema import connect

    if sys.platform == "win32":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    ap = argparse.ArgumentParser(
        description="生成 7 个上位类 MOC（只写 _主题/_领域/）")
    ap.add_argument("db", nargs="?", default="knowledge.db")
    ap.add_argument("--vault", required=True, help="Obsidian vault 路径")
    ap.add_argument("--dry", action="store_true", help="只打印，不落盘")
    a = ap.parse_args(argv)

    con = connect(a.db)
    try:
        r = write_domains(con, a.vault, dry=a.dry)
    finally:
        con.close()
    # ★ 未映射降成 warning（2026-11-09）。
    #
    #   此前是硬错：漏一个 MOC 就退出码 1。但 MOC 集合每轮重建都在门槛 3
    #   上下浮动 —— 一次 write_moc 就可能冒出几个新词，手写表不可能零漏。
    #   把「表没跟上」当成结构失败，等于让每个新主题都变成一次红灯。
    #
    #   现在 write_domains 会把漏掉的收进「未归类」兜底域，覆盖仍是 102/102，
    #   所以漏映射不再意味着【功能缺失】，只意味着【归类可以更好】。
    #   硬错误留给真正的结构问题（比如 vault 路径不存在、DB 打不开）。
    if r["unmapped"]:
        print("  [warn] %d 个 MOC 未归类（已收进「未归类」域，不影响覆盖）：%s"
              % (len(r["unmapped"]), " / ".join(r["unmapped"])))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
