#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""bases —— 生成 Obsidian Bases 视图（表格 + 图谱）

为什么需要
    Obsidian 的 Graph View 只认双链，画出的是「谁链谁」；它不知道笔记的
    author / topics / coverage / collections 是什么，所以没法按这些维度着色、
    也没法过滤。Bases 补的正是这一层：把 frontmatter 属性变成可筛选、可分组的
    数据视图。

    两者叠加才有用：Bases 负责「选哪些、按什么着色」，Graph 负责「看形状」。
    社区插件 Base Graph（AndyEveritt/obsidian-base-graph）把这件事做成一个视图
    类型，本模块生成的就是它认识的 .base 文件。

格式依据
    抄自该插件 demo-vault 里的实例（不是猜的）：

        filters:
          and:
            - file.hasProperty("type")
        views:
          - type: base-graph
            name: Graph
            groupBy:
              property: agency
              direction: ASC
            order:
              - file.name

    关键字段：filters.and[] / type: base-graph | table / groupBy.property /
    depth（邻居跳数）/ direction（outgoing）/ clusterBy / scaleLinksByCount。

本项目的四个维度
    author     谁讲的        —— 按 UP 着色，看是不是集中在少数人
    topics     LLM 提炼的主题 —— 一条笔记多个主题时颜色均分，看主题交叉
    coverage   有没有字幕     —— full / partial / meta_only / empty，一眼看出空壳
    collections 来自哪个收藏夹 —— 看不同收藏夹的内容差异
"""

import sys
from pathlib import Path

from bili_digest import paths

# 表格视图要展示的列（与 build_frontmatter 写的键一一对应）
COLUMNS = ["file.name", "author", "saved", "duration", "coverage",
           "content_chars", "topics", "collections"]


def _graph(name: str, prop: str, depth: int = 1, height: int = 600) -> list:
    return ["  - type: base-graph",
            "    name: %s" % name,
            "    groupBy:",
            "      property: %s" % prop,
            "      direction: ASC",
            "    order:",
            "      - file.name",
            "    depth: %d" % depth,
            "    direction: outgoing",
            "    scaleLinksByCount: true",
            "    showArrows: false",
            "    height: %d" % height]


def build() -> str:
    L = ["filters:", "  and:", '    - file.hasProperty("uid")', "views:"]

    # ① 总表：所有笔记的属性一览（Bases 的 table 视图，替代手写 Dataview）
    L += ["  - type: table", "    name: 全部视频", "    order:"]
    L += ["      - %s" % c for c in COLUMNS]

    # ② 图表：按 UP 着色
    L += _graph("图谱 · 按 UP", "author")

    # ③ 图表：按主题着色（多主题的笔记颜色均分）
    L += _graph("图谱 · 按主题", "topics")

    # ④ 图表：按覆盖度着色 —— 这一张最有用，空壳会自己聚成一堆
    L += _graph("图谱 · 按覆盖度", "coverage")

    # ⑤ 只看有字幕的（full），用于「读得懂的才看」
    L += ["  - type: table", "    name: 有字幕的", "    filters:",
          "      and:", '        - coverage == "full"', "    order:"]
    L += ["      - %s" % c for c in COLUMNS]

    # ⑥ 只看空壳（empty），配合 kb_cov 决定抓哪些
    L += ["  - type: table", "    name: 空壳待抓", "    filters:",
          "      and:", '        - coverage == "empty"', "    order:"]
    L += ["      - file.name", "      - author", "      - saved", "      - duration"]
    return chr(10).join(L) + chr(10)


def write(vault: str | Path, name: str = "B站视频.base") -> Path:
    p = Path(vault) / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(build(), encoding="utf-8")
    return p


def main() -> int:
    import argparse
    paths.enable_utf8_stdout()
    ap = argparse.ArgumentParser(description="生成 Obsidian Bases 视图（表格 + 图谱）")
    ap.add_argument("--vault", required=True)
    ap.add_argument("--name", default="B站视频.base")
    a = ap.parse_args()
    p = write(a.vault, a.name)
    print("  已写入 %s" % p)
    print("  视图：全部视频（表）· 图谱按 UP / 主题 / 覆盖度 · 有字幕的（表）· 空壳待抓（表）")
    print("  图谱视图需要社区插件 Base Graph（obsidian-base-graph）；表格视图 Obsidian 内置。")


if __name__ == "__main__":
    sys.exit(main())
