#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
annotate —— 「我的思考」：人写的批注，双向同步

需求原话（鲸鱼模型第 5 层）：原子笔记要有「我的思考」这一项。

之前的问题：Obsidian 笔记是单向输出，人写的批注下次生成就被覆盖，
          等于笔记只读——无法沉淀自己的判断。

设计原则：
  自动生成的内容（摘要/要点/洞察）可被覆盖重跑；
  人写的内容（批注）永远不会被自动流程覆盖。
  两者物理分离：自动的在 derived 表，人的在 annotation 表。

双向：
  out   写笔记时，从 annotation 表取批注，渲染进「## 我的思考」段
  in    annotate --sync --vault <path> 从 vault 回读该段，写回 annotation 表
       以笔记内容为准（人在 Obsidian 里写的最权威）

判定「段」的方式：按 `## 我的思考` 到下一个 `## ` 之间的内容。
"""

import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)
import paths  # noqa: E402,F401


import json
import re
import sqlite3
import sys
from pathlib import Path
from paths import DB

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent

from core_schema import connect, now_sec

SECTION = "## 我的思考"

DDL = """
CREATE TABLE IF NOT EXISTS annotation (
    id         INTEGER PRIMARY KEY,
    item_uid   TEXT NOT NULL,
    kind       TEXT DEFAULT 'note',   -- note / question / todo
    text       TEXT NOT NULL,
    created_at INTEGER,
    updated_at INTEGER,
    UNIQUE(item_uid, kind, text)
);
CREATE INDEX IF NOT EXISTS idx_anno_item ON annotation(item_uid);

