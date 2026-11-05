"""graph.json 的生成器 —— 从 community 表重建，而不是手改

为什么单独一个文件：它原来住在 make_home.py 里，而那个文件的主要职责是
生成 `_vault/_首页.md`。首页被删掉之后，这个函数也就跟着没了（2026-11-05）。

所以拆出来 —— 它才是真正需要「可复现」的那部分：
graph.json 里的配色、密度、筛选全部来自这里，换机器或重装 Obsidian 后
跑一次就能还原，而不是靠手改一份 JSON。
"""
import json
import sqlite3
import sys
from pathlib import Path


# 三档视图：网状 / 层级 / 两者叠在一起
_S = {
    "net": '-path:"_主题" -path:_全部标签',
    "tree": 'path:"_主题"',
    "both": "-path:_全部标签",
}


def graph_config(vault: str = "_vault", con: sqlite3.Connection | None = None,
                 layer: str = "net") -> int:
    """生成 graph.json —— 配色 + 密度 + 筛选

    密度三参数都有实测依据（2026-11-04~05）：

      原值 scale=0.1635 / repelStrength=20 / centerStrength=1 / showOrphans=True
      「太密集」的真实成因不是节点数，是这三项：

      scale            0.1635 -> 0.6    整个图原来被缩到 16%
      repelStrength    20     -> 60     Obsidian 范围 0~100，1,403 节点要 60
      showOrphans      True   -> False  207 个没连上的点原来也在画
      centerStrength   1      -> 0.15   **拉满时无论斥力多大都被拽回一个球**

    最后一条是关键：向心力是 0~1，1 = 满。它把节点拉向画布中心，
    拉满就抵消了所有斥力 —— 那是我把 repelStrength 调到 60 却看不出效果的真正原因。
    用户原话：「图谱的向心力不能拉满，缩成一个球有什么好处呢，丧失结构」。
    """
    p = Path(vault) / ".obsidian" / "graph.json"
    if not p.exists():
        return 0
    try:
        g = json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return 0

    if layer not in _S:
        raise SystemExit("layer 只能是 net / tree / both")
    g["search"] = _S[layer]
    g["repelStrength"] = 60
    g["scale"] = 0.6
    g["showOrphans"] = False
    g["centerStrength"] = 0.15
    g["localJumps"] = 1

    # colorGroups 从 community 表重建（那是库里唯一互斥的分组）
    if con is not None:
        try:
            rows = list(con.execute(
                "SELECT comm_id, size, rep_terms FROM community "
                "WHERE size > 20 ORDER BY size DESC LIMIT 8"))
            groups = [{"query": 'path:"_主题"',
                       "color": {"a": 1, "rgb": rgb(0xD4A017)}}]
            for i, r in enumerate(rows):
                try:
                    t = json.loads(r["rep_terms"] or "[]")
                except Exception:
                    t = []
                if not t:
                    continue
                groups.append({"query": "[community:%s]" % r["comm_id"],
                               "color": {"a": 1, "rgb": rgb(_PALETTE[i % len(_PALETTE)])}})
            if len(groups) > 1:
                g["colorGroups"] = groups
        except Exception:
            pass

    p.write_text(json.dumps(g, ensure_ascii=False, indent=2), encoding="utf-8")
    print("  图谱 → %s（repel 60 · center 0.15 · scale 0.6 · 不画孤岛）" % layer)
    return 1


# 8 个可区分的色，避开紫色偏置
_PALETTE = (0x3B82F6, 0x10B981, 0xF59E0B, 0xEF4444,
            0x06B6D4, 0x84CC16, 0xF97316, 0xEC4899)


def rgb(n: int) -> int:
    """Obsidian 的 colorGroups 用 {a, rgb:int}，而 rgb 是 (r<<16)|(g<<8)|b"""
    return n


def main() -> int:
    import argparse
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="从数据库重建 Obsidian graph.json")
    ap.add_argument("--vault", default="_vault")
    ap.add_argument("--db", default="knowledge.db")
    ap.add_argument("--layer", default="net", choices=["net", "tree", "both"])
    a = ap.parse_args()
    con = None
    try:
        con = sqlite3.connect(a.db)
        con.row_factory = sqlite3.Row
    except sqlite3.Error:
        pass
    return 0 if graph_config(a.vault, con, a.layer) else 1


if __name__ == "__main__":
    sys.exit(main())
