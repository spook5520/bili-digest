"""知乎适配器的契约测试 —— 不联网。

抓取本身要真知乎 URL + 浏览器，不能在单测里跑。这里守的是三条边界：
  1. 输入必须是完整 URL（纯数字无法区分 answer_id / article_id）
  2. 五种页面各自解析出正确的 slug
  3. 上游不支持的五个方法抛 NotImplementedError，而不是返回空列表

第 3 条是重点：空列表会被下游读成「这个账号没有收藏」，而真相是
「这个平台不提供」。假成功比失败更难查。
"""
import unittest

from bili_digest.adapters.adapters import ZhihuAdapter


class TestZhihuUrlContract(unittest.TestCase):
    def test_rejects_bare_number(self):
        # answer_id 与 article_id 同域不同表，猜错就抓到别人的页面。
        with self.assertRaises(ValueError) as ctx:
            ZhihuAdapter._require_url('123456789')
        self.assertIn('完整 URL', str(ctx.exception))

    def test_rejects_other_sites(self):
        with self.assertRaises(ValueError):
            ZhihuAdapter._require_url('https://example.com/p/1')

    def test_accepts_each_supported_page(self):
        for url in (
            'https://zhuanlan.zhihu.com/p/123456',
            'https://www.zhihu.com/question/123456/answer/789',
            'https://www.zhihu.com/column/c_123456',
        ):
            self.assertEqual(ZhihuAdapter._require_url(url), url)


class TestZhihuSlug(unittest.TestCase):
    def test_slug_marks_page_kind(self):
        cases = {
            'https://zhuanlan.zhihu.com/p/123456': 'p/123456',
            'https://www.zhihu.com/answer/789': 'a/789',
            'https://www.zhihu.com/question/123456': 'q/123456',
            'https://www.zhihu.com/column/c_123456': 'c/c_123456',
        }
        for url, want in cases.items():
            self.assertEqual(ZhihuAdapter._slug(url), want, url)


class TestZhihuStripFront(unittest.TestCase):
    def test_drops_heading_and_source_lines(self):
        raw = '# 某标题\n\n来源：https://zhuanlan.zhihu.com/p/1\n\n正文第一段。\n\n正文第二段。'
        body = ZhihuAdapter._strip_front(raw)
        self.assertTrue(body.startswith('正文第一段'), body[:40])
        self.assertIn('正文第二段', body)
        self.assertNotIn('来源', body)

    def test_keeps_body_when_no_header(self):
        self.assertEqual(ZhihuAdapter._strip_front('直接就\n是正文'), '直接就\n是正文')


class TestZhihuCapabilityBoundary(unittest.TestCase):
    """上游 zhihu-scraper 不支持这些能力 —— 必须抛错，不能假装成功。"""

    def setUp(self):
        self.a = ZhihuAdapter()

    def test_marked_implemented(self):
        self.assertTrue(ZhihuAdapter.implemented)

    def test_search_refuses(self):
        with self.assertRaises(NotImplementedError) as ctx:
            self.a.search('某个问题')
        self.assertIn('不提供搜索', str(ctx.exception))

    def test_collections_refuse_with_reason(self):
        with self.assertRaises(NotImplementedError) as ctx:
            self.a.list_collections()
        self.assertIn('不支持收藏夹', str(ctx.exception))

    def test_other_enumeration_refuses(self):
        for call in (
            lambda: self.a.fetch_collection('c_1'),
            lambda: self.a.list_followings(),
            lambda: self.a.list_uploads('someone'),
        ):
            with self.assertRaises(NotImplementedError):
                call()


if __name__ == '__main__':
    unittest.main()
