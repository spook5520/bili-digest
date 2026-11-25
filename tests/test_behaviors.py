"""行为测试 —— invariants.py 管不了的「跑起来对不对」。

分工：
  invariants.py   静态可判定的约定（字面量、__main__、换行符）
  本文件          需要真跑的行为（分类准不准、该不该标、幂等吗）

为什么用 unittest 而不是 pytest：本机没装 pytest，而为了跑这几个测试去
装依赖、改运行环境，代价大于收益。unittest 是标准库，python -m unittest
直接能跑。

★ 做负向验证（故意破坏代码，确认测试会红）时必须先清 __pycache__

  实测踩过：破坏 → 跑测试 → 恢复，三步在同一秒内完成，
  文件 mtime 相同，Python 按 mtime+size 判定缓存有效，于是【复用破坏后的
  字节码】。结果「恢复后仍然 FAILED」，看着像代码没改回去，
  实际是缓存在骗人。

  正确做法：
    find . -name "__pycache__" -type d -exec rm -rf {} +
  在破坏之后、恢复之后各清一次。

  这条写在这里，是因为它属于【验证手段本身不可靠】这一类 ——
  比被测代码出错更难发现，而且会让「已验证」变成假的。

★ 生产库守卫（照 gastownhall/beads 的 failIfProductionDatabase 思路）
  mcp-memory-service 的 conftest 里记着一次真实事故：测试清理逻辑
  delete_by_tag(allow_production=True) 删掉了 8663 条生产数据。
  所以这里每个测试都在临时目录里造库，并且【造库时先确认它不是生产库】——
  守卫写在工具函数里，而不是指望每个测试作者记得。
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bili_digest.paths import DB as REAL_DB          # noqa: E402
from bili_digest.schema import core_schema as cs     # noqa: E402
from bili_digest.schema.time import now_sec          # noqa: E402


def _assert_not_production(path: str) -> None:
    """守卫：任何测试库都必须不是生产库，且必须在临时目录里。"""
    p = os.path.abspath(path)
    real = os.path.abspath(str(REAL_DB))
    if p == real:
        raise AssertionError("测试试图使用生产库：%s" % p)
    if not p.startswith(os.path.abspath(tempfile.gettempdir())):
        raise AssertionError("测试库不在临时目录内：%s" % p)
    if "knowledge.db" in os.path.basename(p):
        raise AssertionError("测试库名疑似生产库：%s" % p)


def make_temp_db() -> sqlite3.Connection:
    """造一个带真实 schema 的临时库；调用方负责 close。

    ★ block_fts 不建在 DDL 里 —— 它是 VIRTUAL TABLE，由 ensure_fts() 单独建
      （还要先有 jieba，因为本库的全文索引必须用 jieba 预分词）。
      测试里必须也走这个函数，否则 FTS 相关断言会报 "no such table: block_fts"，
      而那会被误读成「代码没写 FTS」。
    """
    d = tempfile.mkdtemp(prefix="bd-test-")
    path = os.path.join(d, "t.db")
    _assert_not_production(path)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.executescript(cs.DDL)
    con.commit()
    try:
        cs.ensure_fts(con)
    except SystemExit:
        # 没有切词引擎时 ensure_fts 会 SystemExit。测试不该因此整批失败，
        # 但要明确说出来 —— 跳过比静默通过更诚实。
        raise unittest.SkipTest("缺少 jieba 切词引擎，无法建 block_fts")
    return con


def log_fail(con, scope: str, detail: str, ts: int | None = None) -> None:
    """写一条 fail 记录。

    ★ 时间戳必须用 now_sec()（int），而且默认【早 100 秒】。
      踩过的坑：第一版用 time.time()（float），而 log_job / mark_gone 写的是
      now_sec()（int 秒）。于是「同一秒内先 fail 后 skip」时，
      fail 的 1764…123.456 > skip 的 1764…123，
      判据 k.ts > j.ts 不成立 → 标了 skip 仍算未修复。

      生产上不会同秒（fail 在几小时前、标 skip 在现在），所以这不是线上 bug；
      但它是真边界：now_sec 的秒级精度不足以排序同一秒内的两次写入。
      测试里显式留出时间差，让断言测的是「修复是否生效」而不是「时钟精度」。
    """
    con.execute(
        "INSERT INTO job_log(scope, step, status, detail, ts, actor) "
        "VALUES(?,?,?,?,?,?)",
        (scope, "fetch", "fail", detail,
         ts if ts is not None else now_sec() - 100, "test"))
    con.commit()


class TestFailKinds(unittest.TestCase):
    """fail_kinds 的分类必须只按 detail 判定，且优先级固定。"""

    def setUp(self):
        self.con = make_temp_db()

    def tearDown(self):
        self.con.close()

    def test_each_kind_lands_in_its_bucket(self):
        from bili_digest.quality.health import fail_kinds
        cases = [
            ("bilibili:A", "取视频信息失败：62012", "gone"),
            ("bilibili:B", "未能从参数中识别 BV 号", "gone"),
            ("sh-C", "...python.exe: No module nam", "env"),   # 注意：detail 被截断过
            ("bilibili:D", "TimeoutError: The read operation timed out", "transient"),
            ("bilibili:E", "HTTP Error 412: Precondition Failed", "transient"),
            ("bilibili:F", "KB_BILI_HIVE 未配置，请设置登录态", "auth"),
            ("bilibili:G", "完全看不懂的失败", "other"),
        ]
        for scope, detail, _want in cases:
            log_fail(self.con, scope, detail)
        got = fail_kinds(self.con)
        self.assertEqual(got["gone"], 2, got)
        self.assertEqual(got["env"], 1, got)
        self.assertEqual(got["transient"], 2, got)
        self.assertEqual(got["auth"], 1, got)
        self.assertEqual(got["other"], 1, got)
        self.assertEqual(got["total"], 7, got)

    def test_auth_wins_over_transient_when_both_match(self):
        """一条同时匹配 auth 与 transient 的失败，必须落在 auth。

        ★ 这条是负向验证逼出来的（2026-11-25）：
          第一版只写了「412（登录态可能过期）」，看起来在锁顺序，
          实际锁不住 —— 因为 auth 和 gone 的关键词互不重叠，
          把这两项调换位置，那条断言照样绿。
          （实测：调换 auth/gone 后 12 个测试全过，说明它没锁到东西。）

          真正会撞车的一对是 auth / transient：412 既是风控限流
          （transient，稍后重试），也可能是登录态过期（auth，要人重新授权）。
          判错方向就会把「该重新登录」误报成「重试就好」，所以顺序必须钉死。

          这条同时命中 412（transient 关键词）与「登录态」（auth 关键词），
          只有 auth 在前才会落 auth。调换这两项，它必红。
        """
        from bili_digest.quality.health import fail_kinds
        log_fail(self.con, "x", "HTTP 412 Precondition Failed：登录态可能已过期")
        got = fail_kinds(self.con)
        self.assertEqual(got["auth"], 1,
                         "落到 transient 说明 auth 不再优先：%r" % (got,))
        self.assertEqual(got["transient"], 0, got)

    def test_repaired_scope_leaves_the_count(self):
        """同一 scope 之后有 ok/skip，就不再算「未修复」。"""
        from bili_digest.quality.health import fail_kinds
        log_fail(self.con, "bilibili:Z", "取视频信息失败：62012")
        self.con.execute(
            "INSERT INTO job_log(scope, step, status, detail, ts, actor) "
            "VALUES(?,?,?,?,?,?)",
            ("bilibili:Z", "fetch", "skip", "已标失效", time.time(), "test"))
        self.con.commit()
        self.assertEqual(fail_kinds(self.con)["total"], 0)

    def test_is_derived_from_constants_not_literals(self):
        """FAIL_KINDS 与 FAIL_DO 的键必须一一对应。

        两处各列一遍是这类代码最常见的分叉点。
        """
        from bili_digest.quality.health import FAIL_DO, FAIL_KINDS
        kinds = {k for k, _ in FAIL_KINDS} | {"other"}
        self.assertEqual(kinds, set(FAIL_DO), "FAIL_KINDS 与 FAIL_DO 键不一致")


class TestMarkGone(unittest.TestCase):
    """mark_gone 只许碰 gone 一类，env/auth 绝不能标 skip。"""

    def setUp(self):
        self.con = make_temp_db()

    def tearDown(self):
        self.con.close()

    def test_only_gone_is_marked(self):
        from bili_digest.quality.mark_gone import mark
        log_fail(self.con, "bilibili:GONE", "取视频信息失败：62012")
        log_fail(self.con, "sh-ENV", "...python.exe: No module nam")
        log_fail(self.con, "bilibili:AUTH", "KB_BILI_HIVE 未配置")
        res = mark(self.con, apply=True)
        self.assertEqual(res["gone"], 1, res)
        self.assertEqual(res["scopes"], ["bilibili:GONE"], res)
        # env / auth 的 scope 不许出现 skip 记录
        for scope in ("sh-ENV", "bilibili:AUTH"):
            n = self.con.execute(
                "SELECT COUNT(*) FROM job_log WHERE scope=? AND status='skip'",
                (scope,)).fetchone()[0]
            self.assertEqual(n, 0, "%s 被误标 skip" % scope)

    def test_dry_run_writes_nothing(self):
        from bili_digest.quality.mark_gone import mark
        log_fail(self.con, "bilibili:GONE2", "取视频信息失败：62012")
        before = self.con.execute("SELECT COUNT(*) FROM job_log").fetchone()[0]
        res = mark(self.con, apply=False)
        after = self.con.execute("SELECT COUNT(*) FROM job_log").fetchone()[0]
        self.assertEqual(res["gone"], 1)
        self.assertEqual(before, after, "干跑不该写库")

    def test_marked_scope_no_longer_counted(self):
        """标完之后 fail_kinds 的 total 应下降 —— 这是闭环的定义。"""
        from bili_digest.quality.mark_gone import mark
        from bili_digest.quality.health import fail_kinds
        log_fail(self.con, "bilibili:CLOSE", "取视频信息失败：62012")
        self.assertEqual(fail_kinds(self.con)["total"], 1)
        mark(self.con, apply=True)
        self.assertEqual(fail_kinds(self.con)["total"], 0)


class TestAddBlockIdempotent(unittest.TestCase):
    """add_block 必须幂等 —— build() 重跑不该产生重复段。"""

    def setUp(self):
        self.con = make_temp_db()

    def tearDown(self):
        self.con.close()

    def test_same_content_twice_yields_one_row(self):
        from bili_digest.schema.core_schema import add_block
        uid = "bilibili:TEST"
        b1 = add_block(self.con, uid, "subtitle_seg", "测试文本", offset_sec=1.0)
        b2 = add_block(self.con, uid, "subtitle_seg", "测试文本", offset_sec=1.0)
        self.assertIsNotNone(b1)
        self.assertIsNone(b2, "第二次应返回 None（已存在）")
        n = self.con.execute(
            "SELECT COUNT(*) FROM content_block WHERE item_uid=? AND kind='subtitle_seg'",
            (uid,)).fetchone()[0]
        self.assertEqual(n, 1)

    def test_fts_is_written_for_seg(self):
        """subtitle_seg 应当进 FTS（它不在 NO_FTS_KINDS 里）。"""
        from bili_digest.schema.core_schema import add_block
        bid = add_block(self.con, "bilibili:T2", "subtitle_seg", "语义分段测试内容")
        n = self.con.execute("SELECT COUNT(*) FROM block_fts WHERE rowid=?", (bid,)).fetchone()[0]
        self.assertEqual(n, 1, "seg 没进 FTS —— 只能走向量路")

    def test_subtitle_is_excluded_from_fts(self):
        """subtitle 在 NO_FTS_KINDS 里，不该进 FTS —— 这是设计，不是缺陷。"""
        from bili_digest.schema.core_schema import add_block
        bid = add_block(self.con, "bilibili:T3", "subtitle", "字幕原文测试")
        n = self.con.execute("SELECT COUNT(*) FROM block_fts WHERE rowid=?", (bid,)).fetchone()[0]
        self.assertEqual(n, 0, "subtitle 进了 FTS —— 与 NO_FTS_KINDS 矛盾")


class TestStatusIn(unittest.TestCase):
    """status_in 是状态集的唯一出口，必须拒绝脏值。"""

    def test_valid(self):
        self.assertEqual(cs.status_in(cs.STATUS_REPAIRED), "('ok','skip')")

    def test_rejects_quote_injection(self):
        with self.assertRaises(ValueError):
            cs.status_in(["ok'; DROP TABLE job_log--"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
