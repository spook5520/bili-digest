<div align="center">

# bili-digest

**把 B站收藏变成本地可检索的知识库**

字幕 · 弹幕 · 评论 → LLM 提炼 → 按内容搜索 · 跨条目综合 · 时间维度查询

<img src="https://img.shields.io/badge/Python-3.10%2B-3776ab?style=for-the-badge&logo=python&logoColor=white" alt="Python" />
<img src="https://img.shields.io/badge/Deps-4-2ea043?style=for-the-badge" alt="Deps" />
<img src="https://img.shields.io/badge/License-MIT-blue?style=for-the-badge" alt="License" />

</div>

---

B站收藏夹只能按标题找。这个工具把每个视频的**字幕、弹幕、评论**抓下来，交给 LLM
提炼成结构化条目（摘要 · 要点 · 观众视角 · 主题词 · 洞察 · 评分），存进一个本地 SQLite
—— 之后就能**按内容搜**。

```bash
python -m bili_digest search "我收藏里有哪些视频讲过某个主题"
python -m bili_digest search "这句话是哪个视频里讲的"      # 定位到具体某一句
python -m bili_digest trends --hot 30                     # 最近哪些话题被多个 UP 在讲
python -m bili_digest trends --author <名字>               # 某个 UP 的更新节奏
python -m bili_digest highlights <uid>                    # 这条视频哪段值得看（按弹幕密度）
python -m bili_digest popularity --by play                # 哪个视频更值得看
```

检索全程在本地跑（本地 ONNX 嵌入模型 + 全文索引，无网络调用）。只有抓取（B站 API）
和提炼（LLM 端点）会出网。**不需要 GPU，也不需要外部向量数据库** ⚡

## 📦 安装

```bash
pip install -e .                 # 装进当前环境，同时注册 kb / kb-mcp 两个命令
python -m bili_digest.quality.doctor   # 自检，会告诉你还缺什么
```

不想装也行，`python -m bili_digest <子命令>` 与 `kb <子命令>` 等价。
可选依赖按需装：`.[login]` 扫码登录、`.[review]` 间隔重复排期、
`.[tokenizer]` 换切词引擎（省约 1.1 秒启动）、`.[mcp]` MCP server。

## 🚀 快速开始

```bash
# 1. 建库并导入收藏夹（此时只有标题，还不能按内容搜）
python -m bili_digest init                                 # 建库（含 FTS）
python -m bili_digest.ingest.bili_shelf sync                  # 收藏夹 → shelf.db
python -m bili_digest.ingest.import_collections               # shelf.db → knowledge.db

# 2. 抓内容 + 提炼（断点续跑；收尾自动切段并建索引）
python -m bili_digest.ingest.batch_refine --batch 20 --max 60

# 3. 按内容搜
python -m bili_digest search "你的问题"
```

首次搜索会下载嵌入模型（约 90MB），之后 🔒 **离线可用**。

> 💡 `--batch` 是**每批**条数，`--max` 才是本次总数 —— 不配 `--max` 会一直跑到队列空。

## ⚙️ 配置

两项凭据，写进 `.env` 或设为环境变量。

```bash
# B站登录态（抓内容需要）—— 推荐扫码，凭证自动写 .env
python -m bili_digest.ingest.qrlogin

# LLM 端点（提炼需要）—— 任何 OpenAI 兼容端点都行
KB_LLM_BASE=https://api.deepseek.com/v1
KB_LLM_MODEL=deepseek-chat
KB_LLM_KEY=<key>
```

指向本地推理服务即可让内容完全不出网（vLLM `127.0.0.1:8000/v1`、Ollama
`127.0.0.1:11434/v1`、LM Studio `127.0.0.1:1234/v1`，此时 key 随便填）。

<details>
<summary>全部可配置项</summary>

| 变量 | 默认 | 说明 |
| :--- | :--- | :--- |
| `KB_DATA_DIR` | 项目根 | 库 / 索引 / 模型 / 抓取产物 |
| `KB_BILI_SESSDATA` | — | B站登录态 |
| `KB_BILI_HIVE` | — | 客户端登录态文件（能拿到 DedeUserID） |
| `KB_LLM_BASE` | `https://api.deepseek.com/v1` | LLM 端点 |
| `KB_LLM_MODEL` | `deepseek-chat` | 模型名 |
| `KB_LLM_KEY` | — | API key |
| `KB_EMBED_MODEL` | `BAAI/bge-small-zh-v1.5` | 换模型须同时改维度并 `--rebuild` |
| `KB_EMBED_DIM` | `512` | 嵌入维度 |
| `KB_HF_ENDPOINT` | `https://hf-mirror.com` | 模型下载镜像 |
| `KB_AD_SERVER` | `https://bsbsb.top` | 广告段数据源，留空则跳过 |
| `KB_VAULT` | 自动浅扫 | Obsidian vault 路径 |
| `KB_CONTEXT_TARGET` | 项目根 `kb-context.md` | 提示词片段写入目标 |

