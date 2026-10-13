<div align="center">

# bili-digest

**把 B站收藏变成本地可检索的知识库**

抓字幕 / 弹幕 / 评论 &nbsp;→&nbsp; LLM 提炼成结构化条目 &nbsp;→&nbsp; 按内容搜索

<img src="https://img.shields.io/badge/Python-3.10%2B-3776ab?style=for-the-badge&logo=python&logoColor=white" alt="Python" />
<img src="https://img.shields.io/badge/Deps-4-2ea043?style=for-the-badge" alt="Deps" />
<img src="https://img.shields.io/badge/Tests-105%20passing-success?style=for-the-badge" alt="Tests" />
<img src="https://img.shields.io/badge/License-MIT-blue?style=for-the-badge" alt="License" />

</div>

---

## 快速开始

```bash
pip install fastembed usearch jieba numpy     # 1. 装依赖
python doctor.py                              # 2. 自检（会告诉你还缺什么）
python kb.py init && python kb.py import      # 3. 建库并导入收藏
python kb.py fetch --limit 20                 # 4. 抓内容
python kb.py derive --limit 20                # 5. 提炼
python kb.py search "你的问题"                 # 6. 搜
```

> 首次检索或提炼会自动下载嵌入模型（约 90MB），之后检索离线可用。

## 配置

`python doctor.py` 会逐项检查依赖、数据目录、嵌入模型、索引、B站凭据、LLM 连通性，**每项失败都给修法**。也可以 `cp .env.example .env` 把配置写进文件。

**B站凭据**（抓收藏夹 / 弹幕 / 评论需要）

> 取法：浏览器登录 B站 → `F12` → `Application` → `Cookies` → `SESSDATA` 的值

```bash
export KB_BILI_SESSDATA=<你的 SESSDATA>       # 推荐
export KB_BILI_HIVE=/path/to/account.hive     # 或：客户端的登录态文件
python kb.py fetch --sessdata <值>             # 或：命令行临时用
```

**LLM**（提炼 / 合成需要）— 任何 OpenAI 兼容端点

```bash
KB_LLM_BASE=https://api.deepseek.com/v1
KB_LLM_MODEL=deepseek-chat
KB_LLM_KEY=<你的 key>
```

指向本地服务可让内容不出网：

```bash
KB_LLM_BASE=http://127.0.0.1:8000/v1          # vLLM
KB_LLM_BASE=http://127.0.0.1:11434/v1         # Ollama
KB_LLM_BASE=http://127.0.0.1:1234/v1          # LM Studio
KB_LLM_KEY=not-needed
```

<details>
<summary><b>全部可配置项</b></summary>

| 变量 | 默认 | 说明 |
| :--- | :--- | :--- |
| `KB_DATA_DIR` | 脚本目录 | 库 / 索引 / 模型 / 抓取产物 |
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
| `KB_CONTEXT_TARGET` | 脚本目录 `kb-context.md` | 提示词片段写入目标 |

</details>

## 用法

### 抓取

```bash
kb.py fetch --limit 20                 # 批量
kb.py fetch --uid bilibili:BVxxxx      # 单条
kb.py fetch --sources meta,sub         # 精简模式（省请求、降风控）
python refetch_blocks.py --check       # 找出抓过但漏了弹幕/评论的条目
python batch_refine.py                 # 批量全流程（断点续跑 + 自适应冷却）
```

### 提炼

```bash
kb.py derive --limit 20                       # 批量
kb.py derive --uid bilibili:BVxxxx --force    # 重提炼
kb.py derive --incremental                    # 只提炼素材有增长的条目
kb.py synth --report                          # 跨条目综述
```

产出字段：`摘要` `要点` `观众视角` `主题词` `洞察` `五维评分`。每条洞察带 `block_id`，可回查原文。

### 例行维护：素材增长

视频发布后弹幕评论会持续增长，这时想知道的不是「重新总结一遍」，而是**多了哪些观点**。
但增量提炼要先有人重抓 —— 而没人重抓时，库里的素材指纹不会变，于是永远「不需要增量」。

