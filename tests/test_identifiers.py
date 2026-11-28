#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""标识符查询的行为测试 —— UID / BV 必须走精确匹配，且结论带覆盖度

为什么这些断言值得写（2026-11-28 的真实错答，不是假想风险）：

  问「收藏夹有 UID:1703875863 的视频吗」：
    · 语义检索返回 3 条无关视频，verdict 却是 "yes"
      → 这里锁「标识符问题不得进入检索路径」（answer() 必须是唯一出口，
        kb_ask / kb_search 在检索前就返回）
    · 更早的一次答「没有」，依据是当时只有 1296 条 item 的部分索引
      → 这里锁「每个结论都带 coverage（条数 + 同步时间）」
    · 收藏夹里有、知识库还没入库的条目
      → 这里锁「shelf_only 单列」，不能混进 items 说成"库里有"

★ 与 test_behaviors.py 相同的两条纪律：
  1) 每个测试在临时目录造库，造库前先确认不是生产库（_assert_not_production）
  2) 做负向验证前必须清 __pycache__（mtime+size 相同会复用旧字节码）
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bili_digest.paths import DB as REAL_DB          # noqa: E402
from bili_digest.schema import core_schema as cs     # noqa: E402

# 与 bili_digest/ingest/bili_shelf.py:connect() 的 DDL 保持一致。
# 不直接调 connect()，因为它写死 paths.SHELF_DB（生产库）——
# 测试造库要落在临时目录，这里只抄结构。
SHELF_DDL = """
CREATE TABLE folder (
    id          INTEGER PRIMARY KEY,
    title       TEXT,
    media_count INTEGER,
    attr        INTEGER,
    fav_time    INTEGER,
    synced_at   INTEGER
);
CREATE TABLE video (
    bvid TEXT PRIMARY KEY, title TEXT, intro TEXT,
    upper_mid INTEGER, upper TEXT, fav_time INTEGER, pubtime INTEGER,
    duration INTEGER, play INTEGER, danmaku INTEGER, cover TEXT,
    attr INTEGER, type INTEGER, fetched_at INTEGER
);
CREATE TABLE membership (
    folder_id INTEGER, bvid TEXT, fav_time INTEGER,
    PRIMARY KEY (folder_id, bvid)
);
"""


def _assert_not_production(path: str) -> None:
    p = os.path.abspath(path)
    real = os.path.abspath(str(REAL_DB))
    if p == real:
        raise AssertionError("测试试图使用生产库：%s" % p)
    if not p.startswith(os.path.abspath(tempfile.gettempdir())):
        raise AssertionError("测试库不在临时目录内：%s" % p)


def make_kb(rows: list) -> sqlite3.Connection:
    """造一个带真实 schema 的知识库；rows 是 item 的 6 元组列表

    (item_id, title, author_uid, author_name, saved_at, duration_sec)
    """
    d = tempfile.mkdtemp(prefix="bd-id-")
    path = os.path.join(d, "kb.db")
    _assert_not_production(path)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.executescript(cs.DDL)
    for item_id, title, mid, name, saved, dur in rows:
        con.execute(
            "INSERT INTO item(uid,platform,item_id,title,author_uid,author_name,"
            "saved_at,duration_sec) VALUES(?,?,?,?,?,?,?,?)",
            ("bilibili:" + item_id, "bilibili", item_id, title, mid, name,
             saved, dur))
    con.commit()
    return con


def make_shelf(videos: list, folders: list, memberships: list) -> str:
    d = tempfile.mkdtemp(prefix="bd-shelf-")
    path = os.path.join(d, "shelf.db")
    _assert_not_production(path)
    con = sqlite3.connect(path)
    con.executescript(SHELF_DDL)
    for fid, title, n, synced in folders:
        con.execute("INSERT INTO folder(id,title,media_count,synced_at) "
                    "VALUES(?,?,?,?)", (fid, title, n, synced))
    for bvid, title, mid, upper, fav in videos:
        con.execute("INSERT INTO video(bvid,title,upper_mid,upper,fav_time) "
                    "VALUES(?,?,?,?,?)", (bvid, title, mid, upper, fav))
    for fid, bvid, fav in memberships:
        con.execute("INSERT INTO membership(folder_id,bvid,fav_time) "
                    "VALUES(?,?,?)", (fid, bvid, fav))
    con.commit()
    con.close()
    return path