</details>

## 📖 用法

### 抓取

```bash
python -m bili_digest fetch BVxxxxxxxxxx                       # 单条（默认抓字幕/弹幕/评论）
python -m bili_digest fetch bilibili:BVxxxxxxxxxx              # 两种写法都认（平台前缀会被剥掉）
python -m bili_digest fetch BVTestExample BVxxxxxxxxxx         # 一次多条
python -m bili_digest fetch BVTestExample --meta-only          # 只取元数据，不抓内容
```

> ⚠️ `--meta-only` 只写 `item` 表（标题 / 时长 / 封面），**不产生任何内容块** ——
> 这样建出来的条目检索不到，要等之后正常抓一次才有内容。

`fetch` 是**单条 / 小批**工具：没有条数上限参数，也不带风控退避。
要批量就交给 `python -m bili_digest.ingest.batch_refine` —— 它才是有退避、
断点续跑、边抓边提炼的入口（见上一节）。

素材选择（`meta` 元数据 · `sub` 字幕 · `dm` 弹幕 · `reply` 评论）在
`python -m bili_digest.ingest.fetcher` 层可用，但 `fetch` 子命令只暴露
「全抓 / 只抓元数据」两态。`batch_refine` 固定用 `meta,sub,reply` —— 不含弹幕，
因为短视频常无字幕，而评论的信息密度比弹幕稳。触发风控（HTTP 412）时批处理
自适应冷却，实测可连抓 60 条以上。

### 提炼

```bash
python -m bili_digest derive --limit 20                # 批量
python -m bili_digest derive --uid bilibili:BVxxxx     # 单条
```

产出摘要 / 要点 / 观众视角 / 主题词 / 洞察 / 五维评分。

### 检索

```bash
python -m bili_digest search "问题"                     # 默认块粒度，定位到具体某一句
python -m bili_digest search "问题" --granularity item   # 条目粒度（哪个视频），自动聚合 + 附摘要
python -m bili_digest search "问题" -g item --rerank     # 同上，再加晚交互重排（top-1 更高，但慢约 5 秒）
python -m bili_digest search "问题" --fast               # 纯全文检索，不加载嵌入模型（2.2 秒 → 1.8 秒，R@10 略降）
python -m bili_digest search "问题" --since 30d          # 时间过滤
python -m bili_digest search "问题" --deep               # 口语查询改写后再搜（多一次 LLM 调用）
python -m bili_digest search "问题" --audience exclude      # 只要内容本身，不混评论与弹幕
python -m bili_digest search "问题" -g item --audience include   # 条目粒度纳入观众反应
```

`--audience` 是观众反应（评论/弹幕）的总开关。两个粒度此前默认**不一致**：
block 粒度含、item 粒度排除，而 item 那个开关没暴露到 CLI —— 现在统一了，
不给就跟各自原默认。

一个实测值得记：原以为混进 top-10 的评论是噪音，量下来**不是**。350 条里
短垃圾（纯数字、「哈」、「好」这类）0 条，≥30 字的有信息内容占 68%，中位 40 字，
甚至出现过「【内容总结】本视频围绕 PDF 这一文件格式展开…」这种高质量总结型评论。

所以「按 kind 一刀切排除」是过度简化。真正的结构问题是**席位分配**：

```
              占 top-10 席位    中位长度
comment        51%（350/684）   40 字
subtitle_seg   29%（197/684）  423 字
```

评论凭数据量（9.9 万条 vs 字幕段 2775 条）霸占了过半席位，而不是凭质量。

`--audience exclude` 的收益，按**块级**的 context precision（RAGAS 口径）实测：

```
              默认 CP   只内容 CP    ΔCP        ΔnDCG
fragment      0.9143    0.9346     +0.0203    +0.0161
title         0.8050    0.8630     +0.0580    +0.0152   ← 超可检测下限，显著
```

注意 ΔCP 比 ΔnDCG 大一个量级 —— 说明条目级指标一直在低估块级改动。
治本仍是块级质量判据（CARVE, arXiv 2606.13141 主张「模态与粒度该 per-chunk
决定」），现在至少有了能验证它的指标。

### 维护

