"""抖音适配器的契约测试 —— 不联网，不碰浏览器。

抖音的采集在外部工具里（真实 Chrome + a_bogus 签名），本适配器只解析它们产出的
JSONL。所以这里守的是 JSONL 契约本身：字段缺了怎么办、块怎么映射、权重取哪个字段。
"""
import json
import tempfile
import unittest
from pathlib import Path

from bili_digest.adapters.adapters import DouyinAdapter


def write_jsonl(records):
    fd = tempfile.NamedTemporaryFile('w', suffix='.jsonl', delete=False, encoding='utf-8')
    for r in records:
        fd.write(json.dumps(r, ensure_ascii=False) + '\n')
    fd.close()
    return Path(fd.name)


class TestDouyinLoad(unittest.TestCase):
    def test_missing_file_refuses(self):
        with self.assertRaises(RuntimeError) as ctx:
            DouyinAdapter({'input': 'C:/no/such/file.jsonl'})
        self.assertIn('不存在', str(ctx.exception))

    def test_line_without_aweme_id_refuses(self):
        p = write_jsonl([{'desc': '没有 id'}])
        try:
            with self.assertRaises(RuntimeError) as ctx:
                DouyinAdapter({'input': str(p)})
            self.assertIn('缺 aweme_id', str(ctx.exception))
        finally:
            p.unlink()

    def test_no_input_then_fetch_refuses(self):
        a = DouyinAdapter()
        with self.assertRaises(RuntimeError) as ctx:
            a.fetch_item('anything')
        self.assertIn('没有数据', str(ctx.exception))

    def test_unknown_id_names_how_many_it_has(self):
        p = write_jsonl([{'aweme_id': 'a1'}])
        try:
            a = DouyinAdapter({'input': str(p)})
            with self.assertRaises(KeyError):
                a.fetch_item('nope')
        finally:
            p.unlink()


class TestDouyinBlocks(unittest.TestCase):
    """三种 kind 的映射 —— 抖音没有弹幕，所以永远不会有 danmaku。"""

    def setUp(self):
        self.p = write_jsonl([{
            'aweme_id': 'a1', 'desc': '描述文本',
            'author': {'uid': 'u1', 'nickname': '作者'},
            'create_time': 1795866000, 'duration': 725000,
            'statistics': {'play_count': 15200, 'digg_count': 830},
            'transcript': '转写文本',
            'comments': [{'text': '评论一', 'user': '甲', 'digg_count': 12},
                         {'text': '', 'user': '乙'}],
        }])
        self.a = DouyinAdapter({'input': str(self.p)})

    def tearDown(self):
        self.p.unlink()

    def test_item_fields(self):
        it = self.a.fetch_item('a1')
        self.assertEqual(it['uid'], 'douyin:a1')
        self.assertEqual(it['duration_sec'], 725)     # 毫秒 → 秒
        self.assertEqual(it['author_name'], '作者')
        self.assertEqual(it['published_at'], 1795866000)

    def test_blocks_kinds_and_weights(self):
        b = self.a.fetch_blocks('a1')
        self.assertEqual([x['kind'] for x in b], ['meta', 'subtitle', 'comment'])
        self.assertEqual(b[0]['weight'], 15200)       # meta 用播放量
        self.assertEqual(b[2]['weight'], 12)          # comment 用点赞
        self.assertNotIn('danmaku', [x['kind'] for x in b])

    def test_empty_comment_text_is_skipped(self):
        # 评论字段存在但正文为空时不该产出一个空块。
        self.assertEqual(len(self.a.fetch_blocks('a1')), 3)

    def test_desc_absent_still_yields_a_title(self):
        p = write_jsonl([{'aweme_id': 'a2'}])
        try:
            it = DouyinAdapter({'input': str(p)}).fetch_item('a2')
            self.assertIn('a2', it['title'])
        finally:
            p.unlink()


class TestDouyinBoundary(unittest.TestCase):
    """采集不属于适配器 —— 这些方法必须拒绝，且说明去哪做。"""

    def setUp(self):
        self.a = DouyinAdapter()

    def test_marked_implemented(self):
        self.assertTrue(DouyinAdapter.implemented)

    def test_crawling_methods_refuse(self):
        for call in (lambda: self.a.search('x'), lambda: self.a.list_collections(),
                     lambda: self.a.fetch_collection('c1'),
                     lambda: self.a.list_followings(), lambda: self.a.list_uploads('u1')):
            with self.assertRaises(NotImplementedError):
                call()


class TestDouyinMarkdownDir(unittest.TestCase):
    """采集器产出的 Markdown 目录 —— 现成输入，不必中间再转一道 JSONL。"""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        (self.dir / "collection-111.md").write_text(
            '---\n'
            'aweme_id: "111"\n'
            'title: "标题一"\n'
            'author: "某作者"\n'
            'source_url: "https://www.douyin.com/video/111"\n'
            'observed_at: "2026-11-28T12:45:41+00:00"\n'
            'tags: []\n'
            'source: "collection"\n'
            'transcript_status: "not_requested"\n'
            '---\n\n'
            '# 标题一\n\n## 原始材料\n\n### 原始描述\n\n标题一\n\n'
            '## Source\n\nhttps://www.douyin.com/video/111\n',
            encoding="utf-8")
        (self.dir / "collection-222.md").write_text(
            '---\n'
            'aweme_id: "222"\n'
            'title: "标题二"\n'
            'author: "另一作者"\n'
            'source_url: "https://www.douyin.com/video/222"\n'
            '---\n\n'
            '# 标题二\n\n## 原始材料\n\n### 原始描述\n\n'
            '这是一段比标题长得多的正文，讲了华容道的状态空间图。\n',
            encoding="utf-8")
        (self.dir / "broken.md").write_text("没有 frontmatter", encoding="utf-8")
        self.a = DouyinAdapter({"input": str(self.dir)})

    def tearDown(self):
        for f in self.dir.iterdir():
            f.unlink()
        self.dir.rmdir()

    def test_reads_both_notes_and_skips_broken(self):
        self.assertEqual(len(self.a._by_id), 2)
        self.assertEqual(self.a._md_skipped, 1)

    def test_frontmatter_quotes_are_stripped(self):
        it = self.a.fetch_item("111")
        self.assertEqual(it["title"], "标题一")          # 不是 '"标题一"'
        self.assertEqual(it["author_name"], "某作者")
        self.assertEqual(it["url"], "https://www.douyin.com/video/111")

    def test_body_repeated_from_title_yields_only_meta(self):
        # 正文与标题重复时不再单列 body，否则同一句话进两次检索。
        kinds = [b["kind"] for b in self.a.fetch_blocks("111")]
        self.assertEqual(kinds, ["meta"])

    def test_real_body_becomes_a_body_block(self):
        bl = self.a.fetch_blocks("222")
        self.assertEqual([b["kind"] for b in bl], ["meta", "body"])
        self.assertIn("华容道", bl[1]["text"])
        self.assertNotIn("## ", bl[1]["text"])           # 标题行被剥掉
        self.assertNotIn("https://", bl[1]["text"])      # 裸 URL 被剥掉

    def test_empty_directory_refuses_loudly(self):
        empty = Path(tempfile.mkdtemp())
        try:
            with self.assertRaises(RuntimeError) as ctx:
                DouyinAdapter({"input": str(empty)})
            self.assertIn("没有 .md", str(ctx.exception))
        finally:
            empty.rmdir()


if __name__ == '__main__':
    unittest.main()