`grow.py` 补的就是这一步：

```bash
python grow.py                 # 只探测（一次 view 接口调用）列出哪些条目长了
python grow.py --apply         # 增长真的够了才重抓 + 增量提炼
python grow.py --min-growth 50 # 自定义增长门槛（默认 30 条）
```

它用**声明的计数变化**（`danmaku_count` / `reply_count`）判断，而不是「块数与计数的差距」——
后者会把抓取上限误判成漏抓（实测落库比例 4%~87% 不等，因为弹幕分段、评论分页都有上限）。
所以 `kb.py derive --incremental` 管「重抓之后怎么提炼」，`grow.py` 管「该不该重抓」。

增量产出存在 `growth` 字段里（`new_points` / `new_audience` / `new_insights` / `revisions`），
其中 `revisions` 是**对既有结论的修正** —— 这是「知识演进」的载体，
而不是把每个版本都堆在检索面上。

### 检索

**检索质量基线**（用条目自身信息造查询、期望命中自己，142 条样本）

```
档          仅向量      仅FTS       融合(RRF)
标题        88%/0.91   90%/0.90    95%/0.97
主题词      58%/0.66    5%/0.05     58%/0.66
摘要片段    70%/0.72    0%/0.00     70%/0.72
```

前一个是 R@1、后一个是 MRR。读法：
- **FTS 只在字面查询上有价值**（标题档 90%），语义查询完全靠向量。融合在字面档上比单路高 5~7pt。
- **主题词档的 58% 是诚实的上限**：对照组「标题词」（原文词）达 98%，说明检索没问题；
  而主题词与原文的字面重合度只有 19%（81% 是 LLM 的抽象概括，原文里没这些词），
  剩下的差距来自抽象概括与具体表述之间的语义距离，调不上去。
- `RRF_K=60` 照搬 Cormack 2009，这里实测扫过 K=1~200：**K≥10 的结果完全一致**，
  故保留 60（查了、没必要改、就不改）。


```bash
kb.py search "..."                # 块级（默认）：定位到哪句话
kb.py search "..." -g item        # 条目级：哪个视频
kb.py search "..." -g topic       # 主题级：按主题归组
kb.py search "..." --since 7d     # 时间过滤
kb.py search "..." --partitioned  # 分区链路
```

**检索完请顺手记一句「哪条有用」**：

```bash
kb.py pick 3                  # 采纳最近一次搜索的第 3 条
kb.py pick 3 --note "步骤清楚"  # 带一句为什么
kb.py pick --uid BVxxxx       # 直接指定条目
kb.py pick --list             # 看采纳记录与排名分布
python obs.py --report        # 含采纳分析：排序准不准、评分准不准
```

这是整个项目**唯一的真实反馈信号**。它同时说明两件事：
「这条确实对」与「它排在第几名」。有了它，两个此前只能靠主观判断的问题
才有据可依 ——

```
排名分布   top1 占比低 → 召回够但排序差，该调融合权重而不是加召回
评分对照   被采纳条目的均分 vs 全库均分
           → 正相关说明五维评分与实际有用的方向一致
           → 无差别说明评分与「有没有用」无关，那时它更该只做提示
```

### 分级与屏蔽

```bash
kb.py retier         # 重算分级（cache / knowledge / raw / discarded）
kb.py mark BVxxxx    # 标记「这条重要」（影响评分 0.20 的维度）—— 需再跑 retier 生效
kb.py blocksuggest   # 从已淘汰条目里建议屏蔽规则
```

**评分的定位：它是提示，不是门槛。**
五维评分（收藏 0.28 / 标记 0.20 / 密度 0.18 / 来源 0.14 / 质量 0.12 / 新鲜度 0.08）
给出一个保留价值分。**提炼不看档位、检索不看档位** ——
全库都能搜到、都能被提炼，不因为档位低而被排除在外。

