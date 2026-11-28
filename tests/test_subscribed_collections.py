"""订阅合集的契约测试 —— 不联网、不碰生产库。

用户规则（2026-11-28）：
  「全部合集只保留我自己订阅的合集」
  「不完全提炼合集所有视频，只看订阅合集有无更新提醒我即可」
  「合集只保留必要信息比如所属作者和合集大概是什么类型」

本文件守四件事：
  1. 订阅列表的来源过滤（type=21 且 fid=0）与分页；
  2. 合集只写 folder 一行：不写 video、不写 membership；
  3. 更新判据是接口 mtime：首次不报，变新才报，报告后清标记；
  4. 不再是订阅的合集行会被清理。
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

from bili_digest.ingest import bili_shelf as bs                  # noqa: E402
from bili_digest.ingest import source_policy as sp              # noqa: E402
from bili_digest.ingest import subscriptions as subs            # noqa: E402
from bili_digest.paths import DB as REAL_DB, SHELF_DB as REAL_SHELF  # noqa: E402


def _assert_not_production(path: str) -> None:
    p = os.path.abspath(path)
    if p in (os.path.abspath(str(REAL_DB)), os.path.abspath(str(REAL_SHELF))):
        raise AssertionError("测试试图使用生产库：%s" % p)


def _shelf(path: Path) -> sqlite3.Connection:
    _assert_not_production(str(path))
    con = sqlite3.connect(str(path))
    bs.ensure_schema(con)
    return con


def _raw(season_id, title="合集·测试", upper="测试UP", upper_mid=1000,
         count=3, mtime=1000, fid=0, kind=21):
    """接口原样（collected/list 的一项）。"""
    return {"id": season_id, "fid": fid, "type": kind, "title": title,
            "intro": "", "upper": {"mid": upper_mid, "name": upper},
            "media_count": count, "mtime": mtime}


def _item(season_id, title="软件分享", upper="测试UP", upper_mid=1000,
          count=3, mtime=1000):
    """list_subscribed_seasons 归一化后的形状。"""
    return {"season_id": season_id, "title": title, "intro": "",
            "upper_mid": upper_mid, "upper_name": upper,
            "media_count": count, "mtime": mtime}


class TestSeasonSubscriptionFilter(unittest.TestCase):
    def test_only_season_type_with_zero_fid(self):
        self.assertTrue(subs._is_season_subscription(_raw(1)))
        # 收藏的收藏夹：type=11、fid 是它自己的 id
        self.assertFalse(subs._is_season_subscription(
            _raw(2, fid=24003668, kind=11)))
        # 合集的 fid 一定为 0；非 0 就不算订阅合集
        self.assertFalse(subs._is_season_subscription(_raw(3, fid=99)))
        self.assertFalse(subs._is_season_subscription({"id": 4}))
        self.assertFalse(subs._is_season_subscription({}))

    def test_pagination_stops_on_has_more_false(self):
        pages = [
            {"code": 0, "data": {"has_more": True, "list": [
                _raw(11), _raw(12, fid=24003668, kind=11)]}},
            {"code": 0, "data": {"has_more": False, "list": [_raw(13)]}},
        ]
        calls = []

        def fake(url, cred, **kw):
            calls.append(url)
            return pages[len(calls) - 1]

        with mock.patch.object(subs.bs, "request_json", side_effect=fake):
            got = subs.list_subscribed_seasons({"dedeuserid": "42"})
        self.assertEqual([g["season_id"] for g in got], [11, 13])
        self.assertEqual(len(calls), 2)
        self.assertIn("up_mid=42", calls[0])
        self.assertIn("pn=1", calls[0])
        self.assertIn("pn=2", calls[1])

    def test_missing_dedeuserid_refuses(self):
        with self.assertRaises(SystemExit):
            subs.list_subscribed_seasons({})

    def test_rough_kind(self):
        self.assertEqual(subs.rough_kind("硬核AI"), "AI")
        self.assertEqual(subs.rough_kind("从0开始的C++算法课"), "编程")
        self.assertEqual(subs.rough_kind("显卡实验"), "电子/硬件")
        self.assertEqual(subs.rough_kind("openwifi、Wi-Fi、雷达、通信"), "网络/安全")
        self.assertEqual(subs.rough_kind("我的世界 生存试玩"), "游戏")
        self.assertEqual(subs.rough_kind("软件分享"), "软件/数码")
        self.assertEqual(subs.rough_kind("北洋时代·军阀混战"), "历史/人文")
        self.assertEqual(subs.rough_kind(""), "其他")
        self.assertEqual(subs.rough_kind("完全无关的标题"), "其他")


class _TempShelf(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "shelf.db"
        self.addCleanup(self.tmp.cleanup)

    def test_sync_writes_one_row_and_no_videos(self):
        con = _shelf(self.path)
        with mock.patch.object(subs, "list_subscribed_seasons",
                               return_value=[_item(111, title="软件分享")]):
            stat = subs.sync_subscribed_seasons({}, con, now=5000)
        rows = con.execute("SELECT id,title,upper_name,kind,subscribed "
                           "FROM folder").fetchall()
        con.close()
        self.assertEqual(stat["subscribed"], 1)
        self.assertEqual(stat["new"], 1)
        self.assertEqual(stat["updated"], [])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], sp.seasons_folder_id(111))
        self.assertEqual(rows[0][2], "测试UP")
        self.assertEqual(rows[0][3], "软件/数码")
        self.assertEqual(rows[0][4], 1)

    def test_update_detected_by_mtime_and_cleared_after_report(self):
        con = _shelf(self.path)
        with mock.patch.object(subs, "list_subscribed_seasons",
                               return_value=[_item(111, count=3, mtime=1000)]):
            subs.sync_subscribed_seasons({}, con, now=5000)
        self.assertEqual(subs.pending_updates(con), [])

        # 条数+1、mtime 变新 → 一条更新，added=1
        with mock.patch.object(subs, "list_subscribed_seasons",
                               return_value=[_item(111, count=4, mtime=2000)]):
            stat = subs.sync_subscribed_seasons({}, con, now=6000)
        self.assertEqual(len(stat["updated"]), 1)
        self.assertEqual(stat["updated"][0]["added"], 1)
        pending = subs.pending_updates(con)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["added"], 1)
        self.assertEqual(pending[0]["kind"], "软件/数码")

        # 再同步一次（mtime 没再变）不重复报；报告后才清
        with mock.patch.object(subs, "list_subscribed_seasons",
                               return_value=[_item(111, count=4, mtime=2000)]):
            subs.sync_subscribed_seasons({}, con, now=7000)
        self.assertEqual(len(subs.pending_updates(con)), 1)

        n = subs.clear_updates(con)
        self.assertEqual(n, 1)
        self.assertEqual(subs.pending_updates(con), [])
        con.close()

    def test_two_updates_before_report_accumulate(self):
        con = _shelf(self.path)
        with mock.patch.object(subs, "list_subscribed_seasons",
                               return_value=[_item(111, count=3, mtime=1000)]):
            subs.sync_subscribed_seasons({}, con, now=5000)
        for count, mtime, now in ((4, 2000, 6000), (6, 3000, 7000)):
            with mock.patch.object(subs, "list_subscribed_seasons",
                                   return_value=[_item(111, count=count,
                                                       mtime=mtime)]):
                subs.sync_subscribed_seasons({}, con, now=now)
        pending = subs.pending_updates(con)
        self.assertEqual(len(pending), 1)
        # 基底保留第一次发现更新时的 3 条 → 累计新增 3，而不是只算最近一次
        self.assertEqual(pending[0]["added"], 3)
        con.close()

    def test_dead_collection_marked_and_not_reported(self):
        con = _shelf(self.path)
        dead = _item(222, title="该合集已失效", upper="", count=0, mtime=0)
        with mock.patch.object(subs, "list_subscribed_seasons",
                               return_value=[dead]):
            stat = subs.sync_subscribed_seasons({}, con, now=5000)
        self.assertEqual(stat["dead"], 1)
        kind = con.execute("SELECT kind FROM folder").fetchone()[0]
        con.close()
        self.assertEqual(kind, "已失效")

    def test_no_longer_subscribed_rows_are_pruned(self):
        con = _shelf(self.path)
        stale = sp.seasons_folder_id(999)
        con.execute("INSERT INTO folder(id,title,media_count) VALUES(?,?,?)",
                    (stale, "合集·旧", 10))
        con.execute("INSERT INTO membership(folder_id,bvid,fav_time) VALUES(?,?,?)",
                    (stale, "BVTestSeason01", 100))
        con.commit()
        with mock.patch.object(subs, "list_subscribed_seasons",
                               return_value=[_item(111)]):
            stat = subs.sync_subscribed_seasons({"dedeuserid": "42"}, con,
                                                now=5000)
        ids = {r[0] for r in con.execute("SELECT id FROM folder")}
        mem = con.execute("SELECT COUNT(*) FROM membership").fetchone()[0]
        con.close()
        self.assertEqual(stat["removed"], 1)
        self.assertNotIn(stale, ids)
        self.assertEqual(mem, 0)

    def test_other_accounts_rows_are_not_pruned(self):
        """订阅关系是账号私有的：换账号同步不该删掉别的账号的订阅。"""
        con = _shelf(self.path)
        other = sp.seasons_folder_id(888)
        con.execute(
            "INSERT INTO folder(id,title,media_count,subscribed,sub_account)"
            " VALUES(?,?,1,1,?)", (other, "合集·别人的", "777"))
        con.commit()
        with mock.patch.object(subs, "list_subscribed_seasons",
                               return_value=[_item(111)]):
            stat = subs.sync_subscribed_seasons({"dedeuserid": "42"}, con,
                                                now=5000)
        ids = {r[0] for r in con.execute("SELECT id FROM folder")}
        con.close()
        self.assertEqual(stat["removed"], 0)
        self.assertIn(other, ids)
        self.assertIn(sp.seasons_folder_id(111), ids)


class TestSubscriptionCredential(unittest.TestCase):
    def test_env_file_is_used_when_configured(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / ".env.account"
            p.write_text("KB_BILI_SESSDATA=abc\nKB_BILI_JCT=jct\n"
                         "KB_BILI_DEDEUSERID=42\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"KB_BILI_SUB_ENV": str(p)}):
                creds = subs.load_subscription_credentials()
        self.assertEqual(creds, [{"sessdata": "abc", "bili_jct": "jct",
                                  "dedeuserid": "42"}])

    def test_multiple_accounts_and_dedupe(self):
        with tempfile.TemporaryDirectory() as d:
            a = Path(d) / ".env.a"
            b = Path(d) / ".env.b"
            a.write_text("KB_BILI_SESSDATA=x\nKB_BILI_DEDEUSERID=1\n",
                         encoding="utf-8")
            b.write_text("KB_BILI_SESSDATA=y\nKB_BILI_DEDEUSERID=2\n",
                         encoding="utf-8")
            raw = ";".join([str(a), str(b), str(a)])
            with mock.patch.dict(os.environ, {"KB_BILI_SUB_ENV": raw}):
                creds = subs.load_subscription_credentials()
        self.assertEqual([c["dedeuserid"] for c in creds], ["1", "2"])

    def test_missing_env_file_refuses(self):
        with mock.patch.dict(os.environ,
                             {"KB_BILI_SUB_ENV": "Z:/no/such/.env"}):
            with self.assertRaises(SystemExit):
                subs.load_subscription_credentials()

    def test_falls_back_to_default_credential(self):
        # 不设 SUB_ENV，且不要读到本机 .env 里真实的 KB_BILI_SUB_ENV
        with mock.patch.dict(os.environ, {"KB_BILI_SUB_ENV": ""}), \
                mock.patch("bili_digest.ingest.fetcher._env_file_value",
                           return_value=None), \
                mock.patch.object(subs.bs, "load_credential",
                                  return_value={"sessdata": "x"}) as m:
            creds = subs.load_subscription_credentials()
        self.assertEqual(creds, [{"sessdata": "x"}])
        self.assertTrue(m.called)


class TestMultiAccountSync(unittest.TestCase):
    def test_union_of_two_accounts(self):
        with tempfile.TemporaryDirectory() as d:
            con = _shelf(Path(d) / "shelf.db")
            per_account = {"1": [_item(11)], "2": [_item(12), _item(13)]}

            def fake_list(cred, throttle=None, max_pages=0):
                return per_account[cred["dedeuserid"]]

            with mock.patch.object(subs, "load_subscription_credentials",
                                   return_value=[{"dedeuserid": "1"},
                                                 {"dedeuserid": "2"}]), \
                    mock.patch.object(subs, "list_subscribed_seasons",
                                      side_effect=fake_list):
                stat = subs.sync_subscribed_accounts(con, now=5000)
            rows = {r[0]: r[1] for r in con.execute(
                "SELECT id, sub_account FROM folder")}
            info = subs.summary(con)
            con.close()
        self.assertEqual(stat["subscribed"], 3)
        self.assertEqual(len(stat["accounts"]), 2)
        self.assertEqual(info["accounts"], {"1": 1, "2": 2})
        self.assertEqual(rows[sp.seasons_folder_id(13)], "2")


class TestSummary(unittest.TestCase):
    def test_summary_counts_by_kind(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "shelf.db"
            con = _shelf(path)
            for sid, title in ((11, "软件分享"), (12, "硬核AI"), (13, "软件工具")):
                con.execute(
                    "INSERT INTO folder(id,title,media_count,subscribed,kind)"
                    " VALUES(?,?,?,1,?)",
                    (sp.seasons_folder_id(sid), title, 1,
                     subs.rough_kind(title)))
            con.commit()
            info = subs.summary(con)
            con.close()
        self.assertEqual(info["subscribed"], 3)
        self.assertEqual(info["kinds"].get("软件/数码"), 2)
        self.assertEqual(info["kinds"].get("AI"), 1)
        self.assertEqual(info["accounts"], {"?": 3})


if __name__ == "__main__":
    unittest.main()
