#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从源码树运行：python -m bili_digest

入口为什么要自己挂 sys.path：
  包内模块用绝对导入（from bili_digest.x import y），要求仓库根在 sys.path 上。
  `python -m bili_digest` 时它天然在（cwd 在 path 首位），但
  `python bili_digest/__main__.py` 时不在 —— 这是 PyPA 对 src/flat layout 下
  CLI 的官方兜底写法，**只此一处**。

  其余模块不再各自挂载。旧做法让 paths.py 对全部模块生效，后果是同名模块按
  sys.path 顺序互相覆盖（实测踩过一次，见 bili_digest/paths.py 的注释）。
"""

import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bili_digest.cli.main import main  # noqa: E402

if __name__ == "__main__":
    main()