唯一按档位收敛的是 Obsidian 导出：默认只导 `knowledge` + `raw`（79 条），
因为 vault 是「给人看的视图」，一次铺 353 篇会失焦。
想连冷门的也导出来看，用 `--tier cache` 或 `--all-tiers`：

```bash
kb.py note --all --vault <路径> --all-tiers   # 导出全部 353 条
kb.py note --all --vault <路径> --tier cache  # 只导 cache
```

这样定是有意的：评分**不可验证**（没有标签能说「这个分是对的」），
而本地存储便宜 —— 用不可靠的判据做不可逆的决定（比如「永久不导出」）不划算。
所以宁可保留一切，让检索与时间来决定价值。

评分理由会写进 `lifecycle.reason`（含各维度明细），
可以直接查「这条为什么低分」。

### 性能与规模

算法复杂度都实测过（不是估计），结论是**当前规模与 10 倍规模下都没有隐患**：

```
操作            复杂度                        实测（6 万块 / 353 条目）
检索            O(k log k)，k=candidate_k=128  343ms（瓶颈是模型加载，不是检索）
                —— 与库大小无关，只有索引查找 O(log n)
建边            Σ C(k,2)，有 max_pairs=400 闸门   5ms 建 440 条边
社区发现        O(m log n)                     261ms（90 节点）
素材指纹        每条 O(该条目块数)               0.35ms/条
```

最坏情况也稳：最大条目 3562 块时指纹计算 0.97ms。

**索引**：`content_block` 上最频繁的是组合查询（`item_uid + kind`，指纹/冗余度/分段都用），
由 `idx_cb_chars ON (item_uid, kind, LENGTH(text))` 覆盖 —— 它本来就是复合索引。
（另有一个单列 `idx_cb_item`、一个唯一索引 `idx_cb_hash` 用于去重。）

**10 倍规模**（60 万块 / 3530 条目）外推：检索仍常数级、建边被闸门限、
社区约 10~15 倍、其余线性 —— 都可接受。

### 输出

```bash
python obsidian_out.py                 # Obsidian 笔记（双链 + 批注同步）
python kb_mcp.py                       # MCP server（stdio）
python build_context_index.py --apply  # 提示词片段（供宿主自动加载）
```

<details>
<summary><b>接入 MCP 宿主</b>（Claude Desktop / Cursor / 任何 stdio 宿主）</summary>

```json
{
  "mcpServers": {
    "bili_kb": {
      "command": "python",
      "args": ["/absolute/path/to/kb_mcp.py"]
    }
  }
}
```

可用工具：`kb_search` `kb_item` `kb_related` `kb_synthesize` `kb_stats` `kb_annotate`

</details>

### 体检

```bash
python doctor.py           # 配置自检
python check_index.py      # 索引一致性 + 数据完整性抽查
python obs_selfrecall.py   # 检索鲁棒性观测
```

## 数据边界

| 环节 | 在 哪 | 说 明 |
| :--- | :--- | :--- |
| 抓取 | 出网 | B站 API |
| 存储 | **本地** | 单文件 SQLite + usearch 索引 |
| 检索 | **本地** | 本地 ONNX 嵌入模型，无网络调用 |
| 提炼 | 出网 | 条目原文（约 2000 字）发给 `KB_LLM_BASE` |

不想出网 → 把 `KB_LLM_BASE` 指向本地推理服务，或跳过提炼。

## 架构

| 概念 | 职责 | 主要模块 |
| :--- | :--- | :--- |
| **内容** | 原文与派生物统一进 `content_block` | `core_schema` `sources` `bili_digest` `seg_boundary` |
| **加工** | 判定、提炼、增量、合成 | `classify` `evidence` `extract` `synthesize` |
| **评分** | 六维评分 + 生命周期分级 | `score` `lifecycle` `source_weight` |
| **检索** | 混合检索 + 三种粒度聚合 | `rag_core` `partitioned_search` `retrieve` `temporal` |