class TestParse(unittest.TestCase):
    """只认有格式锚点的标识符；认不出就交回语义检索，不猜。"""

    def test_uid_with_colon(self):
        from bili_digest.retrieve.identifiers import parse_identifier
        self.assertEqual(parse_identifier("收藏夹有UID:1703875863的视频吗"),
                         {"kind": "up", "value": "1703875863"})

    def test_uid_fullwidth_colon_and_spaces(self):
        from bili_digest.retrieve.identifiers import parse_identifier
        self.assertEqual(parse_identifier("UID：477269819 是谁"),
                         {"kind": "up", "value": "477269819"})
        self.assertEqual(parse_identifier("mid=12345678"),
                         {"kind": "up", "value": "12345678"})

    def test_bv_and_bilibili_prefix(self):
        from bili_digest.retrieve.identifiers import parse_identifier
        want = {"kind": "video", "value": "BV17qCgY6EXw"}
        self.assertEqual(parse_identifier("BV17qCgY6EXw 讲了什么"), want)
        self.assertEqual(parse_identifier("看看 bilibili:BV17qCgY6EXw"), want)

    def test_two_identifiers_is_not_an_identifier_query(self):
        """"BV1x 和 BV1y 有什么区别"是对比问题，不能当成"查第一条"。"""
        from bili_digest.retrieve.identifiers import parse_identifier
        self.assertIsNone(
            parse_identifier("对比 BV17qCgY6EXw 和 BV1KtcvevE3o"))

    def test_plain_text_and_bare_numbers_are_not_identifiers(self):
        from bili_digest.retrieve.identifiers import parse_identifier
        self.assertIsNone(parse_identifier("收藏夹里有雪漠的视频吗"))
        self.assertIsNone(parse_identifier("2024 年那个视频讲了什么"))


