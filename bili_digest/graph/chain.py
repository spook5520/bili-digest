#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
chain —— 从一个线索泛化展开，触类旁通地找全相关内容

与传统搜索的区别
    关键词搜索只匹配标题，找到的是「标题里恰好有这个词的」。
    这里是：从【已知的确定项】提取特征 → 用特征去捞 → 验证 → 新确定项又提取新特征。
    循环几轮，覆盖面比一次性搜索大得多，而且能发现「标题里什么都不写」的内容。

线索类型
    video     已知视频 —— 从简介/标题/UP 提取特征
    up        UP 主    —— 查它的投稿
    keyword   关键词   —— 直接搜索
    topic     选题模式 —— 用句式特征匹配（如「……到底在哪？」「……合规吗？」）

特征类型（每轮从确定集里提取）
    author    原作者    —— 简介里的「原作者:X」「转自 youtube」等
    uploader  搬运者    —— 视频的 UP 主
    pattern   选题句式  —— 从多个标题里归纳出的共同句式

展开规则
    video    → author + uploader + 相关推荐
    up       → 投稿列表
    author   → 用作者名搜索 + 用该作者的选题模式搜索
    pattern  → 用句式匹配候选标题

用法
    python chain.py --seed BVTestExample --out chain.json --budget 120
    python chain.py --seed BVTestExample --apply       # 发现的条目直接入库（抓+提炼另跑）

设计原则
    · 只读优先：--apply 之前不改库
    · 预算受控：--budget 限制请求数，避免风控
    · 每步留证：候选都记录「来自哪个特征」，便于回溯
