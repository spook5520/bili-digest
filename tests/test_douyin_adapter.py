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


if __name__ == '__main__':
    unittest.main()
