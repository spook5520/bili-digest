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
import sys
from pathlib import Path


def enable_utf8_stdout() -> None:
    """让控制台能输出中文，并且【行缓冲】

    为什么要有这一条，而不是各模块各写一遍：
      `sys.stdout.reconfigure(encoding="utf-8")` 此前在 20+ 个模块里
      各写一遍 —— 同型分叉，改一处必漏另一处。而本模块的定位本就是
      「平台常量的唯一来源」，放这里正合适。

    ★ line_buffering=True 是这次新加的，解决一个实际困扰：
      Python 的 stdout 在【非终端】时是块缓冲的。所以后台跑
      （`bili_inbox --loop`、batch_refine 的长任务）时，日志文件里
      半天看不到内容 —— 分不清「还在跑」与「已卡死」，只能靠读
      文件的时间戳猜。加上行缓冲后每条输出立即落盘。

    失败不抛：某些环境下 stdout 不可 reconfigure（如被重定向到不支持
    的对象），那不是致命问题，不该让整个程序起不来。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", line_buffering=True)
        except Exception:
            pass


# ── 目录（可配置：KB_DATA_DIR 指向你放数据的地方）──
PACKAGE_DIR = Path(__file__).parent      # 包目录 bili_digest/
HERE = PACKAGE_DIR.parent                # 项目根：数据、索引、模型都在这一层

# ── 导入方式 ──
#
# 项目曾按职责分 8 个子目录、用短名导入（`import rag_core`），靠本模块把那些
# 目录挂上 sys.path 才成立。代价是【同名模块互相覆盖】：解析顺序由 sys.path
# 决定，而 insert(0) 让顺序与书写顺序相反。实测踩到一次 ——`distill/expand.py`
# （查询的词面扩展）与 `retrieve/expand.py`（块的上下文展开）同名，四处
# import 全部命中后者，前者成了零调用的死模块。
#
# 现改为包内绝对导入（`from bili_digest.retrieve import rag_core`），唯一性由
# 包结构本身保证，不依赖挂载顺序。从源码树运行时，入口的 `__main__.py` 把
# 仓库根放进 sys.path 就够，不需要每个模块各自兜底。
#
# 代价：`python retrieve/retrieve.py` 这类直接跑法不再成立，
# 改成 `python -m bili_digest.retrieve.retrieve`。
DATA_DIR = Path(os.environ.get("KB_DATA_DIR") or HERE).expanduser()

# ── 数据库与索引 ──
DB = DATA_DIR / "knowledge.db"          # 主库（通用 schema）
VEC = DATA_DIR / "vectors.usearch"      # 向量索引（HNSW）
SHELF_DB = DATA_DIR / "shelf.db"        # 收藏夹同步库（bili_shelf 写入）
DIGEST_DIR = DATA_DIR / "bili-digest-out"   # 单视频采集输出

# ── 嵌入模型（可配置）──
# 默认 Qwen3-Embedding-0.6B-Q（1024 维）。
# 依据：同一批 433 组 LLM 判定，排序相关性 Spearman ρ：
#   bge-small-zh-v1.5      0.4346
#   Qwen3-Embedding-0.6B-Q 0.5777
#   Qwen 胜 269/423（64%），均值差 +0.1431，Wilcoxon z=9.27（显著）。
# 代价：查询编码约 1.0s/query；首次全量重建约 15~16 小时（batch=32 实测
# 0.237s/条 × 当前 235,419 条）。旧模型索引基线不能复用，必须 --rebuild。
EMBED_MODEL = os.environ.get("KB_EMBED_MODEL") or "Qwen/Qwen3-Embedding-0.6B-Q"
EMBED_DIM = int(os.environ.get("KB_EMBED_DIM") or 1024)

# ★ 嵌入截断上限（token）—— 单一真源，distill 与 retrieve 两侧共用。
#
#   为什么必须显式设（2026-11-25 实测）：Qwen3-Embedding 的 tokenizer
#   默认 truncation.max_length = 32768，等于不截断；而本项目文本块长度
#   中位数只有十几到几十字符，长尾能到几百。fastembed 又按批内最长 pad，
#   attention 是 O(seq²) —— 一条长文本就能把整批拖慢十几倍。
#
#   实测（500 条真实字幕，chunk=128, threads=8）：
#     不截断 104.3s / 4260 MB  →  截断 64  46.3s / 2404 MB
#   建 24 万条索引时，这个差距是「20 分钟」与「6 小时」的区别。
#
#   64 的依据：字幕行字符长度 min=2 / 中位=12 / max=234，
#   截断到 64 对绝大多数行零损失，而 seg 判定只看相邻句是否同段，前 64 token 足够。
EMBED_MAX_TOKENS = int(os.environ.get("KB_EMBED_MAX_TOKENS") or 64)
MODELS_DIR = DATA_DIR / "models"

# ── 晚交互重排缓存（可选功能，默认不启用）──
# 缓存 mLateOn 对每条 summary 的 token 级向量。存在时 retrieve 会用它重排 item 结果，
# 不存在时【完全跳过】—— 所以「不装模型也能跑」这条定位不被破坏。
# 实测（597 条 summary）：构建 91 秒、28.9 MB、查询期 +48 ms；
# 效果 MRR 0.8793→0.9767、top-1 81.5%→97.0%（n=200，符号检验 p=1.9e-8）。
# 构建命令：python kb.py lateon --build
LATEON_CACHE = DATA_DIR / "lateon_summary.npz"
LATEON_MODEL = os.environ.get("KB_LATEON_MODEL") or "lightonai/mLateOn"

# ── 按需 ASR（可选功能，默认不启用）──
# yt-dlp / faster-whisper 都是可选依赖（pip install "bili-digest[asr]"），
# 没装不影响任何既有功能 —— asr 模块在函数内延迟导入，缺了只在调用时报。
# 音频只是中转：转完即删（--keep-audio 才留），模型常驻在 MODELS_DIR/faster-whisper
# （small 约 480 MB，首次运行从 HF 镜像下载）。
ASR_AUDIO_DIR = DATA_DIR / ".cache" / "asr"
ASR_MODEL_DIR = MODELS_DIR / "faster-whisper"

# ── LLM（可配置）──
# 提炼与合成需要。默认给一个常见的服务，但**请按自己的情况改** ——
# 不想让内容出网就指向本地推理服务（如 vLLM / Ollama 的 OpenAI 兼容端点）。
LLM_BASE = os.environ.get("KB_LLM_BASE") or "https://api.deepseek.com/v1"
LLM_MODEL = os.environ.get("KB_LLM_MODEL") or "deepseek-chat"

# ── 第三方服务（可配置 / 可关）──
# 模型下载镜像（默认国内镜像；海外环境可设成官方 https://huggingface.co）
HF_ENDPOINT = os.environ.get("KB_HF_ENDPOINT") or "https://hf-mirror.com"
# 广告段数据（SponsorBlock 众包数据，免费无需登录；留空则跳过这一步）
AD_SERVER = os.environ.get("KB_AD_SERVER")
if AD_SERVER is None:
    AD_SERVER = "https://bsbsb.top"

# ── 平台（内部约定：加平台时在这里与 sources.py 各加一处）──
PLATFORM = "bilibili"

# 条目 URL 模板（拼 URL 只从这里取，不要在各模块写 f"https://..."）
URL_TEMPLATES = {
    "bilibili": "https://www.bilibili.com/video/{item_id}",
}


def item_url(platform: str, item_id: str) -> str:
    tpl = URL_TEMPLATES.get(platform)
    return tpl.format(item_id=item_id) if tpl else ""


def uid(platform: str, item_id: str) -> str:
    """生成条目 uid —— 转发到 core_schema，避免各模块自己拼 f'{platform}:{id}'"""
    from bili_digest.schema.core_schema import make_uid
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
        from bili_digest.adapters import sources as _src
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

    # ★ 先看项目自己的 _vault —— 此前它不在候选里，于是「找 vault」的函数
    #   找不到项目自己写的那个 vault，退到 Documents\Obsidian Vault。
    #
    #   实测（2026-11-02）：find_vault() 返回「用户 Documents 下的 Obsidian Vault」，
    #   而项目有 1271 篇写在仓库内的 _vault。
    #   那个 Documents 目录里 84 篇是 2026-10-14 一次试跑的残留 ——
    #   于是「用户以为的 vault」和「探测到的 vault」不是一个。
    #   判据不是「有 .obsidian」—— 那个只能由 Obsidian 首次打开时生成，
    #   内容全是 appearance.json / app.json / workspace.json 这类【配置】。
    #   程序伪造它有三种坏处：伪配置被当真配置读、升级时迁移格式认错、
    #   而且它根本不表达「这是笔记库」，只表达「有人用 Obsidian 打开过」。
    #   正确判据：B站/ 子目录存在且非空 —— 这是项目自己能判的。
    _own = Path(__file__).resolve().parent.parent / "_vault"
    _own_items = _own / "B站"
    try:
        if _own_items.is_dir() and any(_own_items.iterdir()):
            return str(_own)
    except OSError:
        pass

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