配置集中在 `paths.py` · 来源注册表在 `sources.py` · 平台适配在 `adapters.py`

## 已知限制

| 限制 | 现状 |
| :--- | :--- |
| 数据密度 | 条目里约 1/4 有内容、1/6 有提炼 |
| 短文本相似度 | 中文任意两段余弦相似度都在 0.7~0.9，故用相对排名 + sigmoid 门控 |
| B站 AI 字幕会串轨 | 偶尔返回与本视频无关的字幕；已加跨度校验拦截（**但只拦长度不符的**，见下） |
| 字幕层 R@1 低于弹幕层 | 分区检索已缓解，未根治 |
| 评测集用合成查询 | 偏向字面匹配 |
| 平台仅 B站 | `adapters.py` 未在第二平台验证 |

### 串轨的一个未覆盖子情形（实测发现）

跨度校验（`bili_digest.py` 的源头校验：`跨度 > 时长×1.5` 或 `长视频覆盖 < 50%` 则丢弃）
只能拦住**长度不符**的串轨。当串来的是另一条**时长相近**的视频时，校验会放行。

实测样本（1/353）：某条目的数据内部分成两组彼此无关的内容 ——

```
标题 + UP ：【中字】夜之城的水之谜 + 翻译站类 UP     ← 一组
字幕 + 弹幕：「4年从研究生变打工人…事业编/央国企」+「绷/哈哈/爆了」← 另一组
两组时长匹配（1112s）→ 跨度校验通过
```

**能确定的**：有一组是错的。**不能确定**：是哪一组 —— 因为标题/UP 与字幕/弹幕
各自内部自洽。要判断只能出网核对真实元数据。

**为什么没有自动检测**：试了三种便宜判据，全部失败（详见下方「量尺」一节）。
根因是同一个 ——「两组内容是否在讲同一主题」需要理解，而词匹配与向量召回
只看到词汇/语义的局部重合，抓不到主题错配。

### 先查已有：两套评估工具的关系（别重复造）

项目里有两套检索评估工具，**它们不是重复，是难度递进** —— 这里写清楚，
免得再有人（包括我自己）造第三套：

```
obs_selfrecall.py   查询取自【库里已有字段】，零成本（40 条目 3.5s）
  原文    库内某条文本（字面相同）   → 基线，测「检索有没有坏」   R@1  90%
  摘要    LLM 生成过的 summary       → 语义检索                 R@1 100%
  主题词  topics 字段（极短意图）     → 模糊查询                 R@1  92%  ← 唯一未饱和
  洞察    insights 的 claim（判断句） → 观点反查内容             R@1 100%

rewrite_eval.py     查询由 LLM 生成【用户口吻的改写】，需调 LLM
  「用户不记得原话、只记得大意」     → 更难的一档，R@10 88% / MRR 0.775
```

**为什么两套都要**：obs_selfrecall 的摘要档 R@1 已是 100%（饱和），
测不出进一步改动的好坏；rewrite 档是为「饱和之后」准备的下一把尺子。

**为什么记这条**：这一段工作里我犯了三次同类的错，都是没查已有的东西就动手 ——
① 花一整轮「发现」字幕串轨（README 的已知限制里早写着）
② 用原文字幕当查询测召回，得出 R@1 100%（obs_selfrecall 里早标着原文档只是基线）
③ 造 rewrite_eval 时不知道 obs_selfrecall 存在

**规程**：动手前先 `grep` 相关文档与工具名，再决定做不做。

### 量尺：先复核，再相信（四次踩坑的教训）

这一整段工作里，有四次是**测量工具本身错了**，而不是被测的东西有问题：

| 次数 | 错的量尺 | 假象 | 真相 |
| :--- | :--- | :--- | :--- |
| 1 | 用 `argsort` 的下标当 `block_id` | Recall 0.0% | 索引口径不一致 |
| 2 | 把 `saved` 当布尔（它已是三值） | 两个算分实现差 0.14 | 语义漂移，消费者没跟上 |
| 3 | 把「四组取值结果相同」当成评估不足 | 以为要多跑样本 | 那个参数真的不敏感 |
| 4 | 标题关键词 vs 内容（三次换判据） | 3 条"错配"、53 条"全正常" | 同义/别名与开场白造成假阳性；向量召回又漏检 |

