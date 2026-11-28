"""来源准入（合集不进库）的契约测试 —— 不联网、不碰生产库。

用户规则（2026-11-28）：搬运 UP 的整季合集不许整包进库；用户亲手收藏的
条目要继续保留。本文件守两件事：

  1. source_policy 能按 folder_id 正确区分「允许进库的来源」与「合集」；
  2. 两道下游闸都真的照它执行：
       import_collections  合集来源不写 knowledge.db
       shelf_cli.missing   合集来源不进「收藏新增」队列
"""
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

from bili_digest.ingest import import_collections as ic          # noqa: E402
from bili_digest.ingest import shelf_cli                        # noqa: E402
from bili_digest.ingest import source_policy as sp              # noqa: E402
from bili_digest.paths import DB as REAL_DB                     # noqa: E402
from bili_digest.schema import core_schema as cs                # noqa: E402


SHELF_SCHEMA = """
CREATE TABLE folder (
    id INTEGER PRIMARY KEY, title TEXT, media_count INTEGER, attr INTEGER,
    fav_time INTEGER, synced_at INTEGER);
CREATE TABLE video (
    bvid TEXT PRIMARY KEY, title TEXT, intro TEXT, upper_mid INTEGER,
    upper TEXT, fav_time INTEGER, pubtime INTEGER, duration INTEGER,
    play INTEGER, danmaku INTEGER, cover TEXT, attr INTEGER, type INTEGER,
    fetched_at INTEGER);
CREATE TABLE membership (
    folder_id INTEGER, bvid TEXT, fav_time INTEGER,
    PRIMARY KEY (folder_id, bvid));
"""

FAVORITES = 3177807922            # 默认收藏夹（正 id）
SEASON = -5499678                 # -(1000000 + 4499678)：某 UP 的合集


def _assert_not_production(path: str) -> None:
    from bili_digest.paths import SHELF_DB
    p = os.path.abspath(path)
    if p in (os.path.abspath(str(REAL_DB)), os.path.abspath(str(SHELF_DB))):
        raise AssertionError("测试试图使用生产库：%s" % p)


