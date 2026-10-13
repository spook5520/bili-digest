#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
paths —— 路径、可配置项与平台常量的唯一来源

为什么需要这个模块：
  之前 knowledge.db 在 16 个模块里各写一遍（还分别叫 DB / KB / DEFAULT_DB），
  'bilibili:' 这个 uid 前缀硬编码在 5 处，vectors.usearch 在 3 处。
  uid 格式是整个库的主键约定，散落多处意味着「改一处忘了另一处」
  只会静默查不到，不会报错 —— 这类问题最难查。

规矩：
  1. 任何模块需要路径或平台常量，从这里 import，不要自己拼字面量
  2. uid 只允许用 core_schema.make_uid / parse_uid 生成与解析
  3. 检索参数不在这里，归 rag_core（它们有标定记录，要跟标定放一起）

  ── 配置的两类，不要混 ──
  A. 【使用者可改】的：数据目录、LLM 服务、嵌入模型、第三方服务地址。
     全部支持环境变量覆盖，见下方「可配置项」段与 .env.example。
     默认值保证「不改也能跑」，但每一项都该按自己的环境调整。
  B. 【项目内部约定】：uid 格式、表名、URL 模板。这些不是配置项，
     改了会破坏数据兼容性，所以不做成可配置。
"""

import os
from pathlib import Path

# ── 目录（可配置：KB_DATA_DIR 指向你放数据的地方）──
HERE = Path(__file__).parent
DATA_DIR = Path(os.environ.get("KB_DATA_DIR") or HERE).expanduser()

# ── 数据库与索引 ──
DB = DATA_DIR / "knowledge.db"          # 主库（通用 schema）
VEC = DATA_DIR / "vectors.usearch"      # 向量索引（HNSW）
SHELF_DB = DATA_DIR / "shelf.db"        # 收藏夹同步库（bili_shelf 写入）
DIGEST_DIR = DATA_DIR / "bili-digest-out"   # 单视频采集输出

# ── 嵌入模型（可配置）──
# 默认 bge-small-zh-v1.5：实测优于 bge-base（R@1 86.0% vs 83.0%）与 Qwen3-Emb-0.6B-Q，
# 且编码快 2 倍。C-MTEB Retrieval 榜首的 bge-base 在本场景（短文本块互匹）反而更差，
# 因为榜单测的是「短 query → 长文档」。
# 换模型务必改 KB_EMBED_DIM 并重建索引（维度变了，旧索引不能用）。
EMBED_MODEL = os.environ.get("KB_EMBED_MODEL") or "BAAI/bge-small-zh-v1.5"
EMBED_DIM = int(os.environ.get("KB_EMBED_DIM") or 512)
MODELS_DIR = DATA_DIR / "models"

# ── LLM（可配置）──
# 提炼与合成需要。默认给一个常见的服务，但**请按自己的情况改** ——
# 不想让内容出网就指向本地推理服务（如 vLLM / Ollama 的 OpenAI 兼容端点）。
LLM_BASE = os.environ.get("KB_LLM_BASE") or "https://api.deepseek.com/v1"
LLM_MODEL = os.environ.get("KB_LLM_MODEL") or "deepseek-chat"
LLM_KEY = os.environ.get("KB_LLM_KEY") or ""      # 留空则从凭据文件找

# ── 第三方服务（可配置 / 可关）──
# 模型下载镜像（默认国内镜像；海外环境可设成官方 https://huggingface.co）
HF_ENDPOINT = os.environ.get("KB_HF_ENDPOINT") or "https://hf-mirror.com"
# 广告段数据（SponsorBlock 众包数据，免费无需登录；留空则跳过这一步）
AD_SERVER = os.environ.get("KB_AD_SERVER")
if AD_SERVER is None:
    AD_SERVER = "https://bsbsb.top"

# ── 平台（内部约定：加平台时在这里与 sources.py 各加一处）──
PLATFORM = "bilibili"
PLATFORM_NAME = "B站"

# 条目 URL 模板（拼 URL 只从这里取，不要在各模块写 f"https://..."）
URL_TEMPLATES = {
    "bilibili": "https://www.bilibili.com/video/{item_id}",
}


def item_url(platform: str, item_id: str) -> str:
    tpl = URL_TEMPLATES.get(platform)
    return tpl.format(item_id=item_id) if tpl else ""


def uid(platform: str, item_id: str) -> str:
    """生成条目 uid —— 转发到 core_schema，避免各模块自己拼 f'{platform}:{id}'"""
    from core_schema import make_uid
    return make_uid(platform, item_id)


def bili_uid(item_id: str) -> str:
    return uid(PLATFORM, item_id)


# ── 源标识 ──
# 注意与 item uid 的区别（两者长得像，语义不同）：
#   item uid      bilibili:BV1xxxxx        platform:item_id
#   source_key    bilibili:up:123456       platform:kind:value
# 所以 source_key 不能走 make_uid，单独一处构造，禁止各模块自己拼。
def source_key(kind: str, value: str, platform: str = PLATFORM) -> str:
    """来源键：{platform}:{kind}:{value}

    kind 必须在 sources.py 注册过 —— 这样加平台时只加注册，
    而拼错 kind（如 "up主" 写成 "upper"）会立刻报错，而不是静默产生一类孤儿数据。
    （实际发生过：旧的平台来源写成 "bilibili"（缺 kind 段），
      与 source_key 格式不一致，留下了无法匹配的记录。）
    """
    try:
        import sources as _src
        if not _src.is_registered(kind):
            raise KeyError(
                f"未注册的来源类型 {kind!r}；已注册 {sorted(_src.all_types())}。"
                f"新平台请在 sources.py 的注册表里加一行")
    except ImportError:
        pass          # sources 不可用时（如极早期启动）跳过校验
    return f"{platform}:{kind}:{value}"


def source_key_prefix(kind: str, platform: str = PLATFORM) -> str:
    """用于 SQL 前缀匹配：source_key_prefix('up') → 'bilibili:up:'"""
    return f"{platform}:{kind}:"


def find_vault() -> str | None:
    """找 Obsidian vault 的路径 —— 全项目唯一实现

    优先 KB_VAULT 环境变量；没设就在几个常见位置【浅扫一层】。
    不做 Path.home().glob("**/.obsidian")：
      · 那是递归遍历整个家目录（几万~几十万文件），慢；
      · 属于枚举用户的无关目录，越界；
      · 且「找到的第一个」不一定是使用者想用的那个。

    找不到就返回 None，由调用方提示「用 --vault 指定」——
    猜错比不猜更糟（会把笔记写到别的地方）。
    """
    env = os.environ.get("KB_VAULT")
    if env:
        return env

    home = Path.home()
    # 浅扫：只在这些目录的直接子目录里找 .obsidian
    for root in (home, home / "Documents", home / "文档", home / "Obsidian"):
        if not root.is_dir():
            continue
        try:
            for sub in root.iterdir():
                if sub.is_dir() and (sub / ".obsidian").is_dir():
                    return str(sub)
        except (PermissionError, OSError):
            continue
    return None