-- 待验证问题（由 synthesize --questions 产出，人可标记已解决）
CREATE TABLE IF NOT EXISTS open_question (
    id         INTEGER PRIMARY KEY,
    item_uid   TEXT,
    question   TEXT NOT NULL,
    how        TEXT,
    status     TEXT DEFAULT 'open',   -- open / answered / dropped
    created_at INTEGER,
    UNIQUE(question)
);
"""


def ensure_table(con):
    con.executescript(DDL)
    con.commit()


# ───────── 出：渲染到笔记 ─────────
def render_section(con, item_uid: str) -> str:
    """生成「我的思考」段（含已有批注）"""
    ensure_table(con)
    rows = con.execute(
        "SELECT kind,text FROM annotation WHERE item_uid=? ORDER BY created_at",
        (item_uid,)).fetchall()
    qs = con.execute(
        "SELECT question,how,status FROM open_question WHERE item_uid=? AND status='open'",
        (item_uid,)).fetchall()

    L = ["", SECTION, ""]
    if rows:
        for r in rows:
            mark = {"todo": "- [ ] ", "question": "- ? ", "note": "- "}.get(r["kind"], "- ")
            L.append(f"{mark}{r['text']}")
    else:
        L.append("<!-- 在这里写你的判断、疑问、待办；")
        L.append("     跑 `annotate --sync --vault <vault>` 会回写到库，")
        L.append("     之后重新生成笔记也不会丢 -->")
    if qs:
        L += ["", "### 待验证", ""]
        for q in qs:
            L.append(f"- [ ] {q['question']}"
                     + (f"（{q['how']}）" if q["how"] else ""))
    return "\n".join(L)


# ───────── 入：从 vault 回读 ─────────
def parse_section(text: str) -> str:
    """抽出「## 我的思考」段

    终止条件不能只看下一个 `## `：本段之后常常直接是 `---` 分隔线或
    `*预算说明*`（没有同级标题），越界会把它们吸进来，
    还可能被误解析成批注（曾把 `-->` 解析成一条 `--`）。
    """
    i = text.find(SECTION)
    if i < 0:
        return ""
    rest = text[i + len(SECTION):]
    lines = []
    for line in rest.splitlines():
        s = line.strip()
        if s.startswith("## "):
            break
        if s == "---" or (s.startswith("*") and s.endswith("*")):
            break
        lines.append(line)
    return "\n".join(lines).strip()


def _clean_lines(body: str) -> list[tuple[str, str]]:
    """把段的正文解析成 (kind, text)"""
    out = []
    for line in body.splitlines():
        line = line.strip()
        if not line or line.startswith("<!--") or line.startswith("###"):
            continue
        # HTML 注释的收尾、分隔线、纯符号行都不算批注
        if line in ("-->", "---", "--") or line.startswith("-->"):
            continue
        if line.startswith("- [ ]"):
            out.append(("todo", line[5:].strip()))
            continue
        if line.startswith("- [x]") or line.startswith("- [X]"):
            out.append(("todo_done", line[5:].strip()))
            continue
        if line.startswith("- ?"):
            # 去掉前缀后可能还残留问号，统一清理
            out.append(("question", line[2:].strip().lstrip("? ").strip()))
            continue
        if line.startswith("-"):
            txt = line[1:].strip()
            if txt and txt not in ("-", "--"):
                out.append(("note", txt))
    return [(k, t) for k, t in out if t]


def sync_from_vault(con, vault: str, subdir: str = "B站",
                    verbose: bool = True) -> dict:
    """从 vault 扫描笔记，把「我的思考」段写回 annotation 表"""
    ensure_table(con)
    root = Path(vault) / subdir
    if not root.exists():
        return {"error": f"{root} 不存在"}

    added, updated, skipped = 0, 0, 0
    for md in sorted(root.rglob("*.md")):
        text = md.read_text(encoding="utf-8", errors="replace")
        uid = None
        m = re.search(r'^uid:\s*"?([^"\n]+)"?', text, re.M)
        if m:
            uid = m.group(1).strip()
        if not uid:
            continue
        body = parse_section(text)
        if not body:
            skipped += 1
            continue

        for kind, txt in _clean_lines(body):
            if kind == "todo_done":
                # 已完成的待办：标记原记录，不再新增
                n = con.execute("UPDATE annotation SET kind='done', updated_at=? "
                                "WHERE item_uid=? AND text=?",
                                (now_sec(), uid, txt)).rowcount
                if n:
                    updated += n
                continue
            try:
                r = con.execute(
                    "INSERT INTO annotation(item_uid,kind,text,created_at,updated_at) "
                    "VALUES(?,?,?,?,?) ON CONFLICT(item_uid,kind,text) DO NOTHING",
                    (uid, kind, txt, now_sec(), now_sec()))
                if r.rowcount:
                    added += 1
                else:
                    skipped += 1
            except sqlite3.OperationalError as e:
                if verbose:
                    print(f"    [!] {md.name}: {e}")
    con.commit()
    return {"added": added, "updated": updated, "skipped": skipped}


# ───────── 直接加批注 ─────────
def _norm_uid(item_uid: str) -> str:
    """把各种形态的标识统一成 "platform:item_id"

    ★ 为什么在【写入侧】做，而不是靠调用方：

    实测库里出过一条孤儿批注 —— annotation.item_uid 是一个【裸 BV】（缺前缀），
    于是它对应的 content_block 也是裸 BV，而 item 表里是带前缀的完整 uid。
    结果：那条批注【在检索里永远匹配不到条目的标题/UP】，等于写了白写。
    而且 annotation 表没有外键约束，写错【不报错】，静默失效。

    同一个仓库里，MCP 那层（kb_mcp.kb_annotate）是做了规范化的，
    CLI 的 add_conclusion 没有 —— 靠每个调用方记得做，迟早漏。
    所以规范化放进这两个写入函数本身。
    """
    s = str(item_uid or "").strip()
    if not s:
        return s
    # 已带前缀就原样返回 —— bili_uid 不幂等（传 "bilibili:X" 会变成
    # "bilibili:bilibili:X"），所以这一步不能省。
    if ":" in s:
        return s
    try:
        from paths import bili_uid
        return bili_uid(s)      # 裸 BV / av / 纯数字 → 补平台前缀
    except Exception:
        return s


def add_note(con, item_uid: str, text: str, kind: str = "note") -> bool:
    ensure_table(con)
    item_uid = _norm_uid(item_uid)
    try:
        con.execute("INSERT INTO annotation(item_uid,kind,text,created_at,updated_at) "
                    "VALUES(?,?,?,?,?)", (item_uid, kind, text, now_sec(), now_sec()))
        con.commit()
        return True
    except sqlite3.IntegrityError:
        return False


def add_conclusion(con, text: str, sources: list[str]) -> tuple[bool, str]:
    """记一条【跨条目的结论】—— 把检索得到的答案写回库

    为什么需要：PKM 挑战矩阵（ECIS 2026）里有一个缺口是 apply × 认知 ——
    库只被「读」用于回答，没有把新结论写回的路径。于是「问过一个问题、
    得到答案」这件事不留痕，下次还得重问。
    （annotate 只能给单个条目写批注，装不下跨条目的结论。）

    设计：用现有 annotation 表 + kind='conclusion'，不新建表。
    · item_uid 必填（NOT NULL），挂到【第一个来源】
    · 正文里列出全部来源，形如「结论（来源 a, b, c）」
      —— 这样它经 migrate 同步进 content_block 后可被检索到，
      而那些来源 id 也进了索引，将来能顺着它找回原文。
    """
    if not text.strip():
        return False, "结论为空"
    src = [s for s in (sources or []) if s]
    if not src:
        return False, "需要至少一个来源条目"
    body = text.strip()
    if src:
        body = f"{body}（来源 {'、'.join(src[:6])}）"
    ok = add_note(con, src[0], body, kind="conclusion")
    return ok, ("已记下" if ok else "该结论已存在（同条目+同文本）")


def list_notes(con, limit: int = 20):
    ensure_table(con)
    rows = con.execute("""
        SELECT a.item_uid,a.kind,a.text,i.title FROM annotation a
        LEFT JOIN item i ON i.uid=a.item_uid
        ORDER BY a.updated_at DESC LIMIT ?
    """, (limit,)).fetchall()
    if not rows:
        print("  还没有批注")
        return
    for r in rows:
        print(f"  [{r['kind']:<8}] {str(r['title'] or r['item_uid'])[:40]}")
        print(f"             {r['text'][:100]}")


def add_cli_args(p, *, with_db: bool = True):
    """声明 CLI 参数；kb.py 复用此定义，保证两边一致"""
    if with_db:
        p.add_argument("--db", default=str(DB))
    p.add_argument("--add", nargs=2, metavar=("UID", "TEXT"), help="加一条批注")
    p.add_argument("--kind", default="note",
                   choices=["note", "question", "todo", "conclusion"])
    p.add_argument("--conclusion", metavar="TEXT",
                   help="记一条跨条目的结论（把检索得到的答案写回库）")
    p.add_argument("--sources", metavar="UIDS",
                   help="结论的来源条目，逗号分隔（与 --conclusion 同用）")
    p.add_argument("--sync", action="store_true", help="从 vault 回读批注")
    p.add_argument("--vault")
    p.add_argument("--subdir", default="B站")
    p.add_argument("--list", action="store_true", help="列出全部批注")
    p.add_argument("--show", metavar="UID", help="预览某条目的「我的思考」段")
    return p


def run(a, con) -> dict:
    """业务逻辑（kb.py 与独立入口共用）"""
    if getattr(a, "conclusion", None):
        srcs = [x.strip() for x in (a.sources or "").split(",") if x.strip()]
        ok, msg = add_conclusion(con, a.conclusion, srcs)
        print(f"  {msg}")
        return {"conclusion": ok}
    if a.add:
        uid, text = a.add
        ok = add_note(con, uid, text, a.kind)
        print(f"  {'已添加' if ok else '已存在（重复）'}")
        return {"added": ok}
    if a.sync:
        if not a.vault:
            raise SystemExit("--sync 需要 --vault")
        r = sync_from_vault(con, a.vault, a.subdir)
        print(f"  {json.dumps(r, ensure_ascii=False)}")
        return r
    if a.list:
        list_notes(con)
        return {"listed": True}
    if a.show:
        print(render_section(con, a.show))
        return {"shown": a.show}
    print("  用法：--add UID TEXT | --conclusion TEXT --sources UIDS |"
          " --sync --vault PATH | --list | --show UID")
    return {}


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="我的思考（批注双向同步）")
    add_cli_args(ap)
    a = ap.parse_args(argv)
    con = connect(a.db)
    con.row_factory = sqlite3.Row
    try:
        run(a, con)
    finally:
        con.close()


if __name__ == "__main__":
    main()
