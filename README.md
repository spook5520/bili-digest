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

## 每条摘要都标着它建立在什么之上

这是这个库最该先看的一个字段。同样的 200 字摘要，从**视频原话**提炼的和从**观众评论**
推的，可靠性差一个量级 —— 而它们读起来一模一样，光看摘要分不出来。

所以每个条目都有一个 `evidence_basis`：

| 值 | 含义 | 当前分布（1291 条） |
|:---|:---|:---|
| `mixed` | 有正文也有评论 | 82 条 |
| `comment-only` | 只有评论 —— 摘要从观众评论推的 | 791 条 |
| `none` | 什么素材都没有（空壳） | 418 条 |

**为什么要把这件事显式标出来**：`comment-only` 的链条是
「视频原话 → 观众用 AI 总结了一版 → 我们读评论提炼 → 你读到」。
三层传递，每一层都忠实地转述了它读到的东西，**所以没有任何一层会报错**。
不标出来，你会把「观众的理解」当成「视频的观点」。

补正文的办法见 [补字幕](#补字幕按需-asr)：B站的 AI 字幕是**视频发布一段时间后
才生成**的，所以入库太早会记成「无字幕」——重扫一遍接口就能补回相当一部分。

<details>
<summary><b>目录</b></summary>

- [每条摘要都标着它建立在什么之上](#每条摘要都标着它建立在什么之上)
- [它解决什么问题](#它解决什么问题)
- [安装](#安装)
- [快速开始](#快速开始)
- [配置](#配置)
- [用法](#用法) — [检索](#检索) · [抓取](#抓取) · [先重扫 B站 AI 字幕](#先重扫-b站-ai-字幕再考虑-asr) · [提炼](#提炼) · [维护](#维护) · [图谱与浏览](#图谱与浏览) · [导出](#导出)
- [它是怎么工作的](#它是怎么工作的)
- [闭环](#闭环产出反过来决定抓什么)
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

### 搜出来是什么样

```
$ kb search "卡塔兰数"

  混合检索 命中 8 条（top-k=8）
  语义贴近度 0.64 · 其中 8/8 条来自同一门《算法分析》课程

  [1] [视频原话 190:18] 作为生成函数的应用的典范接下来我们将看一下卡塔兰数
      这是一个在组合数学中具有重要意义的基本序列…
  [2] [视频原话 277:13] 随机二叉树的预期路径长度这是分析组合的推导…
      这些都是关于卡塔兰数我们知道的信息
  [3] [视频原话 203:26] 卡塔兰数是 1 除以 n 加 1 乘以 2n 选 n
      这是组合数学中最著名的数列之一
```

**时间戳是视频内的真实位置**（这条是 10 小时的 8 分P 课程，190:18 在第 5 个分P），
不是收藏时间，也不是估算。点进去能定位到**那一句话**，而不是「某条视频讲过这个」。

这条例子也说明了多分P 的处理：抓取、切段、索引都按分P 独立进行，
所以第 8 个分P 里讲的内容不会因为前 7 个分P 而丢失。

### 能问什么

不知道能问什么，就不会问。下面是**实际跑过、确实能命中**的问法：

| 问法 | 命中 |
|:--|:--|
| Frida 和 Xposed 在 hook 上有什么取舍 | 一份 Frida Hook 入门 · 一份 APP 逆向实操课 |
| Frida 怎么抓签名参数 | 同上两条 |
| 安卓内核编译常见错误怎么解决 | 一份覆盖多个内核版本的手动编译教程 · 一份内核项目介绍 |
| USB HID 协议怎么从零实现 | 一份基于国产 RISC-V 芯片的 HID 协议教程 |
| WASM 为什么比 JS 快 | 一份「浏览器里跑 C/C++」的讲解 · 一份 100 秒概述 |
| 计算机网络：考研速通和系统课差在哪 | 一小时速通 · 湖科大微课堂（946 分钟） |
| 系统学 Java 该看哪套课 | 一份 75 小时基础课 · 一份新版语言特性课 |
| 怎么用 DeepSeek 给收藏夹分类 | 花 4 分钱让 DeepSeek 分类 B 站收藏夹 |

**能命中的问法有个共同点：问题里带具体的产品名或专有名词** ——
Frida、BIOS、WASM、JavaSE、Flac、RISC-V 芯片型号。这些词真的在字幕或摘要里出现过。

反过来，纯抽象概念（「原型链」）、人物机构名、方法论问题通常搜不到。
**这不是检索坏了，是你的收藏里没有系统讲过那个** ——
库里「原型链」只有 12 个块、散落在 2 个条目里，且多是评论里的用户名。

想要「哪些视频讲过同一个话题」「我这两年一直在关注什么」「哪个 UP 讲得最全」这类
跨条目问题，用 `-g item` 或 `trends` / `browse`，不要用单条搜索硬找。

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

### 命令总览（42 个，按用途分组）

> 一张表回答「这个项目能做什么」。每个命令只写它**解决什么问题** —— 参数看 `kb <命令> --help`。

**入库**

| 命令 | 解决什么 |
|:--|:--|
| `fetch` | 抓单条/小批（字幕、弹幕、评论）；没有退避，别拿它批量 |
| `import` | 导入已抓好的 `bili-digest-out/` 目录 |
| `refine` | 重抓并按新提示词重提炼一条 |
| `discover` | 按关键词搜索并采纳进库（会先过积压护栏） |
| `adapter` | 看有哪些平台适配器（bilibili / YouTube / 知乎） |

**检索与阅读**

| 命令 | 解决什么 |
|:--|:--|
| `search` | 混合检索（向量 + 全文 + RRF），支持粒度/时间/观众过滤 |
| `expand` | 从命中块展开上下文（粗索引 → 细证据） |
| `asr` | 给没字幕的条目转写（按需、默认限 30 分钟） |

**提炼与产出**

| 命令 | 解决什么 |
|:--|:--|
| `derive` | LLM 提炼：摘要 / 要点 / 观众视角 / 主题 / 洞察 / 五维打分 |
| `synth` | 反刍合成：综述、矛盾点、待验证问题、行动项 |
| `note` | 导出 Obsidian 笔记 |
| `moc` | 为主题生成 MOC 枢纽笔记（Graph View 的星形中心） |
| `bases` | 生成 Obsidian Bases 视图（表格） |

**质量与维护**

| 命令 | 解决什么 |
|:--|:--|
| `health` | 库健康总览（10 项一致性，秒级，可当 CI 门禁） |
| `gaps` | 检索失败信号：零结果 / 重复查询 / 低分（只读 query_log） |
| `why` | 某条为什么是这个分级（因子分解） |
| `stats` | 计数统计（条目/块/索引规模） |
| `harvest` | 产出侧缺口：积压、薄主题、孤点 |
| `index` | 建/更新向量索引（`--rebuild` 回收孤儿） |
| `lateon` | 晚交互重排缓存（可选功能，默认不启用） |
| `weights` | 源权重：按反馈淘汰低质来源 |
| `retier` | 重新分级（`--apply` 才写库） |
| `selfheal` | 自愈：发现 → 计划 → 执行 → **复测**（默认只跑可逆动作） |

**系统与自主性**

| 命令 | 解决什么 |
|:--|:--|
| `status` | **统一状态视图**：整体怎么样、下一步该做哪一件（复用上述四个入口） |
| `budget` | 自主动作的预算与账本：今天它自己做了什么、超没超额度 |
| `gate` | 认识论分层：validated / provisional / reject（默认只读，写库要 `--apply --yes`） |

**个人使用（人的动作，不是系统的）**

| 命令 | 解决什么 |
|:--|:--|
| `question` | 问题池：长期想回答的问题（抓来的内容会自动对照） |
| `pick` | 记一次「采纳」—— 检索后哪条真的有用（唯一的真实反馈） |
| `mark` | 给条目打「重要」标记（影响评分的一维） |
| `annotate` | 「我的思考」批注双向同步 |
| `block` | 屏蔽库（UP / 关键词 / 分区） |
| `blocksuggest` | 屏蔽增强：从行为推断该屏蔽谁 |
| `quiz` | 从库里出题（主动回忆）；`--rate` 评分建立复习记录，`--due` 只出到期的 |
| `rot` | 知识腐烂检查：哪些结论该用新资料复核 |
| `weekly` | 每周简报：没被查过的、空壳、这周做什么 |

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

`--audience` 是观众反应（评论/弹幕）的总开关：默认 block 粒度含、item 粒度排除，
显式给了就覆盖两边。

**评论不是噪音**（观众常在评论里补充、纠错、给命令），但它的条数比字幕段高两个数量级，
会霸占 top-10 过半席位。`exclude` 换来的是更高的块级精度，代价是结果多样性略降。

#### 哪些块进检索池

字幕有两种粒度，**都不进池会互相挤**：

| 块类型 | 数量 | 进池 | 理由 |
|:---|---:|:---:|:---|
| `subtitle_seg` | 3,589 | ✓ | 正文，按语义边界切段 |
| `subtitle` | 80,000 | ✗ | 和 seg 重叠 **99%** —— 同一句话的第二种粒度，进池会把 seg 挤掉（实测：句级占 top-10 的 43.5%，含它的段只 7%） |
| `comment` | 152,263 | ✓ | 观众补充、纠错、给命令。默认入池，`--audience exclude` 可去掉 |
| `meta` | 930 | ✓ | 标题 + UP + 时长，1 条目 1 块 |

`subtitle` 仍留在库里：它做**时间定位**（`kb expand` 展开、时间戳跳转），只是不参与打分。
排除清单可用环境变量覆盖：`KB_EXCLUDE_KINDS="subtitle,danmaku"`，`""` 回到全都进池。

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

`batch_refine` 固定抓元数据 + 字幕 + 评论（不含弹幕：短视频常无字幕，而评论的信息
密度比弹幕稳），遇风控自适应冷却。

### 先重扫 B站 AI 字幕，再考虑 ASR

库里记着「无字幕」的条目，**过几周可能就有了**。

B站官方公告的原话是「**在稿件对观众发布一段时间后，算法若判定其无字幕，会自动为其添加字幕**」。
所以当天入库记成「无字幕」是正常的 —— 那不是抓取失败，是**抓得太早**。

判定一个条目现在有没有字幕，一个请求就够：

```
GET https://api.bilibili.com/x/player/wbi/v2?bvid=<BV>&cid=<cid>
→ data.subtitle.subtitles[]        每项含 lan / lan_doc / subtitle_url
  lan = "ai-zh"   B站自己的 ASR（中文）
  lan = "zh-CN"   UP 上传的字幕
  空数组          真没有
```

实测（1062 条「无字幕」条目逐条重扫）：**352 条有字幕，占 33%**，其中 344 条是 `ai-zh`。
`subtitle_url` 返回的 `body[]` 每项有 `from` / `to` / `content`，
正好是 `subtitle_seg` 切段需要的输入 —— 补回来能直接走现有链路。

补完之后重建段落（`--incremental` 只处理「有字幕、无段落」的条目）：

```bash
python -m bili_digest.distill.seg_boundary --build --keep-lines --incremental
python -m bili_digest index            # 段落变了必须重建索引
```

> **`--keep-lines` 别省**。不带它时 `subtitle` 原始行会被删掉，而它一旦被删，
> 下次全量重建就收集不到字幕 —— 段落会重建不出来。**这个操作曾经把 218 个条目
> 的段落砍到 22 个。**
>
> 也别用 `--uid` 列一长串条目：350 个 `--uid` 拼成的命令在 Windows 上超过 8191 字符
> 上限，会被静默截断成空列表，然后**走进全量分支把 8 万块字幕删掉**。

### 补字幕（按需 ASR）

```bash
python -m bili_digest asr --list                 # 有内容但没字幕的条目（按时长升序）
python -m bili_digest asr BVxxxxxxxxxx           # 转一条（默认只转前 30 分钟）
python -m bili_digest asr BVxxxxxxxxxx --dry     # 只看时长/估算/依赖，不下载不转写
python -m bili_digest asr BVxxxxxxxxxx --all     # 整条转（2 小时视频约 48 分钟）
```

默认引擎是 **SenseVoice**（`pip install "bili-digest[asr]"`，另需 `yt-dlp` + `ffmpeg`）。
CPU 上约 **3~6 倍实时**，模型 228 MB。相比 whisper small：更快、更小、专有名词识别更准。

想换回 whisper 有两种显式办法（都不是默认）：`engine="whisper"` 或 `KB_ASR_ENGINE=whisper`。

**默认限 30 分钟**，不做批量 —— 一条 2 小时的视频整条转写约 20~35 分钟机时。

转写产出写进 `subtitle_seg`，与实际字幕切出的段落块同一口径，
覆盖等级随之从「无字幕」变成「有字幕」，检索立刻能命中。
注意：转写只是补素材，之前基于「无字幕」提炼出的摘要已经过时，
需要的话再跑一次 `derive --uid ... --force`。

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
提炼覆盖、规模与可读性、抓取失败记录、重排缓存、表示一致性。全绿退出码 0，有 WARN 是 1，
有 FAIL 是 2，可直接当 CI 门禁。

其中「表示一致性」查的是「同一事实在两处存处是否对得上」—— 这一类问题**不报错**：

```
播放量   extras.play（旧抓取路径） vs extras.view（新路径）  -> 曾让 1175 篇读不到播放量
标签     extras.tags（47 条）vs tag 表（243 条目）           -> 覆盖差，不是值冲突
提示词片段 产出文件里的「条目 N」vs 库的实际值               -> 曾低报 3.6 倍
```

判据是**比例**：任一派生字段的「写出篇数 / 该有篇数」低于 90% 就 WARN。
每一处单独看都对，只有比例能发现。

### 已证否的实验

`bili_digest/quality/experiments.py` 登记了 5 个「看起来该接、实测后不该接」的模块：
查询扩展（共现与人工同义词表两版）、实体级忠实性检查、概率标定、图邻居加分。

每项给「做了什么 · 数字 · 结论 · 原模块名」。**代码已删，结论留着** ——
否则下一个人会重新造一遍、再测一遍，得到同一个否定结论。

### 图谱与浏览

```bash
python -m bili_digest graph --build                    # 建边（同 UP / 共享主题 / 双链）
python -m bili_digest browse --topic 检索增强生成       # 按主题浏览
python -m bili_digest trends --hot 30                  # 最近哪些话题被多个 UP 在讲
python -m bili_digest highlights <uid>                 # 哪段值得看（弹幕密度）
python -m bili_digest popularity --by play --top 10    # 哪个更值得看
```

`highlights` 用弹幕密度当「值不值得看」的信号 —— 观众在哪一刻发弹幕，就是在标注那一刻。

### 导出到 Obsidian

```bash
python -m bili_digest note --vault D:\\Obsidian --uid bilibili:BVxxxxxxxxxx
```

一篇笔记的段落顺序是**结论先行**（按「读到它的人需要什么」排，不按生成顺序）：

```
frontmatter      uid · title · author · duration · views · gen_* · evidence_basis
## 摘要          一句话结论
## 知识要点      3 条，每条带引文（无来源块时标 〔推〕）
## 章节          5~9 个时间戳 + 一句代表话（有正文的条目才有）
## 洞察
## 高赞评论      3 条
## 相关笔记      2 条 wikilink
## 复习          自测题（默认折叠）—— 放在最后，读过的人再测
## 我的思考      留白，给人写
```

`## 章节` 按相邻字幕段的**语义相似度骤降**切分（不是硬切 5 分钟），每组取最长的一段当代表句。
实测《一小时速通计算机网络》切成 8 章、间隔 9 分钟：分层模型 / 协议栈 / 滑动窗口 / CIDR / UDP / TCP 挥手 ——
顺序和一门课几乎一致。纯计算，零 LLM 调用。

几处是踩过坑之后改的，理由都不显然：

- **摘要在最前**（结论先行）。这一条曾经用过错的理由 —— 写的是「手机一屏约 20 行，
  要划 3~4 屏才知道讲什么」。那个理由假定「人从正文读笔记」，而实际入口是
  `_首页.md` → MOC → 单篇 —— 人很少从 1282 篇正文里逐篇翻。
  **保留这个顺序的真实理由只有一条：结论先行是通用原则，与入口无关。**
- **复习在最后**。「复习」按字面发生在读过之后。放前面等于让第一次打开的人先被考，
  而他还不知道这视频讲什么。
- **不写生成时间和页脚预算**。判据是：把这个字段的值抄到另一台机器上，它还有意义吗？
  「提炼于 2026-10-31」「笔记预算 200~750 字」换台机器就是废信息。
  protoc 生成的文件头部也**不写时间戳** —— 每次生成都改 mtime 会制造纯 diff 噪音。

vault 里还有一个 `_全部标签.md`：MOC 只收「成员 >= 3」的主题（101 个），
而实测 1701 个主题里 **89% 只有一个成员** —— 它们不是噪声，是「这张标签只描述了这一个视频」。
索引页把全部 1701 个按首字分组列出来，**主题可达率从 5.9% 变成 100%**。

vault 根目录的 `_首页.md` 是另一个入口：打开就看到库规模、最近入库、你问得最多的几个问题、
以及**「同一件事的多期」** —— 后者用图上的社区发现找出「讲同一件事的 2~4 条视频」
（68 个小组里 61 组有同 UP 或同批次边）。这是按 topic 归类**结构上做不到**的事：
topic 看的是词，社区看的是「谁和谁共享足够多的边」。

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

## 闭环：产出反过来决定抓什么

大部分工具是单向的：抓 → 提炼 → 存，存下来的不会再说话。这一层是反过来的那半。

```bash
kb question --add "我长期想搞清的一个问题"   # 登记长期问题
kb question --from-log                     # 从查询记录里发现「我反复在问什么」
kb harvest                                 # 从已有产出的结构反推：还缺什么
kb clues                                   # 从内容里提到的 BV 反推：你从没收藏但反复被指向的
kb selfheal                                # 体检发现的问题 → 生成动作 → 执行 → 复验
```

登记的问题会影响抓取顺序（`batch_refine --order value` 优先抓与问题相关的那批），
抓完再自动对照一遍，告诉你这批里有没有在回答你的问题。

`kb clues` 与 `kb harvest` 的区别值得说清：harvest 从**产出**反推（哪些主题块太薄），
clues 从**内容里提到的 BV 号**反推（评论、简介、字幕里出现的、但你从没收藏的）。
后者按来源分层——**第 1 层是 UP 自己在简介里引用的**（一部翻唱引的原曲、一期教程引的配套课），
这类引用天然是单次的，所以判据不能按「被提到几次」算。实测 523 个不在库的 BV 里，
第 1 层 130 个、观众评论里 389 个，混在一起等于没排。

**判断标准是「值得不值得」，不是「完不完整」**：`harvest` 会明确说出哪个缺口不该补 ——
补齐一个你不关注的薄主题，只是让图谱好看。

## 作为 MCP 服务

`python -m bili_digest.mcp.server` 让 AI 助手直接查这个库，不用你自己复制粘贴。

它给的不是「搜索框」，是**可引用的检索**：命中结果带 block id 与时间戳，
agent 可以先 `kb_search` 找、`kb_expand` 展开前后文、`kb_item` 取整条提炼、
`kb_related` 顺着图走，最后 `kb_annotate` 把结论写回笔记的「我的思考」。
一句话：让 agent 回答时能指认「这句话出自哪条视频的第几分钟」，而不是给一段无法核对的转述。

配置：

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
| `kb_annotate` | 读写「我的思考」批注（省略 text 为只读） |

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
