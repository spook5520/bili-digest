<a id="readme-top"></a>

<div align="center">

# bili-digest

**B站收藏 → 本地可检索的知识库**

字幕 · 弹幕 · 评论 → LLM 提炼 → 按内容搜索 · 跨条目综合 · 时间维度查询

<img src="https://img.shields.io/badge/Python-3.10%2B-3776ab?style=flat-square&logo=python&logoColor=white" alt="Python" />
<img src="https://img.shields.io/badge/Deps-4-2ea043?style=flat-square" alt="Deps" />
<img src="https://img.shields.io/badge/Offline-检索全程本地-6f42c1?style=flat-square" alt="Offline" />
<img src="https://img.shields.io/badge/License-MIT-blue?style=flat-square" alt="License" />

</div>

---

B站收藏夹只能按标题找。这个工具把每个视频的**字幕、弹幕、评论**抓下来，交给 LLM
提炼成结构化条目（摘要 · 要点 · 观众视角 · 主题词 · 洞察 · 评分），存进一个本地
SQLite —— 之后就能**按内容搜**。

```bash
pip install -e .
python -m bili_digest search "我收藏里有哪些视频讲过某个主题"
```

检索全程在本地跑（本地 ONNX 嵌入模型 + 全文索引，无网络调用）。只有抓取（B站 API）
和提炼（LLM 端点）会出网。**不需要 GPU，也不需要外部向量数据库。**

<details>
<summary><b>目录</b></summary>

