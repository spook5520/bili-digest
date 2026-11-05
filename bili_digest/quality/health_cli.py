"""把 `kb health` 的「需留意」项变成 JSON 事实清单 —— 供 superagent 的 Source 当 Trigger 用。

为什么不是直接解析 `kb health` 的输出：那是给人看的表格，列宽和对齐会变。
而这里调的是同一个 `health.snapshot()`，拿的是它返回的三元组，**没人需要维护一份正则**。

输出契约（stdout 只有 JSON，噪音进 stderr —— 与 inbox_cli 同一套）：

    {"findings": [{id, state, title, value, detail, age_days}], "checked": N}

`age_days` 是「这一项已经这样挂了多少天」。它比 state 更重要：health.render 自己的注释写着
「WARN 不产生行动，就变成背景噪音，下一条 WARN 也不会被看见」——
**而挂了多少天正是把「WARN」变成「必须决定」的那个数。**
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import re
import sqlite3
import sys

from bili_digest.paths import DB


def _emit(payload) -> None:
    """stdout 只写 UTF-8 字节 —— Windows 管道会按 ANSI 代码页重编码，把代理对拆开。"""
    sys.stdout.buffer.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    sys.stdout.buffer.write(b"\n")
    sys.stdout.buffer.flush()


def _quiet(fn, *a, **kw):
    """库函数会 print 进度，那些字混进 stdout 会让 JSON 解析炸。全漏到 stderr。

    ⚠ 替身必须有 `reconfigure`：`check_index` 在 import 时就调 `sys.stdout.reconfigure
    (encoding="utf-8")`，而 `io.StringIO` 没有那个方法 —— 用它会直接 AttributeError。
    所以用 TextIOWrapper 包一个 BytesIO，那是标准库里最便宜的「像 stdout 的东西」。
    """
    raw = io.BytesIO()
    buf = io.TextIOWrapper(raw, encoding="utf-8", write_through=True)
    with contextlib.redirect_stdout(buf):
        result = fn(*a, **kw)
    buf.flush()
    text = raw.getvalue().decode("utf-8", "replace")
    if text:
        sys.stderr.write(text)
    return result


def _slug(name: str) -> str:
    """稳定 id：中文名原样保留，只把空白和标点换成连字符。"""
    return re.sub(r"[\s/]+", "-", name.strip()).strip("-")


def _ages() -> dict:
    """每项连续挂了几天。读失败不算错误 —— 观测不得成为失败点。"""
    try:
        from bili_digest.quality import health as _h
        con = sqlite3.connect(str(DB))
        try:
            return _h.ages(con) or {}
        finally:
            con.close()
    except Exception:
        return {}


def cmd_findings(args) -> int:
    from bili_digest.quality import health as _h
    rows = _quiet(_h.snapshot, full=args.full)
    ages = _ages()
    findings = []
    for name, triple in rows.items():
        state, value, detail = triple
        if state == "OK":
            continue
        findings.append({
            "id": _slug(name),
            "state": state,
            "title": name,
            "value": str(value),
            "detail": str(detail),
            "age_days": ages.get(name),
        })
    findings.sort(key=lambda f: (-(f["age_days"] or 0), f["state"] != "FAIL"))
    _emit({"findings": findings, "checked": len(rows)})
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="kb-health-cli")
    sub = p.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("findings", help="every WARN/FAIL entry as JSON")
    f.add_argument("--full", action="store_true")
    f.set_defaults(fn=cmd_findings)
    a = p.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    raise SystemExit(main())