"""

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


import argparse
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

# ── 特征抽取的模式 ──

# 原作者：**只认明确署名**（「原作者: X」这类），不做宽泛匹配。
#
# 为什么严格：宽泛版（任何「作者」附近的字母串）会把 YouTube 视频 ID、
# 频道 ID、URL 片段、地名当成作者名，然后拿它们去搜索 ——
# 实测搜「oxHBa3cseGA」「https」「patreon」各捞回 20 条完全无关的结果，
# 把候选集从 65 条灌到 220 条噪声。特征提取的质量决定整个展开的质量。
AUTHOR_PAT = re.compile(
    r"(?:原作者|原\s*作者|original\s*author|credit\s*to|来源作者)"
    r"\s*[:：]\s*"
    r"([A-Za-z][A-Za-z0-9_.\-]{1,24}(?:\s+[A-Za-z][A-Za-z0-9_.\-]{1,24}){0,2}"
    r"|[\u4e00-\u9fff]{2,10})",
    re.I)

# 排除项：URL / 域名 / YouTube 视频 ID（11 位）/ 频道 ID（UC 开头）/ 纯数字 / 地名片段
AUTHOR_NOISE = re.compile(
    r"^(?:https?|www|com|cn|net|org|patreon|youtube|youtu|bilibili|t\.me|twitter"
    r"|discord|reddit|twitch)$"
    r"|^UC[A-Za-z0-9_\-]{20,}$"
    r"|^[A-Za-z0-9_\-]{11}$"
    r"|^\d+"
    r"|^(?:the|and|for|with|from|watch|video|channel|https)$",
    re.I)


def _clean_author(s: str) -> str | None:
    """判断一段文本是否像「原作者名」"""
    if not s:
        return None
    s = s.strip().strip(".,;:，。；：、")
    if len(s) < 2 or len(s) > 28:
        return None
    if AUTHOR_NOISE.match(s):
        return None
    # 含 URL 特征的一律不要
    if re.search(r"https?|\.com|\.cn|\.be/|www\.|@|/", s, re.I):
        return None
    return s


# 选题句式（可扩展：这些是「用现实规则审视游戏世界」类内容的常见问法）
TOPIC_PATTERNS = [
    r"到底(?:在|是)?哪(?:里|儿)?",
    r"去哪(?:了|儿)",
    r"往哪(?:里)?",
    r"来自哪(?:里)?",
    r"符合.{0,6}吗",
    r"合规吗", r"违法吗", r"犯法", r"算犯罪", r"不构成犯罪",
    r"真实吗", r"几分真", r"够真实",
    r"有多少", r"多少人", r"多少钱",
    r"人口普查", r"普查", r"失业率", r"经济",
    r"边界在哪", r"水流", r"河流", r"水系", r"水文", r"电网", r"供水", r"供电",
    r"机场", r"考据", r"考究", r"史实",
]
TOPIC_RE = re.compile("|".join(TOPIC_PATTERNS), re.I)


def _get(url, ck, referer="https://www.bilibili.com/"):
    req = urllib.request.Request(url)
    for k, v in (("User-Agent", UA), ("Referer", referer), ("Cookie", ck)):
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception as e:
        return {"_err": f"{type(e).__name__}: {str(e)[:60]}"}


class Chain:
    """从线索展开的发现器"""

    def __init__(self, ck: str, budget: int = 120, cooldown: float = 3.0,
                 verbose: bool = True):
        self.ck = ck
        self.budget = budget          # 最多多少次网络请求
        self.cooldown = cooldown
        self.verbose = verbose
        self.calls = 0
        self.seen = {}                # bvid → 记录
        self.authors = defaultdict(set)   # 原作者 → {bvid}
        self.uploaders = defaultdict(set)  # 搬运者 → {bvid}
        self.searched = set()         # 搜过的关键词（避免轮间空转）
        self.expanded = set()         # 已展开过元数据的 bvid
        self.log = []

    # ── 内部 ──
    def _spend(self, what: str) -> bool:
        if self.calls >= self.budget:
            return False
        self.calls += 1
        if self.calls > 1:
            time.sleep(self.cooldown)
        if self.verbose:
            print(f"    [{self.calls:>3}/{self.budget}] {what}")
        return True

    def _say(self, msg):
        self.log.append(msg)
        if self.verbose:
            print(f"      {msg}")

    def add(self, bvid, title, up=None, mid=None, src="", author=None,
            title_hit=False):
        if not bvid:
            return False
        new = bvid not in self.seen
        rec = self.seen.setdefault(bvid, {
            "title": title, "up": up, "mid": mid, "sources": set(),
            "author": author, "title_hit": title_hit})
        rec["sources"].add(src)
        if author:
            rec["author"] = author
        if up:
            self.uploaders[up].add(bvid)
        if author:
            self.authors[author].add(bvid)
        return new

    # ── 展开的各步 ──
    def by_keyword(self, kw: str, pages: int = 1):
        """关键词搜索（同一关键词只搜一次，避免轮间空转）"""
        if kw in self.searched:
            return 0
        self.searched.add(kw)
        from bili_digest.ingest import bili_shelf as bs
        total_new = 0
        for p in range(1, pages + 1):
            if not self._spend(f"搜索「{kw}」第 {p} 页"):
                return total_new
            try:
                rs = bs.search_video(bs.load_credential(), kw, p, None)
            except Exception as e:
                self._say(f"搜索失败 {type(e).__name__}")
                continue
            n = 0
            for r in rs:
                t = r.get("title") or ""
                th = bool(TOPIC_RE.search(t))
                if self.add(r.get("bvid"), t, r.get("author"), r.get("mid"),
                            f"搜索:{kw}", title_hit=th):
                    n += 1
            self._say(f"搜「{kw}」→ {len(rs)} 条，新增 {n}")
            total_new += n
        return total_new

    def _priority(self, bv: str) -> float:
        """展开优先级 —— 越可能带来新线索的越高

        为什么需要它（这是从「盲目搜索」改成「最佳优先」的那一步）：
          expand_unexpanded 原本取 todo[:limit]，而 todo 的顺序是
          self.seen 的【插入顺序】（= 发现顺序）——
          即「先发现的先展开」，与「谁更可能带来新东西」无关。

          为什么这会有损失：展开的预算是有限的（受 --budget 约束）。
          如果 5 个候选都来自【同一个已知作者】，展开它们只是把同一作者的
          视频再列一遍，不会抽出新线索；而如果其中有 1 个来自未知作者，
          展开它能带出一条全新的线索链。盲目顺序无法区分这两种情况。

        怎么估（全部用本地已有状态，不额外出网）
          作者是新的  +10  展开它能抽出新作者线索 —— 这是链式发现的燃料
          无作者字段  +5   连署名都没抽到，展开才知道是谁
          标题句式命中 +3  它属于目标选题（与种子同类）
          来源数         +n  被多个渠道提到 → 越核心（同一次搜索里重复出现也算）

        ★「作者是新的」的判据要看【该作者下的候选条数】——
          不能用 `a not in self.authors`：add() 里就会
          `self.authors[author].add(bvid)`，所以 authors 里必然已有它，
          那个条件永远为 False（实测：一个全新的作者得分与已知作者一样，
          +10 从未生效）。
          改用 len(self.authors[a]) <= 1：该作者只对应这一条 →
          说明是本次刚发现的新作者；>1 说明已有多条，属已知。
        """
        rec = self.seen.get(bv) or {}
        score = 0.0
        a = rec.get("author")
        if a:
            if len(self.authors.get(a, ())) <= 1:
                score += 10.0        # 仅此一条 → 新作者
            else:
                score += 0.0         # 已有多条 → 已知作者，展开收益低
        else:
            score += 5.0
        if rec.get("title_hit"):
            score += 3.0
        score += float(len(rec.get("sources") or ()))
        return score

    def expand_unexpanded(self, limit: int = 5):
        """给「标题命中选题句式」的候选补元数据 —— 从中抽新的原作者线索

        这一步是「触类旁通」的关键：候选自己也可能带着新作者的署名。

        ★ 顺序：按 _priority 降序（最佳优先），不再按发现顺序。
          实测价值见 _priority 的说明 —— 在预算受限时，
          优先展开「可能带来新线索」的候选比「先到先得」更有产出。
          排除了已展开的与【展开过又没带出新作者】的（后者重排到头里也是浪费）。
        """
        todo = [bv for bv, r in self.seen.items()
                if bv not in self.expanded and r["title_hit"]]
        todo.sort(key=lambda bv: -self._priority(bv))
        for bv in todo[:limit]:
            if self.calls >= self.budget:
                break
            self.expanded.add(bv)
            self.by_meta(bv, want_related=False)

    def by_meta(self, bvid: str, want_related=True):
        """看一条的元数据：抽原作者 + 收相关推荐"""
        if not self._spend(f"元数据 {bvid}"):
            return
        j = _get(f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}",
                 self.ck)
        d = (j or {}).get("data") or {}
        if not d:
            self._say(f"{bvid} 取不到元数据")
            return
        title, desc = d.get("title") or "", d.get("desc") or ""
        owner = d.get("owner") or {}
        # 抽原作者（严格：只认明确署名，且过滤 ID/URL）
        authors = set()
        for m in AUTHOR_PAT.finditer(desc):
            a = _clean_author(m.group(1))
            if a:
                authors.add(a)
        self.add(bvid, title, owner.get("name"), owner.get("mid"),
                 "已知", author=next(iter(authors), None),
                 title_hit=bool(TOPIC_RE.search(title)))
        if authors:
            self._say(f"{bvid} 原作者: {sorted(authors)}")
        if want_related:
            self.by_related(bvid)

    def by_related(self, bvid: str):
        """相关推荐"""
        if not self._spend(f"相关推荐 {bvid}"):
            return
        j = _get(f"https://api.bilibili.com/x/web-interface/archive/related?bvid={bvid}",
                 self.ck)
        rel = (j or {}).get("data") or []
        n = 0
        for v in rel:
            t = v.get("title") or ""
            if self.add(v.get("bvid"), t, (v.get("owner") or {}).get("name"),
                        (v.get("owner") or {}).get("mid"), f"相关推荐:{bvid}",
                        title_hit=bool(TOPIC_RE.search(t))):
                n += 1
        self._say(f"{bvid} 相关推荐 {len(rel)} 条，新增 {n}")

    def by_uploader(self, mid: str, name: str = ""):
        """UP 投稿列表（可能 -403，需要 wbi 签名）

        ★ 当前状态（2026-11-01 审计）：**无调用点**。
          Chain 类本身被 pursue.py 使用，但 pursue 走 keep/related 那几条路径，
          没用到这个方法。它是完整可用的功能（调 space/wbi/arc/search），
          只是没接 —— 保留是因为删了要重写，且它记录着「该接口需要 wbi 签名」
          这条实测结论。要接的话入口在 pursue 的扩库策略里。
        """
        if not self._spend(f"UP 投稿 {name or mid}"):
            return
        url = (f"https://api.bilibili.com/x/space/wbi/arc/search"
               f"?mid={mid}&ps=30&pn=1&order=pubdate")
        j = _get(url, self.ck, referer=f"https://space.bilibili.com/{mid}")
        vl = ((j or {}).get("data") or {}).get("list", {}).get("vlist") or []
        if not vl:
            self._say(f"{name or mid} 投稿取不到（code={j.get('code')}）"
                      f"—— 该接口需要 wbi 签名，当前用不了")
            return
        n = 0
        for v in vl:
            t = v.get("title") or ""
            if self.add(v.get("bvid"), t, name, mid, f"UP投稿:{name}",
                        title_hit=bool(TOPIC_RE.search(t))):
                n += 1
        self._say(f"{name or mid} 投稿 {len(vl)} 条，新增 {n}")

    # ── 特征统计 ──
    def features(self):
        """从当前确定集里提取下一轮要用的特征"""
        # ① 作者词（出现最多的）
        ac = sorted(((len(v), k) for k, v in self.authors.items() if k), reverse=True)
        # ② 选题句式：统计哪些句式在命中集里高频
        hits = [r["title"] for r in self.seen.values()
                if r["title_hit"] and r["title"]]
        pat_count = defaultdict(int)
        for pat in TOPIC_PATTERNS:
            rx = re.compile(pat, re.I)
            for t in hits:
                if rx.search(t):
                    pat_count[pat] += 1
        pc = sorted(((n, p) for p, n in pat_count.items() if n >= 2), reverse=True)
        return {"authors": ac[:5], "patterns": pc[:8]}

    def report(self):
        rows = list(self.seen.items())
        by_up = defaultdict(list)
        for bv, r in rows:
            by_up[r["up"]].append(bv)
        print(f"\n{'='*84}")
        print(f"  展开结果：{len(rows)} 个视频 · {len(self.uploaders)} 位 UP "
              f"· {self.calls} 次请求")
        print(f"{'='*84}")
        feats = self.features()
        print(f"\n  提取到的特征：")
        print(f"    原作者候选: {[f'{k}({n})' for n, k in feats['authors']]}")
        print(f"    高频选题句式: {[f'{p}({n})' for n, p in feats['patterns']]}")
        print(f"\n  按搬运者：")
        for up, bvs in sorted(by_up.items(), key=lambda x: -len(x[1]))[:12]:
            print(f"    {len(bvs):>2}  @{up}")
        return self.seen


def main() -> int:
    ap = argparse.ArgumentParser(description="从线索泛化展开")
    ap.add_argument("--seed", required=True, help="线索：BV号 / 关键词")
    ap.add_argument("--kind", default="video",
                    choices=("video", "keyword"), help="线索类型")
    ap.add_argument("--budget", type=int, default=60, help="最多网络请求数")
    ap.add_argument("--cooldown", type=float, default=3.0)
    ap.add_argument("--out", default="chain_result.json")
    ap.add_argument("--rounds", type=int, default=2, help="展开轮数")
    a = ap.parse_args()

    from bili_digest.ingest import fetcher as bd
    ck = bd.cookie_header(bd.load_credential())
    c = Chain(ck, budget=a.budget, cooldown=a.cooldown)

    print(f"═══ 从「{a.seed}」展开（最多 {a.rounds} 轮 / {a.budget} 请求）═══\n")

    # 第 0 轮：种子
    print("  ── 轮 0：种子 ──")
    if a.kind == "video":
        c.by_meta(a.seed)
    else:
        c.by_keyword(a.seed)

    for rnd in range(1, a.rounds + 1):
        feats = c.features()
        if not feats["authors"] and not feats["patterns"]:
            print(f"\n  ── 轮 {rnd}：没有新特征，停止 ──")
            break
        print(f"\n  ── 轮 {rnd}：用特征扩展 ──")
        before = len(c.seen)

        # ① 给「标题命中选题句式」的候选补元数据（抽新作者线索）
        c.expand_unexpanded(limit=6)
        feats = c.features()

        # ② 作者名 × 选题句式 —— 组合搜（比单搜作者精准）
        for _n, author in feats["authors"][:3]:
            c.by_keyword(author)
            for _m, pat in feats["patterns"][:4]:
                word = re.sub(r"[^\u4e00-\u9fffA-Za-z]", "", pat)
                if 2 <= len(word) <= 8:
                    c.by_keyword(f"{author} {word}")

        # ③ 只用选题句式搜（可能捞到别的作者的同类内容）
        for _m, pat in feats["patterns"][:4]:
            word = re.sub(r"[^\u4e00-\u9fffA-Za-z]", "", pat)
            if 2 <= len(word) <= 6:
                c.by_keyword(word, pages=1)

        added = len(c.seen) - before
        print(f"  → 本轮新增 {added} 条")
        if added == 0:
            print(f"  → 无新增，收敛，停止")
            break

    c.report()
    out = {bv: {**r, "sources": sorted(r["sources"])} for bv, r in c.seen.items()}
    Path(a.out).write_text(json.dumps(out, ensure_ascii=False, indent=1),
                           encoding="utf-8")
    print(f"\n  已存 {a.out}（{len(out)} 条）")
    print(f"  请求数 {c.calls}/{a.budget}")


if __name__ == "__main__":
    main()
