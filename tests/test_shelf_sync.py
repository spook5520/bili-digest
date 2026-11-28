"""shelf_cli --sync 的行为契约：合集不再自动同步。

用户 2026-11-28 的原话：「合集同步是什么，解释一下」→「不能这样」。
自动同步按「库里出现最多的 30 个 UP」拉了他们全部合集，那是 UP 的整季包，
不是用户的订阅/收藏。本文件守住这条：--sync 只同步收藏夹/稍后再看/专栏，
不再调用 sync_seasons；合集只留显式入口（bili_shelf.py seasons --up）。
"""
import contextlib
import io
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bili_digest import paths as paths_mod                 # noqa: E402
from bili_digest.ingest import bili_shelf as bs            # noqa: E402
from bili_digest.ingest import shelf_cli                   # noqa: E402


def _fake_connect():
    """shelf_cli 会开两次连接；每次给一个结构够用的内存库。

    塞一条 upper_mid，让「按 UP 取前 N 个」的分支真的走到 ——
    否则 sync_up_articles 不会被调用，测试就守不住「只拿掉合集」这件事。
    """
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE video (bvid TEXT, title TEXT, upper TEXT, pubtime INT,"
                " duration INT, fav_time INT, upper_mid INT)")
    con.execute("CREATE TABLE membership (folder_id INT, bvid TEXT)")
    con.execute("CREATE TABLE folder (id INT, title TEXT)")
    con.execute("INSERT INTO video(bvid,title,upper_mid,fav_time) VALUES('BVx','t',111,0)")
    return con


class TestSyncDoesNotPullSeasons(unittest.TestCase):
    def test_sync_does_not_call_sync_seasons(self):
        calls = []
        art = mock.patch.object(bs, "sync_up_articles")
        tov = mock.patch.object(bs, "sync_toview")
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(bs, "load_credential", return_value={}), \
                mock.patch.object(bs, "do_folders"), \
                mock.patch.object(bs, "do_sync"), \
                mock.patch.object(bs, "connect", side_effect=_fake_connect), \
                mock.patch.object(bs, "Throttle"), \
                tov as tov_m, art as art_m, \
                mock.patch.object(bs, "sync_seasons",
                                  side_effect=lambda *a, **k: calls.append(a)), \
                mock.patch.object(shelf_cli, "_kb_ids", return_value=set()), \
                mock.patch.object(paths_mod, "HERE", Path(td)):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = shelf_cli.cmd_new(SimpleNamespace(sync=True, limit=0, triage=False))

        self.assertEqual(rc, 0)
        self.assertEqual(calls, [], "自动同步不应再调用 sync_seasons（合集只走显式入口）")
        # 其余来源仍在同步：这次改动只拿掉合集，不误伤别的源
        art_m.assert_called_once()
        tov_m.assert_called_once()


if __name__ == "__main__":
    unittest.main()
