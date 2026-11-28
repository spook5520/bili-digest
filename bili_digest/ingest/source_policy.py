#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""来源准入 —— 哪些 shelf 来源允许进知识库、报成「收藏新增」。

用户规则（2026-11-28）：

    「请制定这类搬运视频全部禁止收藏和进库的规则」
    「原来如此那你只需要避免这类合集进库」

背景（live 库实测）：某搬运 UP 的内容在库里 834 条，其中只有 3 条在用户的
默认收藏夹，其余 831 条全部来自「合集」整包同步。也就是说，把内容灌进库的
不是用户的收藏动作，而是合集同步 —— 合集是 UP 的整季投稿包，不是
「我决定要留」。

所以规则落在【来源层】而不是内容层：

    允许进库的来源：
        收藏夹（正 id）· 稍后再看（-1）· 专栏（-2）· 私信发来（-3）
    不允许：
        合集（season，-(1000000 + season_id)）—— 不写 knowledge.db，
        也不进「本地库还没有」队列。

为什么不做「内容判搬运」（读简介找 YouTube 链接 / 转载署名）：
  · 合集同步写进 shelf 的 video.intro 是空串（sync_seasons 只拿标题与统计），
    import 时没有简介可读；
  · 逐条抓简介再判，是把一个结构问题变成 N 次网络请求，还会因简介里
    顺口提一句 YouTube 而误杀原创；
  · 而合集与其它来源在 shelf.db 里本来就有明确的结构差别（folder_id 符号），
    用它做判据不需要猜。

用户亲手收藏的条目不受影响：它带收藏夹 membership，即使同时也挂在某个
合集下，仍按收藏处理 —— 实测那 3 条正是「收藏 + 合集」双挂。
"""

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


def _as_int(folder_id) -> int | None:
    try:
        return int(folder_id)
    except (TypeError, ValueError):
        return None


def is_season_folder(folder_id) -> bool:
    """folder_id 是否属于合集（season）。

    合集 id 在 folder 表里是 -(1000000 + season_id)，season_id >= 1，
    所以实际取值为 -1000001 及以下。用 <= 兜住 -1000000 这个空位。
    """
    fid = _as_int(folder_id)
    return fid is not None and fid <= SEASON_ID_BASE


def is_ingest_source(folder_id) -> bool:
    """该 folder 是否允许进库 / 报成「收藏新增」。

    合集与未知的负 id 都不算 —— 合集是 UP 的整季包，不是用户的收藏动作。
    """
    fid = _as_int(folder_id)
    if fid is None:
        return False
    if fid in _INGEST_IDS:
        return True
    return fid >= FAVORITES_MIN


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
