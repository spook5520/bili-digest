#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
classify —— 内容分类：判断一个条目「值不值得提炼」

问题：
  音乐/歌曲/剧情类视频没有可总结的知识内容 —— 对它们跑 LLM 提炼
  是纯浪费（token + 时间），而且产出的 summary 也没有使用价值。

  而「值不值得提炼」与「值不值得收藏」是两个不同的问题：
  用户收藏一首歌是有意义的（可能想再听），但不需要总结它讲了什么。

做法：
  · 类型判定基于「可观察特征」：tags / 标题 / 是否有字幕 / 时长
  · 规则是【数据】（三个关键词表 + 阈值），加类型只需加词
  · 分级判定：worth_digesting 为 False 时 refine 跳过 LLM，但内容照常入库与检索

内容类型（content_kind）—— ★ 它【只是元数据，不决定提炼】
  knowledge      知识型：教程 / 讲解 / 科普 / 分析
  tool           工具型：软件分享 / 资源推荐
  music          音乐型：歌曲 / 翻唱 / MV / 纯音乐
  entertainment  娱乐型：剧情 / 搞笑 / 玩梗 / 游戏
  vlog           生活型：日常 / 旅行 / 美食
  unknown        未判定

  ★ 为什么类型不参与 extractable 的判定（2026-10 实测）

  本文档此前写的是「music / entertainment → 不值得提炼」，那描述的是
  曾经设想的逻辑；而实现一直没这么做，仅按【素材量】决定。实测下来
  实现是对的，那种按类型挡的做法会误杀：

    · 类型判定本身不可靠 —— 353 条里 137 条（39%）落到 unknown，
      而其余多带多标签（entertainment+knowledge 78 条）。
    · 「music」这一标签尤其容易误标：标题或标签里出现「配乐 / 翻唱 /
      语音」就会命中。实测被判为 music 且已提炼的条目里，有北大光华的
      《行为经济学》课程、《CPU 喜欢什么样的程序》技术讲解 —— 它们被提炼
      出的摘要都准确且有价值。
    · 反过来，真正判「不提炼」的 26 条，理由【全部】是「素材量不足」，
      没有一条是「因为是音乐/剧情」。

  所以规则保持为：**只看素材量**。类型照常算、照常存，供检索与展示用，
  但不做提炼的门（门宁松勿紧 —— 误杀一个技术视频的代价，远大于为一条
  娱乐视频多花一次 LLM 调用）。
