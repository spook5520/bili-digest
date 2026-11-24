# -*- coding: utf-8 -*-
"""检索权重的唯一来源：读同目录的 weights.toml，不回退到代码里的默认值

为什么要有这一层
    KIND_WEIGHT / LITERAL_BOOST / SHORT_PENALTY / SHORT_CHARS 原先写死在
    rag_core.py。改一个数意味着：没有前值、没有影响面、没有回滚路径 ——
    一次改动既不可观测也不可撤销。

    现在数值只住在 weights.toml。本模块负责三件事：读、校验、热重载。

为什么不做默认值兜底
    缺键就报错，而不是「回退到代码里的 1.0」。理由是实测过的：
    KIND_WEIGHT 只写了两个 kind、其余走默认 1.0 时，读代码的人分不清
    「这是决定还是漏写」；派生块被放大 36 倍的账就是那么欠下的
    （见 docs-常数审计.md）。**沉默的默认值是一种隐藏的第二来源。**

可撤销的机制
    每次改动由 tools/weights.py 记录前值与排序指纹；本模块只暴露
    load() 与 reload()，让「已生效的配置」随时可以从磁盘重新读出来核对。
"""
from pathlib import Path

try:                      # 3.11+
    import tomllib
except ModuleNotFoundError:   # 3.10
    import tomli as tomllib

TOML_PATH = Path(__file__).parent / "weights.toml"

# 必须齐全的 kind —— 漏一个就等于悄悄给它 1.0
#
# ★ 2026-11-25 补：此前漏了 seg_summary（191 条块）与 visual_desc（kb visual 产出）。
#   两个都靠 rag_core.KIND_WEIGHT.get(kind, 1.0) 兜到 1.0 —— 值碰巧对，
#   但「碰巧对」和「被保证对」是两件事：删掉 toml 里那行不会有任何报错。
#
#   这个元组本身仍是手写的，会再漏。所以 check_index.check_block_kind_coverage()
#   会拿【真实库的 DISTINCT kind】与此对账 —— 那才是发现漏登记的地方，
#   而不是靠人记得回来改这行。
REQUIRED_KINDS = ("subtitle", "subtitle_seg", "visual_desc", "summary",
                  "seg_summary", "key_points", "insights",
                  "audience", "growth", "meta", "annotation", "comment", "danmaku")


class ConfigError(ValueError):
    """配置缺键或越界 —— 一律抛出来，不静默兜底"""


def _check_range(name, value, lo, hi):
    if not (lo <= value <= hi):
        raise ConfigError(f"{name}={value} 越界，应在 [{lo}, {hi}]")


def load(path=None):
    """读出全部权重；缺键、越界都抛 ConfigError"""
    p = Path(path or TOML_PATH)
    with p.open("rb") as f:
        raw = tomllib.load(f)
    sc = raw.get("scoring") or {}
    missing = [k for k in ("literal_boost", "short_chars", "short_penalty",
                           "refute_penalty") if k not in sc]
    if missing:
        raise ConfigError(f"{p.name} 缺少 scoring.{missing}")
    kw = dict(sc.get("kind_weight") or {})
    missing = [k for k in REQUIRED_KINDS if k not in kw]
    if missing:
        raise ConfigError(f"{p.name} 的 kind_weight 缺少 {missing}")

    cfg = {
        "literal_boost": float(sc["literal_boost"]),
        "short_chars": int(sc["short_chars"]),
        "short_penalty": float(sc["short_penalty"]),
        # ★ 必须进 cfg：只在 toml 里加键、load() 不读，就会重演下面那两个键的
        #   「改了配置却永远拿到代码默认值」失效（详见 long_chat_penalty 注释）。
        "refute_penalty": float(sc["refute_penalty"]),
        "kind_weight": {k: float(v) for k, v in kw.items()},
        # ★ 这两个键此前没进 cfg —— 于是 rag_core 里 `_CFG.get("long_chat_penalty", 0.82)`
        #   永远拿到默认值，改 toml 完全没效果。**改配置却读不到，是最难发现的一种失效**：
        #   toml 里明明写着 0.70，实测行为却是 0.82，而代码看上去也「读配置了」。
        "long_query_chars": int(sc.get("long_query_chars", 15)),
        "long_chat_penalty": float(sc.get("long_chat_penalty", 0.82)),
    }
    _check_range("literal_boost", cfg["literal_boost"], 1.0, 10.0)
    _check_range("short_penalty", cfg["short_penalty"], 0.0, 1.0)
    _check_range("short_chars", cfg["short_chars"], 1, 400)
    _check_range("long_chat_penalty", cfg["long_chat_penalty"], 0.0, 1.0)
    _check_range("long_query_chars", cfg["long_query_chars"], 1, 500)
    _check_range("refute_penalty", cfg["refute_penalty"], 0.0, 1.0)
    for k, v in cfg["kind_weight"].items():
        _check_range(f"kind_weight.{k}", v, 0.0, 2.0)
    return cfg


def format_toml(cfg, template=None):
    """把配置写回 TOML 文本 —— 保留模板里的注释，只替换数值行

    为什么要保留注释：那份文件同时是「这个数为什么是这个数」的唯一记录。
    重新序列化会把依据一起丢掉。
    """
    text = template if template is not None else TOML_PATH.read_text(encoding="utf-8")
    out, in_kind = [], False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("[scoring.kind_weight]"):
            in_kind = True
            out.append(line)
            continue
        if s.startswith("[") and not s.startswith("[scoring.kind_weight]"):
            in_kind = False
        if "=" in s and not s.startswith("#"):
            key = s.split("=", 1)[0].strip()
            new = None
            if in_kind and key in cfg["kind_weight"]:
                new = _fmt(cfg["kind_weight"][key])
            elif not in_kind and key in ("literal_boost", "short_chars", "short_penalty"):
                new = _fmt(cfg[key])
            if new is not None:
                indent = line[:len(line) - len(line.lstrip())]
                out.append(f"{indent}{key} = {new}")
                continue
        out.append(line)
    return "\n".join(out) + "\n"


def _fmt(v):
    return str(int(v)) if isinstance(v, int) else repr(float(v))


def reload(cfg=None):
    """把配置重新绑定到 rag_core 的模块常量上（改盘之后立刻生效）"""
    from bili_digest.retrieve import rag_core as rc
    c = cfg or load()
    rc.LITERAL_BOOST = c["literal_boost"]
    rc.SHORT_CHARS = c["short_chars"]
    rc.SHORT_PENALTY = c["short_penalty"]
    rc.KIND_WEIGHT = dict(c["kind_weight"])
    return c