def make_shelf(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    con.executescript(SHELF_SCHEMA)
    return con


def add_video(con, bvid, folder_id, title=None):
    con.execute("INSERT INTO video(bvid,title,intro,upper_mid,upper,fav_time,duration)"
                " VALUES(?,?,?,?,?,?,?)",
                (bvid, title or bvid, "", 34842921, "搬运工", 100, 60))
    con.execute("INSERT INTO membership(folder_id,bvid,fav_time) VALUES(?,?,?)",
                (folder_id, bvid, 100))


class TestSourcePolicy(unittest.TestCase):
    def test_favorites_and_allowed_ids(self):
        self.assertTrue(sp.is_ingest_source(FAVORITES))
        self.assertTrue(sp.is_ingest_source(sp.TOVIEW_FOLDER_ID))
        self.assertTrue(sp.is_ingest_source(sp.ARTICLES_FOLDER_ID))
        self.assertTrue(sp.is_ingest_source(sp.SHARE_FOLDER_ID))
        self.assertFalse(sp.is_ingest_source(0))

    def test_seasons(self):
        self.assertTrue(sp.is_season_folder(SEASON))
        self.assertTrue(sp.is_season_folder(sp.SEASON_ID_BASE))
        self.assertTrue(sp.is_season_folder(-1000001))
        self.assertFalse(sp.is_season_folder(sp.TOVIEW_FOLDER_ID))
        self.assertFalse(sp.is_season_folder(FAVORITES))
        self.assertFalse(sp.is_ingest_source(SEASON))

    def test_kinds(self):
        self.assertEqual(sp.source_kind(FAVORITES), "favorites")
        self.assertEqual(sp.source_kind(SEASON), "season")
        self.assertEqual(sp.source_kind(sp.TOVIEW_FOLDER_ID), "toview")
        self.assertEqual(sp.source_kind(sp.ARTICLES_FOLDER_ID), "articles")
        self.assertEqual(sp.source_kind(sp.SHARE_FOLDER_ID), "share")
        self.assertEqual(sp.source_kind("nope"), "unknown")


class _TempDBs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.shelf = Path(self.tmp.name) / "shelf.db"
        self.kb = Path(self.tmp.name) / "knowledge.db"
        self.addCleanup(self.tmp.cleanup)

    def _shelf(self) -> sqlite3.Connection:
        return make_shelf(self.shelf)


class TestImportCollections(_TempDBs):
    def test_season_folders_and_members_are_skipped(self):
        # A 只在收藏夹 · B 只在合集 · C 同时挂收藏夹与合集（用户真收藏的那类）
        con = self._shelf()
        for fid, title in ((FAVORITES, "默认收藏夹"), (SEASON, "合集·Youtube 搬运")):
            con.execute("INSERT INTO folder(id,title,media_count,attr,fav_time,synced_at)"
                        " VALUES(?,?,?,?,?,?)", (fid, title, 2, 0, 0, 0))
        add_video(con, "BVfav0000001", FAVORITES)
        add_video(con, "BVsea0000002", SEASON)
        add_video(con, "BVboth000003", FAVORITES)
        con.execute("INSERT INTO membership(folder_id,bvid,fav_time) VALUES(?,?,?)",
                    (SEASON, "BVboth000003", 100))
        con.commit()
        con.close()

        with mock.patch.object(ic, "SHELF", self.shelf), \
                mock.patch.object(ic, "KB", self.kb):
            _assert_not_production(ic.KB)
            stat = ic.import_collections(verbose=False)

        self.assertEqual(stat["folders"], 1)
        self.assertEqual(stat["season_folders"], 1)
        self.assertEqual(stat["season_members"], 2)     # B 的合集关系 + C 的合集关系
        self.assertEqual(stat["members"], 2)            # A、C 的收藏夹关系

        kb = sqlite3.connect(self.kb)
        try:
            bvids = {r[0] for r in kb.execute("SELECT item_id FROM item")}
            names = {r[0] for r in kb.execute("SELECT name FROM collection")}
            n_mem = kb.execute("SELECT COUNT(*) FROM collection_member").fetchone()[0]
        finally:
            kb.close()

        self.assertIn("BVfav0000001", bvids)
        self.assertIn("BVboth000003", bvids)
        self.assertNotIn("BVsea0000002", bvids)         # 只在合集 → 不进库
        self.assertIn("默认收藏夹", names)
        self.assertNotIn("合集·Youtube 搬运", names)      # 合集不建 collection
        self.assertEqual(n_mem, 2)


class TestMissing(_TempDBs):
    def test_season_only_not_reported(self):
        con = self._shelf()
        add_video(con, "BVfav0000001", FAVORITES, title="我收藏的")
        add_video(con, "BVsea0000002", SEASON, title="合集整包")
        add_video(con, "BVboth000003", FAVORITES, title="收藏+合集")
        con.execute("INSERT INTO membership(folder_id,bvid,fav_time) VALUES(?,?,?)",
                    (SEASON, "BVboth000003", 100))
        con.commit()

        rows = shelf_cli.missing(con, known=set())
        con.close()

        got = {r["bvid"] for r in rows}
        self.assertEqual(got, {"BVfav0000001", "BVboth000003"})

    def test_known_and_blocklist_still_apply(self):
        con = self._shelf()
        add_video(con, "BVfav0000001", FAVORITES)
        add_video(con, "BVfav0000002", FAVORITES)
        con.commit()

        # blocklist 走真实 schema（knowledge.db 是另一个库，这里用临时库）
        kb = cs.connect(self.kb)
        cs.add_block_rule(kb, "video", "BVfav0000002", label="测试屏蔽")
        kb.commit()
        rules = cs.load_blocklist(kb)
        kb.close()

        rows = shelf_cli.missing(con, known={"BVfav0000001"}, rules=rules)
        con.close()
        self.assertEqual(rows, [])

    def test_orphan_video_without_membership_not_reported(self):
        con = self._shelf()
        con.execute("INSERT INTO video(bvid,title,fav_time) VALUES(?,?,?)",
                    ("BVorphan0001", "没有来源关系", 100))
        con.commit()
        rows = shelf_cli.missing(con, known=set())
        con.close()
        self.assertEqual(rows, [])


if __name__ == "__main__":
    unittest.main()
