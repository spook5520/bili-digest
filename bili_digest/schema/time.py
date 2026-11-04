# -*- coding: utf-8 -*-
"""time —— 时间戳的唯一出处

为什么单独一个模块（2026-11-04）：

`now_sec()` 此前定义在 `retrieve/temporal.py` —— 那是「检索层的时间过滤」，
而 `schema/core_schema.py` 要用它（几乎每张表的 created_at 都调）。
于是出现【依赖倒置】：数据层 import 检索层。lint-imports 的
「schema 不许依赖任何业务包」这条规矩当场就破了。

一个时间戳函数不属于任何业务层 —— 它是基础设施。所以搬到这里，
而 `retrieve/temporal.py` 从本模块 import 并 re-export，
30+ 个既有 import 点一个都不用改。
"""

import time


def now_sec() -> int:
    """当前 Unix 时间戳（秒，整数）。

    整数而不是浮点：它进 SQLite 的 INTEGER 列，也是 cache/ttl 比较的键。
    亚秒精度在这个项目里没有用（最细的粒度是「哪天抓的」）。
    """
    return int(time.time())