```bash
python -m bili_digest health                      # 库健康总览（一个入口看全局，秒级）
python -m bili_digest health --full               # 加依赖自检与登录态（会出网）
python -m bili_digest.quality.check_index         # 深检：索引一致性 / 孤儿块 / 陈旧向量
python -m bili_digest.quality.kb_cov --library    # 覆盖率分级
python -m bili_digest graph                       # 知识图谱（同 UP / 共享主题 / 双链）
```

`health` 把分散在各处的检查合成一张表：索引一致性、陈旧向量、关键词基线、
切段完整性、提炼覆盖、规模与可读性、抓取失败记录、重排缓存。全绿退出码 0，
有 WARN 是 1，有 FAIL 是 2，可以直接当 CI 门禁。

为什么单列这个入口：检查器此前分散在四处，想知道整体状态得挨个跑再在脑子里拼，
而「拼起来」这一步没人做 —— 本项目真出现过某个维度坏了两周没被发现（关键词
基线只有读没有写，refresh 每次都走重建路径）。

### 速度

| 场景 | 感受 |
|---|---|
| `python -m bili_digest stats` | 秒内 |
| `python -m bili_digest search` | 数秒（冷启动的大头是模型与词典加载） |
| `python -m bili_digest search -g item --rerank` | 十余秒 |
| 常驻进程内的单次检索 | 百毫秒内 |
| 全量重建索引 | 一刻钟上下 |

**冷启动的大头不是检索，是模型与词典加载。**
所以 `python -m bili_digest.mcp.server` 那种常驻进程会把这两笔摊掉，之后每次只要几十毫秒；
而 CLI 每跑一次都得重付——这就是下面「重排按场景默认不同」的原因。

### 可选：晚交互重排（按场景默认不同）

条目粒度默认按 RRF 融合名次排序，那反映的是「两路排名的融合」，不反映语义。
装上晚交互重排后，会把候选按 token 级匹配重新排序：

```
                     R@10    top-1    MRR
默认（RRF 名次）      98.0%   81.5%   0.8793
晚交互重排            98.5%   97.0%   0.9758
```

代价是**多下 1.25 GB 模型**、**一次 76 秒的缓存构建**（28.9 MB），以及**冷启动多约 5 秒**
（加载那 1.25 GB 模型——实测 `item` 粒度首次 1.44 秒 → 6.49 秒）。

所以它**按场景默认不同**：

- **MCP 服务端**（`python -m bili_digest.mcp.server`，常驻进程）：**默认开启** —— 模型只加载一次，之后每次 +48 ms。
- **CLI**（`python -m bili_digest search`，每次冷启动）：**默认关闭** —— 要精度就显式加 `--rerank`。

不装模型完全不影响使用。

```bash
python -m bili_digest lateon --build    # 构建缓存（首次会下模型）
python -m bili_digest lateon            # 查看状态
python -m bili_digest lateon --build --force   # 强制重建
```

构建完成后 `python -m bili_digest search` 与 MCP 的 `kb_search` 自动启用，无需改配置。
缓存指纹对新增/删除/改写敏感，过期后 `python -m bili_digest lateon` 会提示重建。

### 复习：间隔重复（可选）

`quiz` 默认随机抽题。接上 FSRS 后可以按遗忘曲线出题：

```bash
python -m bili_digest.distill.quiz --rate     # 揭晓后给四档评分（1忘记/2困难/3记得/4轻松）
python -m bili_digest.distill.quiz --due      # 只出到期的题
```

实测按计划连续评「记得」的间隔：**10 分钟 → 2 天 → 10 天 → 41 天**。
需要 `pip install fsrs`（可选依赖）；不装时 `--rate` 只提示一句，不影响出题。
评分记录写在 `quiz_card` / `quiz_log` 两张表里，可随时删掉重来。

## 🏗️ 它是怎么工作的

```
收藏夹 / 稍后再看 / 合集 / 专栏
        │  bili_shelf sync          （只拿标题与元数据）
        ▼
    shelf.db ──import_collections──▶ knowledge.db
                                       ▲
B站 API ──fetcher──▶ raw.sqlite ──refine┘   抓取 + 入库 + 打分分档
                    │
                    └─ LLM 提炼 ─▶ 摘要/要点/主题/洞察/评分 ─▶ 切段 ─▶ 索引
                                                              │
                                          search / MCP ◀───────┘
```

两个库分工：`shelf.db` 存「我收藏了什么」（来自 B站，可重新同步），
`knowledge.db` 存「内容讲了什么」（抓取 + 提炼的产物，不可重建）。

代码收在单一包 `bili_digest/` 下，按职责分层：