- [它解决什么问题](#它解决什么问题)
- [安装](#安装)
- [快速开始](#快速开始)
- [配置](#配置)
- [用法](#用法) — [检索](#检索) · [抓取](#抓取) · [提炼](#提炼) · [维护](#维护) · [图谱与浏览](#图谱与浏览) · [导出](#导出)
- [它是怎么工作的](#它是怎么工作的)
- [闭环：让产出反过来决定抓什么](#闭环让产出反过来决定抓什么)
- [设计取舍](#设计取舍)
- [Roadmap](#roadmap)
- [作为 MCP 服务](#作为-mcp-服务)
- [数据来源](#数据来源)
- [许可与隐私](#许可与隐私)

</details>

## 它解决什么问题

| | 原生收藏夹 | 本工具 |
|:---|:---|:---|
| 找东西 | 只认标题 | **按内容**：说了什么、哪一句、谁的观点 |
| 跨条目 | 无 | 「哪些视频讲过同一个话题」· 矛盾点 · 综述 |
| 时间维度 | 按收藏时间排 | 热点 / UP 时间线 / 沉寂话题 / 谁最早讲 |
| 观众反应 | 看不到 | 弹幕密度（哪段值得看）· 高赞评论 |
| 数据归属 | 平台 | 本地 SQLite + 本地向量索引，可备份可迁移 |
| 给 AI 用 | 不支持 | MCP server，AI 助手直接查 |

## 安装

```bash
pip install -e .                        # 注册 kb / kb-mcp 两个命令
python -m bili_digest.quality.doctor    # 自检，会告诉你还缺什么
```

不想装也行，`python -m bili_digest <子命令>` 与 `kb <子命令>` 等价。

可选依赖按需装：

| 组 | 用途 |
|:---|:---|
| `.[login]` | 扫码登录（qrcode） |
| `.[review]` | 间隔重复排期（fsrs） |
| `.[tokenizer]` | 换切词引擎，省约 1.1 秒启动（cppjieba） |
| `.[mcp]` | MCP server（官方 SDK） |

## 快速开始

```bash
# 1. 建库并导入收藏夹（此时只有标题，还不能按内容搜）
python -m bili_digest init
python -m bili_digest.ingest.bili_shelf sync        # 收藏夹 → shelf.db
python -m bili_digest.ingest.import_collections     # shelf.db → knowledge.db

# 2. 抓内容 + 提炼（断点续跑；收尾自动切段并建索引）
python -m bili_digest.ingest.batch_refine --batch 20 --max 60

# 3. 按内容搜
python -m bili_digest search "你的问题"
```

首次搜索会下载嵌入模型（约 90MB），之后**离线可用**。

> **`--batch` 是每批条数，`--max` 才是本次总数** —— 不配 `--max` 会一直跑到队列空。

## 配置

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
<summary><b>全部可配置项</b></summary>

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

## 用法

### 检索

```bash
python -m bili_digest search "问题"                     # 块粒度，定位到具体某一句
python -m bili_digest search "问题" -g item              # 条目粒度（哪个视频），自动聚合 + 附摘要
python -m bili_digest search "问题" -g item --rerank     # 加晚交互重排（top-1 更高，慢约 5 秒）
python -m bili_digest search "问题" --fast               # 纯全文，不加载模型（2.2s → 1.8s，R@10 略降）
python -m bili_digest search "问题" --since 30d          # 时间过滤
python -m bili_digest search "问题" --deep               # 口语查询改写后再搜（多一次 LLM 调用）
python -m bili_digest search "问题" --audience exclude   # 只要内容本身，不混评论与弹幕
```

`--audience` 是观众反应（评论/弹幕）的总开关。两个粒度此前默认**不一致**
（block 含、item 排除），现已统一，不给就跟各自原默认。

一个实测值得记：原以为混进 top-10 的评论是噪音，量下来**不是**。350 条里短垃圾
（纯数字、「哈」、「好」）0 条，≥30 字的有信息内容占 68%，中位 40 字，甚至出现过
「【内容总结】本视频围绕 PDF 这一文件格式展开…」这种高质量总结型评论。

真正的结构问题是**席位分配**：

```
              占 top-10 席位     中位长度
comment        51%（350/684）    40 字
subtitle_seg   29%（197/684）   423 字
```

评论凭数据量霸占过半席位，而不是凭质量 —— 它的条数比字幕段高两个数量级。
`--audience exclude` 的收益，按**块级**的 context precision（RAGAS 口径）实测：

```
              默认 CP   只内容 CP    ΔCP        ΔnDCG
fragment      0.9143    0.9346     +0.0203    +0.0161
title         0.8050    0.8630     +0.0580    +0.0152   ← 超可检测下限，显著
```

ΔCP 比 ΔnDCG 大一个量级 —— 条目级指标一直在低估块级改动。治本仍要块级质量判据
（CARVE, arXiv 2606.13141 主张「模态与粒度该 per-chunk 决定」），现在至少有了能验证它的指标。

### 抓取

```bash
python -m bili_digest fetch BVxxxxxxxxxx            # 单条（默认抓字幕/弹幕/评论）
python -m bili_digest fetch bilibili:BVxxxxxxxxxx   # 平台前缀会被剥掉
python -m bili_digest fetch BVTestExample BVxxxxxxxxxx   # 一次多条
python -m bili_digest fetch BVTestExample --meta-only    # 只取元数据，不抓内容
```

> `--meta-only` 只写 `item` 表（标题 / 时长 / 封面），**不产生任何内容块** ——
> 这样建出来的条目检索不到，要等之后正常抓一次才有内容。

`fetch` 是**单条 / 小批**工具：没有条数上限参数，也不带风控退避。要批量就交给
`python -m bili_digest.ingest.batch_refine` —— 它才是有退避、断点续跑、边抓边提炼的入口。

素材选择（`meta` / `sub` / `dm` / `reply`）在 `ingest.fetcher` 层可用，但 `fetch`
子命令只暴露「全抓 / 只抓元数据」两态。`batch_refine` 固定用 `meta,sub,reply` ——
不含弹幕，因为短视频常无字幕，而评论的信息密度比弹幕稳。触发风控（HTTP 412）时
批处理自适应冷却，实测可连抓 60 条以上。

### 提炼

```bash
python -m bili_digest derive --limit 10    # 提炼 10 条（自动建索引）
python -m bili_digest refine BVxxxxxxxxxx  # 重抓并按新提示词重提炼
```

### 维护

```bash
python -m bili_digest health                      # 库健康总览（一个入口看全局，秒级）
python -m bili_digest health --full               # 加依赖自检与登录态（会出网）
python -m bili_digest.quality.check_index         # 深检：索引一致性 / 孤儿块 / 陈旧向量
python -m bili_digest.quality.kb_cov --library    # 覆盖率分级
```

`health` 把分散在各处的检查合成一张表：索引一致性、陈旧向量、关键词基线、切段完整性、
提炼覆盖、规模与可读性、抓取失败记录、重排缓存。全绿退出码 0，有 WARN 是 1，
有 FAIL 是 2，可直接当 CI 门禁。

> 为什么单列这个入口：检查器此前分散在四处，想知道整体状态得挨个跑再在脑子里拼，
> 而「拼起来」这一步没人做 —— 本项目真出现过某维度坏两周没被发现（关键词基线
> 只有读没有写，refresh 每次都走重建路径）。

### 图谱与浏览

```bash
python -m bili_digest graph --build                    # 建边（同 UP / 共享主题 / 双链）
python -m bili_digest browse --topic 检索增强生成       # 按主题浏览
python -m bili_digest trends --hot 30                  # 最近哪些话题被多个 UP 在讲
python -m bili_digest highlights <uid>                 # 哪段值得看（弹幕密度）
python -m bili_digest popularity --by play --top 10    # 哪个更值得看
```

`highlights` 用弹幕密度当「值不值得看」的信号 —— 观众在哪个时刻发弹幕，就是在标注
那个时刻。这与 VideoRAG（ACL 2025 Findings）的「视频帧选择」是同一件事：该文说
`not all frames are equally important`，挑最有信息量的子集；只是它用 LVLM 判帧，
这里用免费的观众注意力代替，不需要 GPU。

### 导出

```bash
python -m bili_digest note --vault D:\\Obsidian --uid bilibili:BVxxxxxxxxxx
```

<p align="right">(<a href="#readme-top">back to top</a>)</p>

## 它是怎么工作的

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
| `cli/` `mcp/` | 两个入口：命令行（`cli/commands/` 按职责分组）与 MCP server |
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

<p align="right">(<a href="#readme-top">back to top</a>)</p>

## 闭环：让产出反过来决定抓什么

大部分工具是单向的：抓 → 提炼 → 存。**存下来的东西不会再说话**。这一节是反过来的那半——
产出（笔记、图谱、问题池、使用记录）反过来告诉你「下一步该抓什么、哪个缺口不值得补」。

### 四个命令

```bash
kb question --add "我长期想搞清的一个问题"   # 登记（输出决定输入）
kb question --from-log                     # 从查询日志发现「你反复在问什么」
kb harvest                                 # 从产出结构反推缺口（而且会说「不该补」）
kb selfheal                                # 发现 → 动作 → 执行 → 验证
```

### 它怎么串起来

```
question --add              人登记长期问题
      ↓
batch_refine --order value  按「与问题相关」排抓取优先级，其次才是热度
      ↓
（抓取 → 提炼 → 切段 → 索引）
      ↓
agenda                      收尾自动对照：这批里有没有在回答你的问题
      ↓
harvest                     从结构反推：哪块该补、哪块不值得补
      ↓
selfheal                    health 报的 WARN → 生成动作 → 执行 → 复验
```

### `--order value`：输入服从输出

原来的抓取排序全是客观属性——`saved`（收藏时间）/ `hot`（播放量）/ `short`（时长）/
`empty`（块数）。**没有一条来自「我关心什么」**。

`value` 用同一套分词算每条标题与你登记的问题的命中词数，命中多的排前面，同分才比热度。
问题池为空时它会**明说退化了**，不会让你以为按兴趣排过。

### `question --from-log`：问题池的第三个来源

前两个来源都有局限：人手想（想不全）、LLM 从已有材料推（问不出「我该抓什么」，
因为它只看得见已抓到的）。第三个来源是**查询日志**——人反复在问什么，这是真实需求。

```
$ kb question --from-log
  12 次  <你反复问的第一个问题>
   7 次  <第二个>
   4 次  <第三个>
```

问一次可能是偶然（测试时连敲的也算），问三次以上才说明持续关注。纯泛词的查询
（去掉泛词后一个实词不剩的）会被滤掉。

### `harvest`：会说不的诊断

它不只会报缺口，**也会明确告诉你哪个缺口不值得补**：

```
[1] 先清积压      N 条空壳（占比）         → batch_refine --order empty
[2] 薄主题        N 个，但不建议补         → 忽略；想补先登记问题
[3] 可修的孤点     N 条                     → kb derive --limit N
[4] 孤点中的空壳   N 条                     → 归积压
[5] 独特内容       N 条                     → 忽略（本来就该孤）
[6]（参考）批注    N/M                     → 只是状态，不需要做什么
```

比如某个主题「差一条就到阈值」——**不补**。你只为它收藏了几条，说明本来就不太关注；
补到阈值唯一的后果是 MOC 里多一个看着立住的节点。**为了图谱好看而囤积，正是这个项目反对的事。**

判据只有一条：该主题与你登记的问题有没有交集。有才值得补。

### Obsidian 侧的两层

```bash
kb moc --vault <path>      # 主题枢纽笔记（写死的导航页，人读）
kb bases --vault <path>    # Bases 视图（可查询的数据视图，机器算）
```

MOC 给结构（主题 → 成员 → 相关主题互链），Bases 给筛法（按 `author` / `topics` /
`coverage` 分组着色）。两者叠加，Graph View 才有形状：
**视频互链 → 主题节点 → 主题之间**。`coverage` 那一维尤其直观——空壳会自己聚成一堆。

---

## 设计取舍

**不引入向量数据库。** 全部块（14 万）的向量塞进一个 usearch 索引，f16 量化后
182 MB，检索在 100ms 量级。换来的是零运维：没有服务要起、没有端口、备份就是复制文件。

**RRF 而不是加权求和。** 向量距离与 BM25 分数量纲不同，直接加权（`0.7*vec + 0.3*bm25`）
参数极难调。RRF 只看排名，`k=60`，无需校准。

**条目多样性配额。** 段落级检索会「局部化」—— 一个视频有多句沾边就把整屏占满。
配额限制同一视频的席位，实测 top-10 里的不同视频数从 3.5 升到 6.9，而 top-1 不变。

**关键词二部图按需物化。** 它是「词 × 块」的全量边（97 万行、占库 41%），但检索本身
不读它（IDF 读的是 `keyword.df`）。改成默认不建边后，库从 186 MB 降到 110 MB。
需要那三个能力（`kw_weight` / community / coherence）时说显式加 `--edges`。

**剥离注释发布。** 仓库里的代码带完整注释（解释为什么这么写），发布产物剥掉它们
（1081 → 793 KB）。注释是写给维护者的，不是给使用者的。

## Roadmap

按「值不值得做」排序，不是按「想不想做」：

| 状态 | 事项 | 说明 |
|:---|:---|:---|
| 进行中 | 抓取扩库 | 空壳条目还占近半。这是唯一同时提升检索质量与评估分辨率的变量 |
| 进行中 | 用起来 | 系统侧闭环已通，但人的那一格还是空的（问题池、批注、采纳都只有测试数据）。**功能不缺，缺真实使用** |
| 待做 | 块级质量判据 | 现在只有 kind 级权重与长度惩罚。CARVE（arXiv 2606.13141）主张「模态与粒度该 per-chunk 决定」，落地要先有块级评估集（已有 `CP@k` 指标，缺样本） |
| 待做 | 图增强接进检索 | `graph.expand` 只是「拿邻居」，缺打分函数与结构距离编码 —— 这是它收益低的原因（SubgraphRAG, ICLR 2025） |
| 观察 | int8 量化 | 能省 91 MB，代价约 1% 召回。但 1pt 落在现有评估的可检测下限附近，测不准，所以不动默认 |
| 不做 | AI 主动找视频 | 同类项目（dsh-bili-scroll 等）让 AI 每天刷一轮。**太烧 token**，且会鼓励囤积。本项目走反向：让产出告诉我们该补哪 |
| 不做 | Web UI / 多用户 / 云端同步 | 单人本地工具。加这些会带来运维与隐私面，而收益是别人用得上 |

<p align="right">(<a href="#readme-top">back to top</a>)</p>

## 作为 MCP 服务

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
| :--- | :--- |
| `kb_search` | 混合检索（向量 + 中文全文 + RRF），支持时间过滤 |
| `kb_item` | 条目详情：元数据 + 摘要/要点/主题/洞察/评分 + 批注 |
| `kb_related` | 图谱多跳扩展：同 UP / 共享主题 / 双链 |
| `kb_expand` | 按时间轴展开上下文（命中段前后各 2 块） |
| `kb_synthesize` | 横向合成：综述 / 矛盾点 / 待验证问题 / 行动项 |
| `kb_trends` | 时间维度：热点 / UP 时间线 / 沉寂 / 首发 |
| `kb_highlights` | 弹幕密度曲线，判「在叫好还是争论」 |
| `kb_popularity` | 按播放/点赞/弹幕排序 |
| `kb_stats` | 规模与覆盖统计 |

## 数据来源

四种 B站来源，统一写进 `shelf.db`，再由 `import_collections` 带进知识库：

```bash
python -m bili_digest.ingest.bili_shelf sync                  # 收藏夹
python -m bili_digest.ingest.bili_shelf toview                # 稍后再看
python -m bili_digest.ingest.bili_shelf seasons --up <MID>    # 某 UP 的视频合集
python -m bili_digest.ingest.bili_shelf articles --up <MID>   # 某 UP 的专栏
python -m bili_digest.ingest.import_collections               # 以上四种 → knowledge.db（幂等）
```

`python -m bili_digest import --digest <目录>` 是另一回事：它导入旧的
`bili-digest-out/` 单视频产物，不读 `shelf.db`。

## 许可与隐私

MIT，见 [LICENSE](./LICENSE)。

**凭据**由使用者显式提供，程序不扫描磁盘、不落盘、不进版本库。

**数据文件**（`knowledge.db` · `vectors.usearch` · `bili-digest-out/` · 笔记目录）
均不入版本库。
