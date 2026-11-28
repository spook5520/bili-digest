#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""来源准入 —— 搬运 UP 的合集不进知识库。

用户规则（2026-11-28）：

    「请制定这类搬运视频全部禁止收藏和进库的规则」
    「原来如此那你只需要避免这类合集进库」
    「合集不进库不进是哪些？你一刀切了吗」

第一版按「所有合集都不进库」实现，用户随即追问是否一刀切 —— 确实切宽了：
live 库有 228 个有内容的合集，其中 200 个是音乐 / 游戏 / 原创向
（合集·摇滚/乐队、合集·电音、合集·我的世界…），只有搬运 UP 的 28 个是该挡的。
所以判据从「来源类型」收窄成「来源类型 + 搬运特征」：

    搬运特征：标题以「| 原频道名」结尾 ——
    搬运号把原标题译成中文、用竖线接原频道，如
        「Windows 软件冰山图 | Bog」
        「生命不能承受之重! 制作一套超重的钨金属套装 | NileBlue」
    实测（2026-11-28，live shelf.db）：该 UP 1020 条里 850 条命中（83.3%），
    其余 40 个 UP 最高 1.8%（327247876 的 132 条里 2 条）。
    所以「一个 UP 的 shelf 内容 >= 50% 命中、且样本 >= 8 条」判为搬运 UP。

规则：
    搬运 UP 的合集不进 knowledge.db、不进「收藏新增」队列；
    其他 UP 的合集照旧导入；
    用户亲手收藏的条目（收藏夹 / 稍后再看 / 专栏 / 私信）无论作者是谁
    都照常导入 —— 包括那 3 条（其中 1 条同时挂在搬运 UP 的合集下）。

已知局限（诚实说）：标题不带「| 原频道」后缀的搬运内容识别不到。这是启发式，
不是保证；发现漏网时补一条规则即可，不把判据写死成某个 mid 的拉黑。
"""

import re

# folder_id 约定（shelf.db.folder / membership）。
#
# 这些 id 分散在 bili_shelf 的四处写入点，但语义只在【这一处】定义：
# 收藏夹是 B站 的 10 位正整数；-1/-2/-3 是「B站没有对应收藏夹、但确实是
# 内容来源」的三类；合集用 -(1000000 + season_id)，与前三者不重叠。
FAVORITES_MIN = 1
TOVIEW_FOLDER_ID = -1       # 稍后再看
ARTICLES_FOLDER_ID = -2     # 专栏
SHARE_FOLDER_ID = -3        # 私信发来的视频
SEASON_ID_BASE = -1_000_000

_INGEST_IDS = (TOVIEW_FOLDER_ID, ARTICLES_FOLDER_ID, SHARE_FOLDER_ID)

# 搬运判定：标题末尾的「| 原频道名」。
#
# 要求竖线后是拉丁字母开头的 3~30 字符频道名，所以正常的「中文 | 中文」
# 副标题不会命中；而搬运号几乎都用这个格式标注原频道。
_MIRROR_TITLE = re.compile(
    r"[|｜]\s*[A-Za-z][A-Za-z0-9 .'&+_\-]{2,30}\s*$")

# 一个 UP 被判为搬运的最少样本与命中比例（依据见模块说明的实测分离度）。
MIRROR_MIN_VIDEOS = 8
MIRROR_RATIO = 0.5


def _as_int(folder_id) -> int | None:
    try:
        return int(folder_id)
    except (TypeError, ValueError):
        return None


def is_season_folder(folder_id) -> bool:
    """folder_id 是否属于合集（season）。

    合集 id 在 folder 表里是 -(1000000 + season_id)，season_id >= 1，
    所以实际取值为 -1000001 及以下。用 <= 兜住 -1000000 这个空位；
    早期实现用过 -(10000000 + season_id)，也一并覆盖。
    """
    fid = _as_int(folder_id)
    return fid is not None and fid <= SEASON_ID_BASE


def is_ingest_source(folder_id) -> bool:
    """该 folder 是否属于「非合集」的常规来源（收藏夹 / 稍后再看 / 专栏 / 私信）。

    合集不在这里判断 —— 合集看搬运特征（见 mirror_ups）。
    """
    fid = _as_int(folder_id)
    if fid is None:
        return False
    if fid in _INGEST_IDS:
        return True
    return fid >= FAVORITES_MIN


def looks_mirror_title(title: str) -> bool:
    """标题是否带搬运号常用的「| 原频道名」后缀。"""
    return bool(_MIRROR_TITLE.search((title or "").strip()))


def is_mirror_up(titles) -> bool:
    """一组该 UP 的标题里，搬运格式是否占多数（样本太少不判）。"""
    n = hit = 0
    for t in titles:
        n += 1
        if looks_mirror_title(t):
            hit += 1
    return n >= MIRROR_MIN_VIDEOS and hit / n >= MIRROR_RATIO


def mirror_ups(con) -> set[str]:
    """shelf 库里判为搬运的 UP mid 集合。

    只看 video 表（shelf 同步得到的事实），不看知识库 —— 这样即使某条
    还没入库，也能参与判定。
    """
    agg: dict[str, list[int]] = {}
    for mid, title in con.execute(
            "SELECT upper_mid, title FROM video "
            "WHERE upper_mid IS NOT NULL AND upper_mid != ''"):
        key = str(mid)
        rec = agg.setdefault(key, [0, 0])   # [总条数, 命中条数]
        rec[0] += 1
        if looks_mirror_title(title):
            rec[1] += 1
    return {mid for mid, (n, hit) in agg.items()
            if n >= MIRROR_MIN_VIDEOS and hit / n >= MIRROR_RATIO}


def source_kind(folder_id) -> str:
    """folder_id 的语义名，用于日志与测试；不参与判断。"""
    fid = _as_int(folder_id)
    if fid is None:
        return "unknown"
    if is_season_folder(fid):
        return "season"
    if fid == TOVIEW_FOLDER_ID:
        return "toview"
    if fid == ARTICLES_FOLDER_ID:
        return "articles"
    if fid == SHARE_FOLDER_ID:
        return "share"
    if fid >= FAVORITES_MIN:
        return "favorites"
    return "unknown"