"""

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)
import paths  # noqa: E402,F401


import json
import re
import sys
from dataclasses import dataclass, field

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")


# ── 关键词表（数据，不是代码）──
# 加类型/调判定只改这里。全部小写匹配，中文直接子串匹配。
#
# 注意区分两类标签：
#   内容性质标签（搞笑 / 鬼畜 / 音乐）      → 用于判定值不值得提炼
#   平台分类标签（单机游戏 / 沙盒游戏 / Minecraft / 我的世界）
#                                         → 不用于判定！
# 实测：某个讲航空学与正多面体的技术视频
#   的 tags 是 ['我的世界','结构','单机游戏','模组','沙盒游戏','Minecraft',
#   '航空学','正多面体'] —— 内容是技术科普，但因为带了 '单机游戏'
#   这个平台分类标签，被判成娱乐而跳过提炼。分类标签说的是「放在哪个区」，
#   不是「内容是什么」。

TAGS = {
    "knowledge": [
        # 形式
        "教程", "学习", "入门", "讲解", "科普", "教学", "干货", "知识",
        "分析", "课程", "公开课", "doc", "guide", "tutorial", "lecture",
        # 领域/学科（按 tag 实际分布补）
        "科技", "编程", "开发", "逆向", "安全", "算法", "架构", "源码",
        "数学", "物理", "化学", "生物", "医学", "法律", "历史", "哲学",
        "经济", "金融", "财经", "考研", "考公", "心理", "统计", "工程",
        "航空", "航天", "电子", "电路", "机械", "材料", "光学", "语言",
        "英语", "写作", "论文", "研究", "实验", "理论", "原理", "机制",
        "设计", "建模", "渲染", "剪辑技巧", "摄影技巧", "音乐理论",
    ],
    "tool": [
        "软件", "工具", "资源", "插件", "开源", "免费", "下载", "神器",
        "app", "tool", "software", "utility", "share", "替代",
        "跨平台", "自部署", "脚本", "自动化", "插件", "拓展",
    ],
    "music": [
        "音乐", "歌曲", "翻唱", "原创音乐", "mv", "bgm", "纯音乐",
        "演奏", "钢琴", "吉他", "乐队", "说唱", "rap", "翻调", "编曲",
        "作曲", "唱见", "vocaloid", "初音", "音mad", "电音", "伴奏",
        "歌回", "填词", "同人曲",
    ],
    "entertainment": [
        # 只放「内容性质」标签 —— 不放平台分类（游戏/动画/番剧等）
        "搞笑", "沙雕", "玩梗", "鬼畜", "剧情", "短剧", "整活",
        "娱乐", "趣事", "段子", "综艺", "魔性", "迷惑行为", "名场面",
        "切片", "reaction", "吐槽",
    ],
    "vlog": [
        "日常", "vlog", "生活", "旅行", "美食", "探店", "开箱", "记录",
    ],
}

# 这些标签是「平台分类」，出现不改变判定 —— 显式列出以便审查
PLATFORM_ONLY_TAGS = [
    "单机游戏", "沙盒游戏", "网络游戏", "手机游戏", "电子竞技",
    "我的世界", "minecraft", "游戏实况", "游戏解说",
    "动画", "番剧", "影视", "纪录片", "娱乐区", "生活区", "科技区",
]

# 标题里的强特征（比 tags 更直接）
#
# 设计原则：宁可漏判（落到 unknown → 保守提炼），也不误杀。
# 实测（两条都是被过宽的正则误杀的）：
#   「【模组发布】MyMusicBridgeMod 1.0.0 版本发布！」
#     → 技术内容，但 'music' 在 'MusicBridge' 里被子串匹配
#   「【盘点某平台上真能"学东西"的游戏】」
#     → 游戏盘点，但被「整个标题是书名号短语」那条匹配（原正则写成
#       ^[《【\[] .* [》】\]]$ ，允许中间再出现书名号，等于匹配任意
#       以书名号开头并结尾的标题）
TITLE_PATTERNS = {
    "music": [
        # 明确音乐形态 —— 这些词本身就说明是音乐视频，不依赖上下文
        r"(纯音乐|伴奏|翻唱|弹唱|演奏版|歌回|填词翻唱)",
        r"\b(cover|remix|official audio|lyric video|music video)\b",
        # 书名号短语 + 音乐动作（《歌名》翻唱 / 【曲名】演奏）
        r"[《【\[](.*?)[》】\]]\s*(歌曲|翻唱|演奏|cover|mv)",
        r"(歌名|歌词|歌曲)\s*[:：]",
        # 说明：曾有一条「整个标题就是一个书名号短语」的规则，已删除 ——
        # 书名号在 B站标题里既用于歌名也用于强调，该规则无法区分，
        # 实测把「【盘点 steam 上真能学东西的游戏】」误判成音乐。
    ],
    "entertainment": [
        r"(笑死|沙雕|离谱|整活|炸房|鬼畜)",
        r"(第\d+集|完结|番剧)",
    ],
}



@dataclass
class Verdict:
    content_kinds: list              # 多值！如 ["music","knowledge"]（音乐教程）
    extractable: bool | None         # 素材够不够提炼；None = 尚未抓取，判不了
    retain: bool                     # 是否保留到知识库（与提炼无关）
    reason: str
    evidence_used: list = field(default_factory=list)

    def __str__(self):
        k = "+".join(self.content_kinds) or "?"
        if self.extractable is None:
            e = "待判"
        else:
            e = "可提炼" if self.extractable else "无可提炼素材"
        r = "保留" if self.retain else "不保留"
        return f"{k} → {e}（{r}；{self.reason}）"

    @property
    def worth_digesting(self):
        """兼容旧接口：素材够或判不了（保守）都算值得"""
        return self.extractable is not False


# 保留与提炼的关系（都可在调用处覆盖）：
#   有素材      → 提炼 + 保留
#   素材太少    → 不提炼，但仍保留（收藏本身是保留信号）
#   命中屏蔽    → 不保留（由 blocklist 判定，不在分类范围）
RETAIN_ALWAYS = True

# 素材量下限：低于这个量，任何提炼都产不出有意义的内容。
# 注意这是【提炼】的门槛，不是【保留】的门槛 —— 内容仍会入库并可检索。

# 信号词：从弹幕/评论判断内容性质。
# 弹幕与评论最接近观众真实反应，比 tags 更贴近「这是什么内容」。
SIGNALS = {
    "knowledge": [
        "学到了", "讲得好", "讲的真好", "讲得真好", "老师", "笔记", "懂了",
        "复习", "干货", "讲解", "细", "详细", "怎么", "如何", "为什么",
        "原理", "教程", "下一课", "进阶", "求教程", "up主能不能讲",
    ],
    "tool": [
        "好用", "下载", "装好", "配置", "安装", "在哪下", "求地址",
        "有链接吗", "白嫖", "已装", "安卓能装吗", "win能用吗",
    ],
    "music": [
        "求bgm", "什么歌", "歌名", "好听", "循环", "歌手", "翻唱",
        "单曲", "原曲", "什么曲子", "音源", "谁的歌",
    ],
    "entertainment": [
        "哈哈", "笑死", "笑", "草", "绝了", "鬼畜", "前方高能",
        "名场面", "太魔性", "乐死", "绷不住",
    ],
}

# 内容量下限：低于这个量，任何提炼都产不出有意义的内容。
# 注意这是【提炼】的门槛，不是【保留】的门槛 —— 内容仍会入库并可检索。
MIN_EVIDENCE_CHARS = 60
MIN_CHARS_FOR_DIGEST = 200      # 字幕字数下限（用于 unknown 兜底）


def norm_tags(tags) -> list:
    """标签规范化：把各种形态统一成 list[str]（去空、去重、保序）

    接受：逗号串 / list[str] / list[dict{tag_name}] / JSON 串 / None
    为什么放在这里：标签有四种形态流进来（B站 API 的 [{tag_name}]、
    fetch_meta 拼的逗号串、入库后的 list、LLM 产的 JSON），
    此前各模块各写一遍转换，导致 adapters 里那处按 [{tag_name}] 处理
    逗号串 → AttributeError → tags 从来没入过库。
    """
    if not tags:
        return []
    if isinstance(tags, str):
        s = tags.strip()
        if not s:
            return []
        if s[:1] in "[{":            # JSON
            try:
                v = json.loads(s)
            except (ValueError, TypeError):
                v = None
            if isinstance(v, list):
                return norm_tags(v)
            if isinstance(v, str):
                return norm_tags(v)
        # 逗号 / 顿号 / 竖线 分隔
        parts = re.split(r"[,，、|]", s)
        out = []
        for p in parts:
            p = p.strip()
            if p and p not in out:
                out.append(p)
        return out
    if isinstance(tags, (list, tuple, set)):
        out = []
        for t in tags:
            if isinstance(t, dict):
                # B站 API 形态
                t = t.get("tag_name") or t.get("name") or t.get("tag") or ""
            t = str(t).strip()
            if t and t not in out:
                out.append(t)
        return out
    return [str(tags).strip()]


def _norm_tags(tags) -> str:
    """标签 → 用于匹配的小写串"""
    return " ".join(norm_tags(tags)).lower()


def classify(title: str = "", tags=None, sub_chars: int = 0,
             duration: int = 0, n_blocks: int = 0, kind_hint: str = None,
             danmaku_text: str = "", comment_text: str = "",
             n_danmaku: int = 0, n_comment: int = 0) -> Verdict:
    """判定内容类型与「素材够不够提炼」

    只回答两件事（不决定用什么提炼模板 —— 那是素材自己的事）：
      content_kinds  内容是什么类型（可多值：音乐教程 = music + knowledge）
      extractable    素材够不够支撑一次提炼（None = 尚未抓取，判不了）
      retain         是否保留到知识库（与 extractable 无关）

    「总结」与「保留」必须分开：
      收藏一首歌   → 保留，素材太少 → extractable=False, retain=True
      收藏一个教程 → 保留并提炼    → extractable=True,  retain=True

    为什么不分类型给策略（曾经的错误方向）：
      按知识/音乐/工具各写一份 prompt = 多份要维护、会漂移的东西，
      复杂度随类型数线性增长。正确做法是让素材自己说话 ——
      教程素材里自然有要点，音乐素材里自然有曲目（见 extract.PROMPT）。

    证据来源（按可信度）：
      ① 弹幕/评论信号 —— 最接近观众真实反应
      ② 标签（tags）
      ③ 标题特征
      ④ 内容量（字幕字数 / 块数）
    """
    title = title or ""
    tags_list = norm_tags(tags)
    tg = " ".join(tags_list).lower()
    used = []

    # ── 类型证据：标签 ──
    tag_scores = {}
    for kind, words in TAGS.items():
        n = sum(1 for w in words if w in tg)
        if n:
            tag_scores[kind] = n
            used.append(f"tags:{kind}×{n}")

    # ── 类型证据：标题 ──
    title_kinds = set()
    for kind, pats in TITLE_PATTERNS.items():
        for p in pats:
            if re.search(p, title, re.I):
                title_kinds.add(kind)
                used.append(f"标题:{kind}")
                break

    # ── 类型证据：弹幕/评论信号（观众反应）──
    sig_scores = {}
    for kind, words in SIGNALS.items():
        n = 0
        for w in words:
            n += danmaku_text.lower().count(w)
            n += comment_text.lower().count(w)
        if n:
            sig_scores[kind] = n
            used.append(f"弹幕/评论:{kind}×{n}")
    # 弹幕里高密度的「哈」是最强的娱乐信号，单独加权
    if danmaku_text and n_danmaku >= 20:
        hh = danmaku_text.count("哈")
        if hh >= 10:
            sig_scores["entertainment"] = sig_scores.get("entertainment", 0) + min(
                hh // 10, 5)
            used.append(f"弹幕:哈×{hh}")

    # ── 合并成多值类型 ──
    kinds = set(tag_scores) | title_kinds
    for kind, n in sig_scores.items():
        if n >= (3 if kind == "entertainment" else 2):
            kinds.add(kind)
    if kind_hint in TAGS:
        kinds.add(kind_hint)
        used.append(f"上游指定:{kind_hint}")
    if not kinds:
        kinds.add("unknown")

    # ── 素材够不够提炼 ──
    dm_chars = len(danmaku_text or "")
    cm_chars = len(comment_text or "")
    has_material = (sub_chars >= MIN_CHARS_FOR_DIGEST) or \
                   (dm_chars + cm_chars >= MIN_EVIDENCE_CHARS) or \
                   (n_blocks >= 10 and (n_danmaku + n_comment) >= 5)
    fetched = (n_blocks > 0) or (sub_chars > 0)

    if not fetched:
        # 未抓取 ≠ 没内容可总结。
        # 实测踩过：把未抓取的一律判「无可总结」，
        # 287 条（含「我修复了Windows过渡动画的Bug」这类技术内容）
        # 被标成不提炼，且被提炼队列永久排除。
        return Verdict(sorted(kinds), None, RETAIN_ALWAYS,
                       "尚未抓取，素材量未知", used)

    if not has_material:
        return Verdict(sorted(kinds), False, RETAIN_ALWAYS,
                       "已抓取但素材量不足（字幕少且无弹幕评论）—— 但保留", used)

    return Verdict(sorted(kinds), True, RETAIN_ALWAYS,
                   "素材充足", used)


def classify_item(con, uid: str) -> Verdict:
    """便捷入口：直接从库里取证据并判定（在 pipeline 里用这个）"""
    import evidence as ev_mod
    ev = ev_mod.gather(con, uid)
    return classify(
        title=ev["title"], tags=ev["tags"], sub_chars=ev["sub_chars"],
        duration=ev["duration"], n_blocks=ev["n_blocks"],
        danmaku_text=ev["danmaku_text"], comment_text=ev["comment_text"],
        n_danmaku=ev["n_danmaku"], n_comment=ev["n_comment"])


def extractable(con, uid: str) -> bool:
    """只问「素材够不够提炼」（None 视为够 —— 未抓取时保守放行）"""
    v = classify_item(con, uid)
    return v.extractable is not False


def worth_digesting(title: str = "", tags=None, sub_chars: int = 0,
                    duration: int = 0, n_blocks: int = 0,
                    kind_hint: str = None, **kw) -> bool:
    """兼容旧接口：素材够或判不了（保守）都算值得"""
    return classify(title, tags, sub_chars, duration, n_blocks,
                    kind_hint, **kw).extractable is not False


def all_types() -> list:
    return sorted(TAGS)


if __name__ == "__main__":
    cases = [
        ("某 Android Frida Hook 入门教程", "科技猎手,学习,frida教程", 4000, 2668),
        ("《起风了》翻唱", "音乐,翻唱", 0, 240),
        ("某音MAD作品", "音乐,鬼畜", 40, 180),
        ("某个 30 秒的短视频", "", 0, 30),
        ("无名视频但有大量字幕", "", 3000, 900),
        ("某玩梗视频加强版", "搞笑,玩梗", 0, 120),
        ("一站式无线充电桌垫终极PLUS", "数码,分享", 400, 300),
    ]
    print(f"  {'标题':<34}{'类型':<16}{'分数':<8}理由")
    print("  " + "-" * 96)
    for title, tags, sc, dur in cases:
        v = classify(title, tags, sc, dur)
        print(f"  {title[:32]:<34}{v.content_kind:<16}"
              f"{'提炼' if v.worth_digesting else '跳过':<8}{v.reason[:44]}")
