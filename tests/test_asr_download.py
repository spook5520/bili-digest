"""下载路径解析：多分P 与真实落盘名 —— 不联网。

这两条都是实测踩到的，不是设想：
· 多分P 返回 playlist，对 playlist 调 prepare_filename 得到 ...NA.m4a，随后被报成
  「文件不存在」——而 yt-dlp 其实已经把第一P 下好了。
· prepare_filename 是模板推算名，--format 选择会让它和真正落盘的名字不一致。
"""
import unittest
from pathlib import Path

from bili_digest.ingest.asr import _downloaded_path


class FakeYdl:
    def prepare_filename(self, info):
        return str(Path("fallback") / (str(info.get("id") or "NA") + ".m4a"))


class TestDownloadedPath(unittest.TestCase):
    def test_prefers_requested_downloads_over_template(self):
        info = {"id": "BV1x", "requested_downloads": [{"filepath": "D:/a/BV1x_p1.m4a"}]}
        self.assertEqual(_downloaded_path(FakeYdl(), info), Path("D:/a/BV1x_p1.m4a"))

    def test_playlist_takes_the_first_part(self):
        info = {"id": "BV1x", "entries": [
            None,
            {"id": "BV1x_p1", "requested_downloads": [{"filepath": "D:/a/BV1x_p1.m4a"}]},
            {"id": "BV1x_p2", "requested_downloads": [{"filepath": "D:/a/BV1x_p2.m4a"}]},
        ]}
        # 第一项是 None，不能因此认为「没有分P」
        self.assertEqual(_downloaded_path(FakeYdl(), info), Path("D:/a/BV1x_p1.m4a"))

    def test_playlist_without_usable_entry_refuses(self):
        with self.assertRaises(RuntimeError) as ctx:
            _downloaded_path(FakeYdl(), {"entries": [None, None]})
        self.assertIn("没有可用分P", str(ctx.exception))

    def test_falls_back_to_template_when_ytdlp_records_nothing(self):
        self.assertEqual(_downloaded_path(FakeYdl(), {"id": "BV1x"}),
                         Path("fallback") / "BV1x.m4a")


if __name__ == '__main__':
    unittest.main()
