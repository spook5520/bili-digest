#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sources —— 来源类型的注册表（可配置、平台无关）

问题（见 docs-概念审计.md 问题 4）：
  「来源」这一概念在代码里有四种表达，且来源类型 `"up"` 硬编码在三个模块里。
  加一个平台就要改 source_weight / lifecycle / block_plus 三处。

降维后的做法：承认「来源」只有两类语义角色，且类型可注册：

  生产者（producer）  内容的作者 —— 别人的产出
    bilibili  up        UP主
    youtube   channel   频道
    zhihu     author    专栏作者
    rss       feed      博客/播客作者
    local     dir       本地目录

  容器（container）   内容的组织 —— 通常是「我的」归类
    bilibili  folder    收藏夹
    youtube   playlist  播放列表
    zhihu     collection 收藏夹
    rss       category  订阅分类
    local     tag       本地标签

关键性质：
  · 类型是【数据】而不是代码 —— 加平台只加一条注册，不改逻辑
  · 每个类型声明它适用的平台，用于校验
  · role 决定语义（生产者 vs 容器），供评分与屏蔽逻辑区分对待
    （屏蔽一个 UP 与屏蔽一个收藏夹，含义完全不同）

用法：
    from sources import register, kinds_for, role_of, label_of, PLATFORMS
    register("bilibili", "up", "producer", "UP主")
    kinds_for("bilibili")        → ["up", "folder"]
    role_of("up")                → "producer"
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


import sys
from dataclasses import dataclass, field

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")


@dataclass(frozen=True)
class SourceType:
    """一个来源类型

    kind        类型标识（用于 source_key 的中间段，如 "up"）
    role        'producer'（作者）或 'container'（组织方式）
    label       人类可读名
    platforms   适用平台（空表示全平台通用）
    """
    kind: str
    role: str
    label: str
    platforms: tuple = ()


ROLES = ("producer", "container")

# ── 注册表 ──
# 这是唯一需要改动的地方。加平台/加类型 = 加一行，其余代码不用动。
_BUILTIN = [
    # 平台        kind          role          label        适用平台
    ("bilibili", "up",         "producer",   "UP主",      ("bilibili",)),
    ("bilibili", "folder",     "container",  "收藏夹",     ("bilibili",)),
    ("bilibili", "partition",  "container",  "分区",       ("bilibili",)),
    ("youtube",  "channel",    "producer",   "频道",       ("youtube",)),
    ("youtube",  "playlist",   "container",  "播放列表",    ("youtube",)),
    ("zhihu",    "author",     "producer",   "专栏作者",    ("zhihu",)),
    ("zhihu",    "collection", "container",  "收藏夹",     ("zhihu",)),
    ("rss",      "feed",       "producer",   "订阅源",     ("rss",)),
    ("rss",      "category",   "container",  "订阅分类",    ("rss",)),
    ("local",    "dir",        "producer",   "本地目录",    ("local",)),
    ("local",    "tag",        "container",  "本地标签",    ("local",)),
    # 全平台通用
    ("generic",  "keyword",    "container",  "关键词",     ()),
    ("generic",  "tag",        "container",  "标签",       ()),
    # 平台自身作为一个来源：用于统计「某平台整体质量」。
    # 这个是必须注册的 —— extract_sources 会产出它，而 source_key 会校验它，
    # 不注册就会拦下自己生成的键（实际发生过）。
    ("generic",  "platform",   "container",  "平台",       ()),
]

_REGISTRY: dict = {}      # kind -> SourceType
_BY_PLATFORM: dict = {}   # platform -> [kind, ...]


def register(platform: str, kind: str, role: str, label: str,
             platforms: tuple = None) -> SourceType:
    """注册一个来源类型（幂等）"""
    if role not in ROLES:
        raise ValueError(f"role 必须是 {ROLES} 之一，收到 {role!r}")
    st = SourceType(kind=kind, role=role, label=label,
                    platforms=tuple(platforms) if platforms is not None
                    else (platform,))
    _REGISTRY[kind] = st
    for p in (st.platforms or ("*",)):
        _BY_PLATFORM.setdefault(p, [])
        if kind not in _BY_PLATFORM[p]:
            _BY_PLATFORM[p].append(kind)
    return st


for _row in _BUILTIN:
    register(*_row)