class TestAnswer(unittest.TestCase):
    """answer() 的两件事：精确匹配 + 结论带覆盖度。"""

    def setUp(self):
        d = tempfile.mkdtemp(prefix="bd-id-")
        self.path = os.path.join(d, "kb.db")
        _assert_not_production(self.path)
        self.con = sqlite3.connect(self.path)
        self.con.row_factory = sqlite3.Row
        self.con.executescript(cs.DDL)
        # 两条属于目标 UP、一条属于别人 —— 第三条是"近邻"噪音，必须不被命中
        rows = [
            ("BV17qCgY6EXw", "Photon 光影生存向色调", "1703875863", "雪漠的方块奇遇", 1735022386, 297),
            ("BV1KtcvevE3o", "Photon-Gams 清淡色调", "1703875863", "雪漠的方块奇遇", 1746019162, 440),
            ("BV1dS4y1R75Q", "WiFi 原理说透", "477269819", "知乎纸飞机", 1758625241, 5749),
        ]
        for item_id, title, mid, name, saved, dur in rows:
            self.con.execute(
                "INSERT INTO item(uid,platform,item_id,title,author_uid,"
                "author_name,saved_at,duration_sec) VALUES(?,?,?,?,?,?,?,?)",
                ("bilibili:" + item_id, "bilibili", item_id, title, mid, name,
                 saved, dur))
        self.con.execute("INSERT INTO collection(id,platform,name,total) "
                         "VALUES('bilibili:1','bilibili','默认收藏夹',2)")
        self.con.execute("INSERT INTO collection(id,platform,name,total) "
                         "VALUES('bilibili:-1','bilibili','稍后再看',1)")
        self.con.execute("INSERT INTO collection_member(collection_id,item_uid,added_at) "
                         "VALUES('bilibili:1','bilibili:BV17qCgY6EXw',1735022386)")
        self.con.execute("INSERT INTO collection_member(collection_id,item_uid,added_at) "
                         "VALUES('bilibili:-1','bilibili:BV17qCgY6EXw',1735022390)")
        for i, kind in enumerate(("subtitle_seg", "summary")):
            self.con.execute(
                "INSERT INTO content_block(item_uid,kind,text,hash) "
                "VALUES('bilibili:BV17qCgY6EXw',?,?,?)",
                (kind, "块 %d" % i, "h%d" % i))
        self.con.commit()

        self.shelf = make_shelf(
            videos=[("BV17qCgY6EXw", "Photon 光影生存向色调", 1703875863, "雪漠的方块奇遇", 1735022386),
                    ("BV1zzzzzzzzz", "只在收藏夹、没入库的一条", 1703875863, "雪漠的方块奇遇", 1700000000)],
            folders=[(1, "默认收藏夹", 2, 1791665105)],
            memberships=[(1, "BV17qCgY6EXw", 1735022386)])

    def tearDown(self):
        self.con.close()

    def test_up_lookup_returns_exact_items_only(self):
        from bili_digest.retrieve.identifiers import answer
        out = answer(self.con, "收藏夹有UID:1703875863的视频吗", shelf_path=self.shelf)
        self.assertIsNotNone(out)
        self.assertEqual(out["intent"], "identifier")
        self.assertEqual(out["state"], "found")
        self.assertEqual(sorted(i["item_id"] for i in out["items"]),
                         ["BV17qCgY6EXw", "BV1KtcvevE3o"])
        # 近邻噪音不能出现（它属于另一个 UID）
        self.assertNotIn("BV1dS4y1R75Q", [i["item_id"] for i in out["items"]])

    def test_collections_and_block_counts(self):
        from bili_digest.retrieve.identifiers import answer
        out = answer(self.con, "UID:1703875863", shelf_path=self.shelf)
        it = [i for i in out["items"] if i["item_id"] == "BV17qCgY6EXw"][0]
        self.assertEqual([c["name"] for c in it["collections"]],
                         ["默认收藏夹", "稍后再看"])
        self.assertEqual(it["blocks"], 2)
        self.assertIsNotNone(it["saved_at"])

    def test_shelf_only_is_separate_from_items(self):
        """收藏夹里有、知识库没入库的 —— 不能说成"库里有"。"""
        from bili_digest.retrieve.identifiers import answer
        out = answer(self.con, "UID:1703875863", shelf_path=self.shelf)
        self.assertEqual([s["bvid"] for s in out["shelf_only"]], ["BV1zzzzzzzzz"])
        self.assertEqual(len(out["items"]), 2)

    def test_absent_still_reports_coverage(self):
        """「没有」必须带边界 —— 这正是当初错答「没有」的那个缺口。"""
        from bili_digest.retrieve.identifiers import answer
        out = answer(self.con, "UID:123456", shelf_path=self.shelf)
        self.assertEqual(out["state"], "absent")
        self.assertEqual(out["items"], [])
        self.assertEqual(out["coverage"]["knowledge_items"], 3)
        self.assertEqual(out["coverage"]["shelf_videos"], 2)
        self.assertIsNotNone(out["coverage"]["shelf_synced_at"])
        self.assertIn("覆盖范围", out["next"])
        self.assertIn("没有", out["next"])

    def test_video_lookup_by_bv(self):
        from bili_digest.retrieve.identifiers import answer
        out = answer(self.con, "BV1KtcvevE3o 讲了什么", shelf_path=self.shelf)
        self.assertEqual(out["state"], "found")
        self.assertEqual([i["item_id"] for i in out["items"]], ["BV1KtcvevE3o"])

    def test_non_identifier_returns_none(self):
        """普通问题必须原样交回语义检索，不能被这层吞掉。"""
        from bili_digest.retrieve.identifiers import answer
        self.assertIsNone(answer(self.con, "RAG 和微调有什么区别",
                                 shelf_path=self.shelf))

    def test_missing_shelf_is_reported_not_crashed(self):
        from bili_digest.retrieve.identifiers import answer
        out = answer(self.con, "UID:1703875863",
                     shelf_path=os.path.join(tempfile.mkdtemp(prefix="bd-noshelf-"), "x.db"))
        self.assertEqual(out["state"], "found")
        self.assertIsNone(out["coverage"]["shelf_videos"])
        self.assertIn("不可用", out["next"])


if __name__ == "__main__":
    unittest.main()
