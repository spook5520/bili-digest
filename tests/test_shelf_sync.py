"""自动同步的接线测试 —— 不联网、不碰生产库。

用户规则（2026-11-28）：合集只同步「我订阅的合集」，只做更新提醒。
所以 shelf_cli 的 --sync 必须：
  · 不再调用按 UP 全量拉合集的 sync_seasons（该函数已删除）；
  · 调用 subscriptions.sync_subscribed_seasons，并且只写 shelf.db。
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

from bili_digest.ingest import bili_shelf as bs                   # noqa: E402
from bili_digest.ingest import shelf_cli                          # noqa: E402
from bili_digest.ingest import subscriptions as subs              # noqa: E402


class TestAutoSyncWiring(unittest.TestCase):
    def test_sync_includes_subscriptions_and_no_up_seasons(self):
        with tempfile.TemporaryDirectory() as d:
            con = sqlite3.connect(str(Path(d) / "shelf.db"))
            bs.ensure_schema(con)
            calls = []

            def fake_subs_sync(conn, throttle=None):
                calls.append(conn)
                return {"accounts": [{"account": "42", "subscribed": 3}],
                        "subscribed": 3, "new": 1, "removed": 0, "dead": 0,
                        "members_cleared": 0, "updated": []}

            stat: dict = {}
            with mock.patch.object(bs, "do_folders"), \
                    mock.patch.object(bs, "do_sync"), \
                    mock.patch.object(bs, "connect", return_value=con), \
                    mock.patch.object(bs, "sync_toview"), \
                    mock.patch.object(bs, "sync_up_articles"), \
                    mock.patch.object(subs, "sync_subscribed_accounts",
                                      side_effect=fake_subs_sync):
                paused = shelf_cli._sync_all({"dedeuserid": "99"}, stat)

            self.assertEqual(paused, "")
            self.assertEqual(len(calls), 1)
            self.assertEqual(stat["subscribed"], 3)
            self.assertEqual(stat["new"], 1)
            self.assertEqual(stat["accounts"][0]["account"], "42")
            # 按 UP 全量拉合集的入口已不存在：它正是「替用户收他没选过的内容」
            self.assertFalse(hasattr(bs, "sync_seasons"))
            con.close()


if __name__ == "__main__":
    unittest.main()
