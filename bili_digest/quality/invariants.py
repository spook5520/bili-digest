"""不变量检查 —— 把「约定」变成会失败的东西。

为什么有这个文件（2026-11-25 审计结论）：

  本仓库 205 个受版本管理的文件、182 个 .py、2 万余行，
  而在本次审计之前【测试数为 0、没有 tests 目录、没有 CI】。

  于是同一类问题反复复发，本会话就数出七次：
    1. NO_FTS_KINDS 与 rag_core._EXCLUDED 各判各的
    2. vec_state 与 vectors.usearch 各记各的
    3. in_fts 与向量索引两套口径
    4. ('ok','skip') 在 health.py 两处 + mark_gone.py 一处写死
    5. selfheal 靠字符串匹配 health 的文案
    6. mark_gone 靠 'in sys.argv' 解析参数，未知参数静默忽略
    7. 换行符靠人记得写 newline='\n'

  共同点不是某个 bug，而是：**规则存在于注释或记忆里，没有任何东西会失败**。

  出处：
    · arch_test 的 freezing 指南：给存量项目加架构规则「几乎总会暴露违规」，
      标准做法是【基线现有违规、只对新增违规失败】。
    · invariant-first-testing：测试应当描述系统不变量，读起来像设计文档，
      而不是 bug 变更日志。
    · ArchUnit 的一句话：Stop Trusting Your Diagram, Start Testing It.

用法：
    python -m bili_digest.quality.invariants          # 人读
    python -m bili_digest.quality.invariants --quiet  # 只给退出码（给 CI）

退出码：0 全部通过；1 有违规（逐条打印文件:行）。

★ 为什么不用 pytest：本机没装，而为了跑几个静态断言去装依赖、
  改变运行环境，代价大于收益。这些检查只需要标准库；
  将来若引入 pytest，把它们包成 test_* 即可，判据不用重写。
"""
from __future__ import annotations

import ast
import io
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


# ── 各检查的返回值约定：[(文件, 行号或 0, 说明)]，空列表 = 通过 ──────────

def check_gitattributes() -> list:
    """换行符规则必须在仓库里 —— 否则又回到靠人记。

    本会话踩了两次：Python 在 Windows 写 \r\n，一次 509 行、一次 439 行
    的整文件假 diff。加 .gitattributes 后 git 自己执行这条规则。
    """
    p = os.path.join(ROOT, ".gitattributes")
    if not os.path.exists(p):
        return [(".gitattributes", 0, "缺失：换行符规则又只能靠人记了")]
    txt = io.open(p, encoding="utf-8").read()
    out = []
    if "* text=auto eol=lf" not in txt and "eol=lf" not in txt:
        out.append((".gitattributes", 0, "没有 eol=lf：存量 CRLF 不会被规范化"))
    if not re.search(r"^\*\.py\s+text\s+eol=lf", txt, re.M):
        out.append((".gitattributes", 0, "缺少 *.py text eol=lf（PEP 8 要求 LF）"))
    return out


