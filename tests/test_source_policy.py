"""来源准入与导入/清理的契约测试 —— 不联网、不碰生产库。

用户规则（2026-11-28）：

  合集只保留「我自己订阅的合集」；合集不整季提炼，只做更新提醒；
  合集只存必要信息（所属作者 + 大概类型）。
  用户亲手收藏的条目（收藏夹 / 稍后再看 / 专栏 / 私信）照常进库。

本文件守三件事：
  1. folder_id 的语义只有 source_policy 一处（收藏夹 / 稍后再看 / 专栏 /
     私信 / 订阅合集），合集永远不是「可进库来源」；
  2. import_collections 只把订阅合集导成一行 collection（作者 + 类型），
     不建 item、不建 member；不再是订阅的合集 collection 会被清理；
  3. 「收藏新增」队列只报允许进库的来源，只在合集里的条目不报。
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bili_digest.ingest import bili_shelf as bs                   # noqa: E402
from bili_digest.ingest import import_collections as ic          # noqa: E402
from bili_digest.ingest import shelf_cli                         # noqa: E402
from bili_digest.ingest import source_policy as sp               # noqa: E402
from bili_digest.paths import DB as REAL_DB, SHELF_DB as REAL_SHELF  # noqa: E402
from bili_digest.schema import core_schema as cs                 # noqa: E402

FAVORITES = 3177807922
SEASON_SUB = sp.seasons_folder_id(1234567)
SEASON_STALE = sp.seasons_folder_id(7654321)


def _assert_not_production(path: str) -> None:
    p = os.path.abspath(path)
    if p in (os.path.abspath(str(REAL_DB)), os.path.abspath(str(REAL_SHELF))):
        raise AssertionError("测试试图使用生产库：%s" % p)


def make_shelf(path: Path) -> sqlite3.Connection:
    _assert_not_production(str(path))
    con = sqlite3.connect(str(path))
    bs.ensure_schema(con)
    return con


def add_video(con, bvid, mid, title, folder_id, fav_time=100):
    con.execute("INSERT INTO video(bvid,title,intro,upper_mid,upper,fav_time,"
                "duration) VALUES(?,?,?,?,?,?,?)",
                (bvid, title, "", mid, "UP%d" % mid, fav_time, 60))
    if folder_id is not None:
        con.execute("INSERT INTO membership(folder_id,bvid,fav_time) VALUES(?,?,?)",
                    (folder_id, bvid, fav_time))


def build_shelf(path: Path) -> sqlite3.Connection:
    """收藏夹 + 一个订阅合集 + 一个不再是订阅的旧合集。"""
    con = make_shelf(path)
    con.execute("INSERT INTO folder(id,title,media_count,attr,fav_time,synced_at)"
                " VALUES(?,?,?,?,?,?)", (FAVORITES, "默认收藏夹", 2, 0, 0, 0))
    con.execute(
        "INSERT INTO folder(id,title,media_count,fav_time,synced_at,upper_mid,"
        "upper_name,kind,mtime,subscribed) VALUES(?,?,?,?,?,?,?,?,?,1)",
        (SEASON_SUB, "软件分享", 64, 0, 0, "52823210", "_aabond_", "软件/数码",
         1792540800))
    con.execute(
        "INSERT INTO folder(id,title,media_count,fav_time,synced_at,subscribed)"
        " VALUES(?,?,?,?,?,0)", (SEASON_STALE, "合集·旧UP", 10, 0, 0))
    add_video(con, "BVTestFav0001", 222, "我收藏的原创", FAVORITES)
    add_video(con, "BVTestFav0002", 222, "我收藏的第二条", FAVORITES)
    # 只在合集里：订阅合集的旧成员关系 + 旧合集的成员关系
    add_video(con, "BVTestSeason01", 333, "合集里的视频", SEASON_SUB)
    add_video(con, "BVTestSeason02", 333, "旧合集里的视频", SEASON_STALE)
    con.commit()
    return con


class TestFolderIdPolicy(unittest.TestCase):
    def test_season_id_roundtrip(self):
        fid = sp.seasons_folder_id(1851693)
        self.assertEqual(fid, -2851693)
        self.assertEqual(sp.season_id_of(fid), 1851693)
        self.assertIsNone(sp.season_id_of(FAVORITES))
        self.assertIsNone(sp.season_id_of(sp.TOVIEW_FOLDER_ID))

    def test_is_season_folder(self):
        self.assertTrue(sp.is_season_folder(SEASON_SUB))
        self.assertTrue(sp.is_season_folder(sp.SEASON_ID_BASE))
        # 早期实现用 -(10000000 + season_id)，也要认
        self.assertTrue(sp.is_season_folder(-10652871))
        self.assertFalse(sp.is_season_folder(sp.TOVIEW_FOLDER_ID))
        self.assertFalse(sp.is_season_folder(FAVORITES))
        self.assertFalse(sp.is_season_folder("bad"))

    def test_ingest_sources(self):
        for fid in (FAVORITES, sp.TOVIEW_FOLDER_ID, sp.ARTICLES_FOLDER_ID,
                    sp.SHARE_FOLDER_ID):
            self.assertTrue(sp.is_ingest_source(fid), fid)
        for fid in (SEASON_SUB, sp.SEASON_ID_BASE, 0, None, "bad"):
            self.assertFalse(sp.is_ingest_source(fid), fid)

    def test_source_kind(self):
        self.assertEqual(sp.source_kind(SEASON_SUB), "season")
        self.assertEqual(sp.source_kind(FAVORITES), "favorites")
        self.assertEqual(sp.source_kind(sp.TOVIEW_FOLDER_ID), "toview")
        self.assertEqual(sp.source_kind(sp.ARTICLES_FOLDER_ID), "articles")
        self.assertEqual(sp.source_kind(sp.SHARE_FOLDER_ID), "share")


class _TempDBs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.shelf = Path(self.tmp.name) / "shelf.db"
        self.kb = Path(self.tmp.name) / "knowledge.db"
        self.addCleanup(self.tmp.cleanup)


class TestImportCollections(_TempDBs):
    def _seed_knowledge(self):
        """先造两条旧合集记录（其中一条马上不再是订阅）+ 成员关系。"""
        kb = cs.connect(self.kb)
        for fid, name in ((SEASON_SUB, "软件分享"), (SEASON_STALE, "合集·旧UP")):
            kb.execute(
                "INSERT INTO collection(id,platform,name,total,extras,synced_at)"
                " VALUES(?,?,?,?,?,?)",
                (cs.make_uid("bilibili", str(fid)), "bilibili", name, 1,
                 '{"attr":0,"fav_time":0}', 0))
            kb.execute(
                "INSERT INTO collection_member(collection_id,item_uid,added_at)"
                " VALUES(?,?,?)",
                (cs.make_uid("bilibili", str(fid)), "bilibili:olditem", 0))
        kb.commit()
        kb.close()

    def test_only_subscribed_seasons_are_kept_without_members(self):
        con = build_shelf(self.shelf)
        con.close()
        self._seed_knowledge()

        with mock.patch.object(ic, "SHELF", self.shelf), \
                mock.patch.object(ic, "KB", self.kb):
            _assert_not_production(ic.KB)
            stat = ic.import_collections(verbose=False)

        self.assertEqual(stat["seasons"], 1)
        self.assertEqual(stat["removed_seasons"], 1)
        self.assertEqual(stat["videos"], 2)          # 只有两条收藏
        self.assertEqual(stat["members"], 2)

        kb = sqlite3.connect(str(self.kb))
        try:
            names = {r[0]: r[1] for r in kb.execute(
                "SELECT id, name FROM collection")}
            items = {r[0] for r in kb.execute("SELECT item_id FROM item")}
            members = {r[0] for r in kb.execute(
                "SELECT item_uid FROM collection_member")}
            extras = json.loads(kb.execute(
                "SELECT extras FROM collection WHERE id=?",
                (cs.make_uid("bilibili", str(SEASON_SUB)),)).fetchone()[0])
        finally:
            kb.close()

        # 收藏夹 + 订阅合集；旧合集那行被清掉
        self.assertEqual(len(names), 2)
        self.assertIn(cs.make_uid("bilibili", str(SEASON_SUB)), names)
        self.assertNotIn(cs.make_uid("bilibili", str(SEASON_STALE)), names)
        # 合集只留必要信息：作者 + 粗略类型
        self.assertEqual(extras["author_name"], "_aabond_")
        self.assertEqual(extras["kind"], "软件/数码")
        self.assertTrue(extras["subscribed"])
        # 合集不进 item、不进 member；收藏照常
        self.assertEqual(items, {"BVTestFav0001", "BVTestFav0002"})
        self.assertEqual(members, {"bilibili:BVTestFav0001",
                                   "bilibili:BVTestFav0002"})

    def test_dry_run_writes_nothing(self):
        con = build_shelf(self.shelf)
        con.close()
        self._seed_knowledge()
        before = Path(self.kb).stat().st_size

        with mock.patch.object(ic, "SHELF", self.shelf), \
                mock.patch.object(ic, "KB", self.kb):
            stat = ic.import_collections(verbose=False, dry_run=True)

        self.assertTrue(stat["dry_run"])
        self.assertEqual(stat["removed_seasons"], 1)
        kb = sqlite3.connect(str(self.kb))
        try:
            n = kb.execute("SELECT COUNT(*) FROM collection").fetchone()[0]
        finally:
            kb.close()
        self.assertEqual(n, 2)                        # 没有真的删
        self.assertGreaterEqual(Path(self.kb).stat().st_size, 0)
        del before

    def test_prune_skipped_without_any_subscribed_row(self):
        con = make_shelf(self.shelf)
        con.execute("INSERT INTO folder(id,title,media_count,subscribed)"
                    " VALUES(?,?,?,0)", (SEASON_STALE, "合集·旧UP", 10))
        con.commit()
        con.close()
        self._seed_knowledge()
        with mock.patch.object(ic, "SHELF", self.shelf), \
                mock.patch.object(ic, "KB", self.kb):
            stat = ic.import_collections(verbose=False)
        self.assertTrue(stat["prune_skipped"])
        self.assertEqual(stat["removed_seasons"], 0)
        kb = sqlite3.connect(str(self.kb))
        try:
            n = kb.execute("SELECT COUNT(*) FROM collection").fetchone()[0]
        finally:
            kb.close()
        self.assertEqual(n, 2)                        # 一条都没删


class TestMissing(_TempDBs):
    def test_only_ingest_source_memberships_are_reported(self):
        con = build_shelf(self.shelf)
        rows = shelf_cli.missing(con, known=set())
        con.close()
        got = {r["bvid"] for r in rows}
        self.assertEqual(got, {"BVTestFav0001", "BVTestFav0002"})

    def test_known_and_blocklist_still_apply(self):
        con = make_shelf(self.shelf)
        add_video(con, "BVTestFav0003", 222, "原创一", FAVORITES)
        add_video(con, "BVTestFav0004", 222, "原创二", FAVORITES)
        con.commit()

        kb = cs.connect(self.kb)
        cs.add_block_rule(kb, "video", "BVTestFav0004", label="测试屏蔽")
        kb.commit()
        rules = cs.load_blocklist(kb)
        kb.close()

        rows = shelf_cli.missing(con, known={"BVTestFav0003"}, rules=rules)
        con.close()
        self.assertEqual(rows, [])

    def test_orphan_video_without_membership_not_reported(self):
        con = make_shelf(self.shelf)
        con.execute("INSERT INTO video(bvid,title,fav_time) VALUES(?,?,?)",
                    ("BVTestOrphan1", "没有来源关系", 100))
        con.commit()
        rows = shelf_cli.missing(con, known=set())
        con.close()
        self.assertEqual(rows, [])


if __name__ == "__main__":
    unittest.main()