| 目录 | 职责 |
| :--- | :--- |
| `cli/` `mcp/` | 两个入口：命令行与 MCP server |
| `schema/` | 通用 schema（平台无关）与 uid 约定 |
| `adapters/` | 平台适配：B站 / YouTube / 知乎 |
| `ingest/` | 抓取、入库、批量编排、迁移 |
| `distill/` | LLM 提炼：摘要 / 要点 / 主题 / 洞察 / 评分 |
| `retrieve/` | 检索内核：向量 + 全文 + RRF 融合 + 重排 |
| `graph/` | 知识图谱边（同 UP / 共享主题 / 双链） |
| `output/` | Obsidian 导出、提示词索引 |
| `quality/` | 体检与诊断 |
| `tools/` | 标定、评估、实验 |
| `paths.py` | 路径与配置的唯一来源 |

## 🎛️ 设计取舍

每条都有实测依据，不是偏好。

**为什么嵌入用 `bge-small-zh-v1.5` 而不是更大的模型**

实测它优于 `bge-base`（R@1 86.0% vs 83.0%）与 `Qwen3-Emb-0.6B`，且编码快 2 倍。
榜单（C-MTEB Retrieval）测的是「短 query → 长文档」，而本库是「短文本块互匹」——
**场景不同，榜单排名在这里是反向的**。

**为什么两路融合用等权 RRF**

```
配置              R@10   top-1      MRR
默认等权          98.7%   98.0%   0.9822
加权（w_vec=0.35） 96.0%   95.3%   0.9556   <- 连单路都不如
单路（不融合）      96.7%   96.0%   0.9622
```

外部印证：*Cross-Validated Weighted RRF*（arXiv 2608.02112）在 14,500 条查询上做十折
交叉验证搜索融合权重，结论是「留一数据集选择每次都选等权」。

**为什么不用 BGE-M3**

1. `fastembed` 不支持（官方支持列表里没有，相关 issue 仍开着）——而整套嵌入链路都建在它上面；
2. 它是 568M / 1024 维，比 `bge-base` 还大 5 倍，而本项目实测**更大的模型反而更差**；
3. 它的三个能力与现有分工**重叠而非互补**：dense 有 `bge-small`、sparse 有 FTS5、
   colbert 有 `mLateOn`——后者可以按需关掉，而 568M 是常驻。

**为什么 `LITERAL_BOOST` 是 2.0 而不是别的数**

因为**它只有开/关两态**。它是乘性因子，乘任何正数都保持排序不变，实测
`1.0 / 1.5 / 2.0 / 3.0` 的 R@10 完全一样（block 粒度 97.3%，item 粒度 98.7%）；
只有乘 0 才会让排序崩（block 36.0%，item 70.7%）。

## 🧩 作为 MCP 服务

`python -m bili_digest.mcp.server` 让 AI 助手直接查这个库，不用你自己复制粘贴：

```json
{
  "mcpServers": {
    "bili_kb": {
      "command": "python",
      "args": ["-m", "bili_digest.mcp.server"],
      "cwd": "D:/path/to/bili-digest"
    }
  }
}
```

| 工具 | 用途 |
|---|---|
| `kb_search` | 混合检索，支持时间过滤与粒度选择 |
| `kb_item` | 取条目详情：元数据 + 摘要/要点/主题/洞察/评分 + 人的批注 |
| `kb_related` | 图谱多跳扩展 |
| `kb_synthesize` | 横向合成：综述 / 矛盾点 / 待验证问题 / 行动项 |
| `kb_trends` | 时间维度：热点 / UP 时间线 / 沉寂 / 首发 |
| `kb_highlights` | 弹幕密度曲线，判「在叫好还是争论」 |
| `kb_popularity` | 按播放/点赞/弹幕排序 |
| `kb_stats` | 规模与覆盖统计 |

## 🗂️ 数据来源

四种 B站来源，统一写进 `shelf.db`，再由 `import_collections.py` 带进知识库：

```bash
python -m bili_digest.ingest.bili_shelf sync                  # 收藏夹
python -m bili_digest.ingest.bili_shelf toview                # 稍后再看
python -m bili_digest.ingest.bili_shelf seasons --up <MID>    # 某 UP 的视频合集
python -m bili_digest.ingest.bili_shelf articles --up <MID>   # 某 UP 的专栏
python -m bili_digest.ingest.import_collections               # 以上四种 → knowledge.db（幂等）
```

`python -m bili_digest import --digest <目录>` 是另一回事：它导入旧的 `bili-digest-out/` 单视频产物，
不读 `shelf.db`。

## 📄 许可与隐私

MIT，见 [LICENSE](./LICENSE)。

**凭据**由使用者显式提供，程序不扫描磁盘、不落盘、不进版本库。

**数据文件**（`knowledge.db` · `vectors.usearch` · `bili-digest-out/` · 笔记目录）
均不入版本库。