def check_no_literal_status_sets() -> list:
    """状态子集不许在代码里写死字面量 —— 必须走 core_schema 的常量。

    第七次复发的形态：('ok','skip') 在三个文件各写一遍，改口径要同时改三处，
    漏一处静默不一致且三处都不报错。现在收敛成了 STATUS_REPAIRED 等常量，
    这个检查保证它不会再退回去。
    """
    bad = []
    targets = {
        "('ok','skip')": "STATUS_REPAIRED",
        '("ok","skip")': "STATUS_REPAIRED",
        "('ok','fail','skip')": "STATUS_ATTEMPTED",
        "('ok', 'skip')": "STATUS_REPAIRED",
    }
    for dirpath, _dirs, files in os.walk(os.path.join(ROOT, "bili_digest")):
        for fn in files:
            if not fn.endswith(".py"):
                continue
            fp = os.path.join(dirpath, fn)
            rel = os.path.relpath(fp, ROOT).replace(os.sep, "/")
            # ★ 跳过注释与 docstring，但【必须保留普通字符串】。
            #
            #   这里绕过两个坑，两次都是负向验证逼出来的：
            #
            #   第一版按行匹配 → 把 core_schema 里 status_in() 的 docstring
            #   例子「如 ('ok','skip')」报成违规（假红）。
            #
            #   第二版用 tokenize 只保留 NAME/NUMBER/OP 行 → 假红没了，
            #   但**真实违规也检不出了**：SQL 里的状态集一定写在字符串里
            #   （con.execute("... AND status IN ('ok','skip')")），
            #   而字符串被整个排除。故意插一条违规去验，结果报 0 处 ——
            #   一个永远绿、永远抓不到的检查，正是这个文件要防的东西。
            #
            #   正确切分：注释 + docstring 是说明文字，跳过；
            #   其余字符串（SQL、常量）都是判据，必须扫。
            src_txt = io.open(fp, encoding="utf-8", errors="replace").read()
            skip_lines = set()
            try:
                tree_ = ast.parse(src_txt)
            except SyntaxError:
                continue
            for node in ast.walk(tree_):
                if not isinstance(node, (ast.Module, ast.FunctionDef,
                                         ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                if not node.body:
                    continue
                first = node.body[0]
                if (isinstance(first, ast.Expr)
                        and isinstance(first.value, ast.Constant)
                        and isinstance(first.value.value, str)):
                    end = getattr(first, "end_lineno", first.lineno) or first.lineno
                    skip_lines.update(range(first.lineno, end + 1))
            for i, line in enumerate(src_txt.splitlines(), 1):
                if i in skip_lines:
                    continue
                if line.strip().startswith("#"):
                    continue
                for lit, const in targets.items():
                    if lit in line and ("IN" in line or "=" in line) and "STATUS_" not in line:
                        bad.append((rel, i, "写死状态集 %s，应改用 %s" % (lit, const)))
    return bad


def check_action_modules_executable() -> list:
    """selfheal 动作表里的每个模块动作都必须能 -m 跑。

    第五次复发：selfheal.py 自己没有 __main__ 块，于是
    python -m bili_digest.quality.selfheal --dry 只是导入就退出
    （exit 0、零输出），我几次把它读成「计划为空 = 没东西要修」。
    lateon.py 更彻底：连 main() 都没有。
    """
    sys.path.insert(0, ROOT)
    try:
        from bili_digest.quality import selfheal as _sh_audit  # noqa: F401
    except Exception:
        pass
    src_path = os.path.join(ROOT, "bili_digest", "quality", "selfheal.py")
    tree = ast.parse(io.open(src_path, encoding="utf-8").read())
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "add":
            if len(node.args) >= 3:
                a = node.args[2]
                if isinstance(a, ast.List) and a.elts:
                    first = a.elts[0]
                    if isinstance(first, ast.Constant) and isinstance(first.value, str):
                        tok = first.value
                        if "." in tok and not tok.endswith(".py"):
                            mods.add(tok)
    bad = []
    for mod in sorted(mods):
        path = os.path.join(ROOT, *mod.split(".")) + ".py"
        if not os.path.exists(path):
            bad.append((os.path.relpath(path, ROOT), 0, "模块不存在：%s" % mod))
            continue
        txt = io.open(path, encoding="utf-8").read()
        if '__name__ == "__main__"' not in txt and "__name__ == '__main__'" not in txt:
            bad.append((os.path.relpath(path, ROOT), 0,
                        "模块没有 __main__ 块，-m 跑它什么也不做：%s" % mod))
    return bad


def check_no_unclosed_text_write() -> list:
    """写文本文件必须显式指定 newline，或至少不要裸 open(...,'w')。

    第七次复发的直接原因：io.open(p,'w') 在 Windows 默认写 \r\n。
    这里查「以文本模式写、且没传 newline」的调用；有 .gitattributes 兜底入库，
    但工作区仍会被改脏，所以还是提示。
    """
    bad = []
    for dirpath, _dirs, files in os.walk(os.path.join(ROOT, "bili_digest")):
        for fn in files:
            if not fn.endswith(".py"):
                continue
            fp = os.path.join(dirpath, fn)
            rel = os.path.relpath(fp, ROOT).replace(os.sep, "/")
            try:
                tree = ast.parse(io.open(fp, encoding="utf-8", errors="replace").read())
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                f = node.func
                name = getattr(f, "id", None) or getattr(f, "attr", None)
                if name not in ("open",):
                    continue
                if len(node.args) < 2:
                    continue
                mode = node.args[1]
                if not (isinstance(mode, ast.Constant) and isinstance(mode.value, str)):
                    continue
                if "w" not in mode.value or "b" in mode.value:
                    continue
                if any(k.arg == "newline" for k in node.keywords):
                    continue
                bad.append((rel, node.lineno, "文本写未指定 newline，Windows 会写 CRLF"))
    return bad


def check_fts_kinds_single_source() -> list:
    """NO_FTS_KINDS 与 rag_core._EXCLUDED 必须同源。

    第一次复发：一处写 frozenset({"subtitle"})、另一处又独立列一遍，
    改一处不改另一处就悄悄分叉。
    """
    bad = []
    types_p = os.path.join(ROOT, "bili_digest", "schema", "types.py")
    rag_p = os.path.join(ROOT, "bili_digest", "retrieve", "rag_core.py")
    if not (os.path.exists(types_p) and os.path.exists(rag_p)):
        return bad
    rag = io.open(rag_p, encoding="utf-8").read()
    if "_DEFAULT_EXCLUDED" in rag and "NO_FTS_KINDS" not in rag:
        bad.append(("bili_digest/retrieve/rag_core.py", 0,
                    "_DEFAULT_EXCLUDED 没有从 NO_FTS_KINDS 派生（两套口径）"))
    return bad


CHECKS = (
    ("gitattributes", check_gitattributes),
    ("状态集字面量", check_no_literal_status_sets),
    ("动作模块可执行", check_action_modules_executable),
    ("文本写 newline", check_no_unclosed_text_write),
    ("FTS kind 同源", check_fts_kinds_single_source),
)


def run(verbose: bool = True) -> int:
    total = 0
    for name, fn in CHECKS:
        try:
            bad = fn()
        except Exception as e:
            bad = [("<检查自身>", 0, "%s: %s" % (type(e).__name__, e))]
        total += len(bad)
        if verbose:
            mark = "OK  " if not bad else "FAIL"
            print("[%s] %s   %d 处" % (mark, name, len(bad)))
            for f, ln, why in bad:
                loc = "%s:%d" % (f, ln) if ln else f
                print("        %s  %s" % (loc, why))
    if verbose:
        print()
        print("不变量违规合计 %d 处" % total)
    return 0 if total == 0 else 1


def main() -> int:
    quiet = "--quiet" in sys.argv
    return run(verbose=not quiet)


if __name__ == "__main__":
    sys.exit(main())