def kinds_for(platform: str = None) -> list:
    """某平台可用的来源类型；platform 为空则返回全部"""
    if platform is None:
        return sorted(_REGISTRY)
    out = list(_BY_PLATFORM.get(platform, []))
    for k in _BY_PLATFORM.get("*", []):
        if k not in out:
            out.append(k)
    return sorted(out)


def role_of(kind: str) -> str:
    st = _REGISTRY.get(kind)
    if st is None:
        raise KeyError(f"未注册的来源类型 {kind!r}；"
                       f"已注册：{sorted(_REGISTRY)}")
    return st.role


def label_of(kind: str) -> str:
    st = _REGISTRY.get(kind)
    return st.label if st else kind


def is_registered(kind: str) -> bool:
    return kind in _REGISTRY


def producers(platform: str = None) -> list:
    """生产者类来源（内容作者）"""
    return [k for k in kinds_for(platform) if _REGISTRY[k].role == "producer"]


def containers(platform: str = None) -> list:
    """容器类来源（组织方式）"""
    return [k for k in kinds_for(platform) if _REGISTRY[k].role == "container"]


def all_types() -> dict:
    return dict(_REGISTRY)


# ── 来源提取器 ──
# 每个来源类型声明「怎么从一条 item 里取出它的值」。
# 这是加平台时唯一需要写代码的地方，而提取器本身是数据驱动的（见下方内置实现）。
#
# 约定：提取器接收 (item: dict, extras: dict)，返回 (value, label) 或 None。
#   item    至少有 uid/platform/item_id/author_uid/author_name/saved_at
#   extras  item.extras 解析后的字典（平台特有字段，如 B站的 tname）

_EXTRACTORS: dict = {}


def extractor(*kinds):
    """注册提取器（可同时注册多个同形态的 kind）"""
    def deco(fn):
        for k in kinds:
            _EXTRACTORS[k] = fn
        return fn
    return deco


# 生产者类：绝大多数平台的「作者」都在 item.author_uid / author_name
@extractor("up", "channel", "author", "feed", "dir")
def _by_author(item, extras):
    v = item.get("author_uid")
    if not v:
        return None
    return (str(v), item.get("author_name") or str(v))


# 容器类：B站的 tname（分区）
@extractor("partition")
def _by_tname(item, extras):
    v = extras.get("tname")
    return (str(v), str(v)) if v else None


# 容器类：通用的「收藏夹/播放列表」—— 来自 collection_member 关系，
# 不在 item 上，故这里返回 None；rebuild 会单独用关系表补。
@extractor("folder", "playlist", "collection", "category", "tag")
def _by_relation(item, extras):
    return None


# 全平台的「平台自身」也算一个来源（用于统计某平台整体质量）
@extractor("_platform")
def _by_platform(item, extras):
    p = item.get("platform")
    return (str(p), str(p)) if p else None


def extract_sources(item: dict, extras: dict = None) -> list:
    """从一条 item 提取它的全部来源

    返回 [(kind, value, label), ...]，kind 已注册。
    这是 source_weight / block_plus 等模块的公共入口 ——
    它们不再各自硬编码 "up" / "partition"。
    """
    extras = extras or {}
    if isinstance(item.get("extras"), str) and not extras:
        import json as _json
        try:
            extras = _json.loads(item["extras"]) or {}
        except (ValueError, TypeError):
            extras = {}
    platform = item.get("platform")
    out = []
    for kind in kinds_for(platform):
        fn = _EXTRACTORS.get(kind)
        if fn is None:
            continue
        r = fn(item, extras)
        if r:
            out.append((kind, r[0], r[1]))
    # 平台自身
    p = _EXTRACTORS["_platform"](item, extras)
    if p:
        out.append(("platform", p[0], p[1]))
    return out


if __name__ == "__main__":
    print("  已注册的来源类型：")
    print(f"    {'kind':<12}{'role':<11}{'label':<12}适用平台")
    for k in sorted(_REGISTRY):
        st = _REGISTRY[k]
        print(f"    {st.kind:<12}{st.role:<11}{st.label:<12}"
              f"{', '.join(st.platforms) or '（全平台）'}")
    print(f"\n  按平台查询：")
    for p in ("bilibili", "youtube", "zhihu", "rss", "local"):
        print(f"    {p:<10} {kinds_for(p)}")
    print(f"\n  按角色查询：")
    print(f"    producer  {producers()}")
    print(f"    container {containers()}")