共同解法：**先手工复核几个样本，确认判据没在骗人，再相信它的统计结果。**
第 3 次尤其值得记 —— 它和「工具不对」的表象一样（都是"测不出"），
但处置相反：真不敏感该停止调参，工具不对该换指标。


### 抓取：233 条未抓的真实原因与处置（分层，不是全抓）

**原因**：不是「没抓过」，是 `refine:fetch` 被风控拦下 ——
`job_log` 里记着 `HTTP Error 412: Precondition Failed`（B站风控）。
抓取目录状态与此一致：不存在的 229 条、存在但空的 4 条。

**但这批不只是风控问题** —— 它们的素材本身就薄。对比弹幕量（提炼的主要素材）：

| | 弹幕量 |
| :--- | :--- |
| 未抓的 233 条 | 中位 9 · 均值 50 · 最多 349 · >1000 的 0 条 |
| 已抓的条目 | 弹幕块 2668 / 3062 / 3129 |

差两个数量级。所以处置该是**分层抓**：

```
弹幕 >200   16 条  ← 素材好，优先
弹幕 >50    63 条  ← 有素材
弹幕 >0    184 条  ← 中位只有 9，提炼产出有限
弹幕 =0     49 条  ← 抓了也提炼不出东西
```

**为什么用弹幕量分层**：实测「提炼能把无字幕条目变得可检索」——
有提炼无字幕的 30 条自召回 R@1 **100%**，有字幕的 30 条 R@1 97%。
所以「有素材 → 有可检索性」，而素材量的第一信号就是弹幕量。

**另外两件查出来的事**：
- 那 233 条**全部在收藏夹里** —— 不是噪声，是用户主动收藏的。
  （曾以为可按意图分层，查完发现分层结果只有一个：全都在收藏。）
- 「提炼 vs 不提炼」**测不了**：有字幕+有提炼 57 条、有字幕无提炼 0 条，
  提炼是全覆盖的，没有对照组。

## 依赖与借鉴

**直接依赖**：`fastembed` · `usearch` · `jieba` · `numpy`

**思路借鉴**（设计参考，代码自写）：

| 项目 | 借鉴 |
| :--- | :--- |
| [chonkie](https://github.com/chonkie-inc/chonkie) | 语义分段（按边界切，不按固定时间窗） |
| [LightRAG](https://github.com/HKUDS/LightRAG) | 图谱检索（同作者 / 共享主题边） |
| [bilibili-API-collect](https://github.com/SocialSisterYi/bilibili-API-collect) | B站接口文档 |
| [TLRKFXE/BiliShelf](https://github.com/TLRKFXE/BiliShelf) | 收藏夹同步的节流策略 |
| [unified-agent-memory](https://github.com/Noelune/unified-agent-memory) | 索引进提示词 + 工具查细节 |

**评估后未采用**：`bilibili-api`（缺 LICENSE）· `yutto`（GPL-3.0）· `bilix`（停更）· `ragflow`（需 Docker）· `txtai`（一体化框架）

## 许可与隐私

<table>
<tr><td width="120"><b>许可</b></td><td>MIT — 见 <a href="./LICENSE">LICENSE</a></td></tr>
<tr><td><b>凭据</b></td><td>由使用者显式提供（<code>--sessdata</code> / <code>KB_BILI_SESSDATA</code> / <code>KB_BILI_HIVE</code>），程序不扫描磁盘、不落盘、不进版本库</td></tr>
<tr><td><b>数据文件</b></td><td><code>knowledge.db</code> · <code>vectors.usearch</code> · <code>bili-digest-out/</code> · 笔记目录 — 均不入版本库</td></tr>
</table>
