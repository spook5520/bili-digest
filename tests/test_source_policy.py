"""来源准入（只切搬运 UP 的合集）的契约测试 —— 不联网、不碰生产库。

用户规则（2026-11-28）：
  「请制定这类搬运视频全部禁止收藏和进库的规则」→「只需要避免这类合集进库」
  →「合集不进库不进是哪些？你一刀切了吗」→「只切搬运，你找出具体的合集给我」

所以本文件守三件事：
  1. 搬运判据（标题「| 原频道名」占比）能分开搬运号与原创/音乐号；
  2. 只挡搬运 UP 的合集：搬运合集不写 knowledge.db，其他合集照常；
  3. 用户亲手收藏的条目不受作者影响，照常进库/进队列。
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

FAVORITES = 3177807922
SEASON_MIRROR = -5499678
SEASON_NORMAL = -2633674
MIRROR_UP = "111"
NORMAL_UP = "222"


def _assert_not_production(path: str) -> None:
    from bili_digest.paths import SHELF_DB
    p = os.path.abspath(path)
    if p in (os.path.abspath(str(REAL_DB)), os.path.abspath(str(SHELF_DB))):
        raise AssertionError("测试试图使用生产库：%s" % p)


def make_shelf(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(path))
    con.executescript(SHELF_SCHEMA)
    return con


def add_video(con, bvid, mid, title, folder_id=None, fav_time=100):
    con.execute("INSERT INTO video(bvid,title,intro,upper_mid,upper,fav_time,duration)"
                " VALUES(?,?,?,?,?,?,?)",
                (bvid, title, "", mid, "搬运工" if mid == MIRROR_UP else "原创UP", fav_time, 60))
    if folder_id is not None:
        con.execute("INSERT INTO membership(folder_id,bvid,fav_time) VALUES(?,?,?)",
                    (folder_id, bvid, fav_time))


def build_two_up_shelf(path: Path) -> sqlite3.Connection:
    """搬运 UP 的合集 + 原创 UP 的合集 + 各一条收藏，覆盖四种组合。"""
    con = make_shelf(path)
    con.execute("INSERT INTO folder(id,title,media_count,attr,fav_time,synced_at)"
                " VALUES(?,?,?,?,?,?)", (FAVORITES, "默认收藏夹", 2, 0, 0, 0))
    con.execute("INSERT INTO folder(id,title,media_count,attr,fav_time,synced_at)"
                " VALUES(?,?,?,?,?,?)", (SEASON_MIRROR, "合集·Tsoding", 8, 0, 0, 0))
    con.execute("INSERT INTO folder(id,title,media_count,attr,fav_time,synced_at)"
                " VALUES(?,?,?,?,?,?)", (SEASON_NORMAL, "合集·我的世界", 1, 0, 0, 0))
    # 搬运 UP：8 条合集视频，标题都是「| 原频道」
    for i in range(8):
        add_video(con, "BVmirror%07d" % i, MIRROR_UP,
                  "搬运内容 %d | Tsoding Daily" % i, SEASON_MIRROR)
    # 用户收藏的搬运 UP 条目（同时也在合集里）
    add_video(con, "BVfavMirror01", MIRROR_UP, "我收藏的搬运 | Bog", FAVORITES)
    con.execute("INSERT INTO membership(folder_id,bvid,fav_time) VALUES(?,?,?)",
                (SEASON_MIRROR, "BVfavMirror01", 100))
    # 原创 UP：合集 + 收藏
    add_video(con, "BVnormalSeason1", NORMAL_UP, "我的世界 生存试玩", SEASON_NORMAL)
    add_video(con, "BVfavNormal01", NORMAL_UP, "原创音乐合集", FAVORITES)
    con.commit()
    return con


class TestSourcePolicy(unittest.TestCase):
    def test_folder_ids(self):
        self.assertTrue(sp.is_season_folder(SEASON_MIRROR))
        self.assertTrue(sp.is_season_folder(sp.SEASON_ID_BASE))
        self.assertFalse(sp.is_season_folder(sp.TOVIEW_FOLDER_ID))
        self.assertTrue(sp.is_ingest_source(FAVORITES))
        self.assertTrue(sp.is_ingest_source(sp.TOVIEW_FOLDER_ID))
        self.assertFalse(sp.is_ingest_source(SEASON_MIRROR))
        self.assertFalse(sp.is_ingest_source(0))

    def test_mirror_title(self):
        self.assertTrue(sp.looks_mirror_title("Windows 软件冰山图 | Bog"))
        self.assertTrue(sp.looks_mirror_title(
            "可汗类UP主的问题: Johnny Harris 如何改写历史 | The Present Past"))
        # 正常中文副标题 / 音乐标题不该命中
        self.assertFalse(sp.looks_mirror_title("「梦龙乐队」Wrecked - Imagine Dragons"))
        self.assertFalse(sp.looks_mirror_title("教程 | 入门"))
        self.assertFalse(sp.looks_mirror_title("合集 | 第 3 集"))
        self.assertFalse(sp.looks_mirror_title(""))
        self.assertFalse(sp.looks_mirror_title(None))

    def test_is_mirror_up(self):
        mirror = ["x | Channel %d" % i for i in range(6)] + ["纯中文"] * 4
        self.assertTrue(sp.is_mirror_up(mirror))          # 60%, n=10
        self.assertFalse(sp.is_mirror_up(["纯中文"] * 10))
        self.assertFalse(sp.is_mirror_up(mirror[:5]))     # 样本不足 8

    def test_mirror_ups_from_shelf(self):
        with tempfile.TemporaryDirectory() as d:
            con = build_two_up_shelf(Path(d) / "shelf.db")
            try:
                ups = sp.mirror_ups(con)
            finally:
                con.close()
        self.assertIn(MIRROR_UP, ups)
        self.assertNotIn(NORMAL_UP, ups)


class _TempDBs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.shelf = Path(self.tmp.name) / "shelf.db"
        self.kb = Path(self.tmp.name) / "knowledge.db"
        self.addCleanup(self.tmp.cleanup)


class TestImportCollections(_TempDBs):
    def test_only_mirror_up_seasons_are_skipped(self):
        con = build_two_up_shelf(self.shelf)
        con.close()

        with mock.patch.object(ic, "SHELF", self.shelf), \
                mock.patch.object(ic, "KB", self.kb):
            _assert_not_production(ic.KB)
            stat = ic.import_collections(verbose=False)

        # 只跳过搬运 UP 的 1 个合集（9 条关系：8 条视频 + 1 条收藏双挂）
        self.assertEqual(stat["mirror_seasons"], 1)
        self.assertEqual(stat["mirror_members"], 9)
        self.assertEqual(stat["folders"], 2)       # 默认收藏夹 + 原创合集

        kb = sqlite3.connect(str(self.kb))
        try:
            bvids = {r[0] for r in kb.execute("SELECT item_id FROM item")}
            names = {r[0] for r in kb.execute("SELECT name FROM collection")}
            n_mem = kb.execute("SELECT COUNT(*) FROM collection_member").fetchone()[0]
        finally:
            kb.close()

        # 原创合集照常导入
        self.assertIn("BVnormalSeason1", bvids)
        self.assertIn("合集·我的世界", names)
        # 搬运合集不建 collection、只在合集里的视频不建 item
        self.assertNotIn("合集·Tsoding", names)
        self.assertNotIn("BVmirror0000000", bvids)
        # 用户真收藏的搬运条目：即使也挂在搬运合集下，仍按收藏导入
        self.assertIn("BVfavMirror01", bvids)
        self.assertIn("BVfavNormal01", bvids)
        self.assertEqual(n_mem, 3)


class TestMissing(_TempDBs):
    def test_only_mirror_up_season_only_are_excluded(self):
        con = build_two_up_shelf(self.shelf)
        rows = shelf_cli.missing(con, known=set())
        con.close()
        got = {r["bvid"] for r in rows}
        # 收藏照常；原创 UP 的合集照常；搬运 UP 只在合集里的 8 条被挡
        self.assertEqual(got, {"BVfavMirror01", "BVfavNormal01", "BVnormalSeason1"})
        self.assertFalse(any(b.startswith("BVmirror") for b in got))

    def test_known_and_blocklist_still_apply(self):
        con = make_shelf(self.shelf)
        add_video(con, "BVfav0000001", NORMAL_UP, "原创一", FAVORITES)
        add_video(con, "BVfav0000002", NORMAL_UP, "原创二", FAVORITES)
        con.commit()

        kb = cs.connect(self.kb)
        cs.add_block_rule(kb, "video", "BVfav0000002", label="测试屏蔽")
        kb.commit()
        rules = cs.load_blocklist(kb)
        kb.close()

        rows = shelf_cli.missing(con, known={"BVfav0000001"}, rules=rules)
        con.close()
        self.assertEqual(rows, [])

    def test_orphan_video_without_membership_not_reported(self):
        con = make_shelf(self.shelf)
        con.execute("INSERT INTO video(bvid,title,fav_time) VALUES(?,?,?)",
                    ("BVorphan0001", "没有来源关系", 100))
        con.commit()
        rows = shelf_cli.missing(con, known=set())
        con.close()
        self.assertEqual(rows, [])


if __name__ == "__main__":
    unittest.main()
