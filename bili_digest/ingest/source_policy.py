#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""来源准入 —— folder_id 的语义，以及「哪些来源可以进知识库」。

用户规则（2026-11-28）：

    「全部合集只保留我自己订阅的合集」
    「不完全提炼合集所有视频，只看订阅合集有无更新提醒我即可」
    「合集只保留必要信息比如所属作者和合集大概是什么类型」

于是 folder 表里的来源分成两类：

    可以进库   收藏夹（B站 10 位正整数）/ 稍后再看 -1 / 专栏 -2 / 私信 -3
    不进库     订阅合集 -(1000000 + season_id)

「合集在 folder 表里有一行」不等于「它的视频进库」：
订阅合集那一行只记录更新状态（作者 / 粗略类型 / 条数 / 最后更新时间），
不写 video、不写 membership，因此不参与提炼、不参与检索。

判据只在这里定义。id 语义散落在 bili_shelf 的多个写入点，
其它模块要 import 这里的函数，不要自己比字面量。
"""

# folder_id 约定。
#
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


def seasons_folder_id(season_id) -> int:
    """season_id → folder 表里的 id。"""
    return SEASON_ID_BASE - int(season_id)


def season_id_of(folder_id) -> int | None:
    """folder 表里的 id → season_id；不是合集时返回 None。"""
    fid = _as_int(folder_id)
    if fid is None or fid > SEASON_ID_BASE:
        return None
    return SEASON_ID_BASE - fid


def is_season_folder(folder_id) -> bool:
    """folder_id 是否属于合集（season）。

    合集 id 在 folder 表里是 -(1000000 + season_id)，season_id >= 1，
    所以实际取值为 -1000001 及以下。用 <= 兜住 -1000000 这个空位；
    早期实现用过 -(10000000 + season_id)，也一并覆盖。
    """
    fid = _as_int(folder_id)
    return fid is not None and fid <= SEASON_ID_BASE


def is_ingest_source(folder_id) -> bool:
    """该 folder 是否属于「内容可以进库」的来源（收藏夹 / 稍后再看 / 专栏 / 私信）。

    合集一律返回 False —— 订阅合集的成员关系本来就不写，
    这里返回 False 让「只在合集里」的条目不会进「收藏新增」队列。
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
