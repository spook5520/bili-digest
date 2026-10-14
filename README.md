<div align="center">

# bili-digest

**把 B站收藏变成本地可检索的知识库**

抓字幕 / 弹幕 / 评论 &nbsp;→&nbsp; LLM 提炼成结构化条目 &nbsp;→&nbsp; 按内容搜索

<img src="https://img.shields.io/badge/Python-3.10%2B-3776ab?style=for-the-badge&logo=python&logoColor=white" alt="Python" />
<img src="https://img.shields.io/badge/Deps-4-2ea043?style=for-the-badge" alt="Deps" />
<img src="https://img.shields.io/badge/Tests-119%20passing-success?style=for-the-badge" alt="Tests" />
<img src="https://img.shields.io/badge/License-MIT-blue?style=for-the-badge" alt="License" />

**接手开发的话先看 [HANDOVER.md](HANDOVER.md)**——里面有本地独有的工具清单、未完成的线索、以及几条踩过的坑。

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

首次检索或提炼会自动下载嵌入模型（约 90MB），之后检索离线可用。

## 配置

`python doctor.py` 逐项检查依赖、数据目录、嵌入模型、索引、B站凭据、LLM 连通性。也可 `cp .env.example .env` 写入文件。

**B站凭据**（抓收藏夹 / 弹幕 / 评论需要）

最简单：扫码登录 —— 生成二维码、手机 B站 App 扫、凭证写进 `.env`

```bash
python qrlogin.py                     # 扫完自动写 .env（不进版本库）
```

也可以手动提供（三种任选）：

```bash
export KB_BILI_SESSDATA=<值>                   # 推荐
export KB_BILI_HIVE=/path/to/account.hive     # 或：客户端登录态文件
python kb.py fetch BVxxxx --sessdata <值>      # 或：命令行临时用
```

取 SESSDATA 的手动办法：浏览器登录 B站 → `F12` → `Application` → `Cookies` → `SESSDATA`

凭据查找顺序：`--sessdata` → `KB_BILI_HIVE` → `KB_BILI_SESSDATA` → `.env`（扫码写的那份）

**LLM**（提炼 / 合成需要）— 任何 OpenAI 兼容端点

```bash
KB_LLM_BASE=https://api.deepseek.com/v1
KB_LLM_MODEL=deepseek-chat
KB_LLM_KEY=<key>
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

依赖项：`meta` · `sub`（字幕）· `dm`（弹幕）· `reply`（评论）。触发风控时返回 HTTP 412，`batch_refine.py` 会按失败率自适应冷却。

### 提炼

```bash
kb.py derive --limit 20                       # 批量
kb.py derive --uid bilibili:BVxxxx --force    # 重提炼
kb.py derive --incremental                    # 只提炼素材有增长的条目
kb.py synth --report                          # 跨条目综述
```

产出字段：`摘要` `要点` `观众视角` `主题词` `洞察` `五维评分`。每条洞察带 `block_id`，可回查原文。

### 维护素材增长

`grow.py` 检测弹幕/评论的计数变化，决定是否重抓并按增量提炼。

```bash
python grow.py                 # 只探测（一次 view 接口调用），列出有增长的条目
python grow.py --apply         # 增长超过门槛才重抓 + 增量提炼
python grow.py --min-growth 50 # 门槛（默认 30 条）
```

判据用 `danmaku_count` / `reply_count` 的声明值，不用「块数与计数的差距」——后者会把抓取上限误判成漏抓。增量结果写入 `growth` 字段：`new_points` / `new_audience` / `new_insights` / `revisions`。

### 检索

```bash
kb.py search "..."                # 块级（默认）：定位到哪句话
kb.py search "..." -g seg         # 段级
kb.py search "..." -g item        # 条目级：哪个视频
kb.py search "..." -g topic       # 主题级：按主题归组
kb.py search "..." --since 7d     # 时间过滤
kb.py search "..." --partitioned  # 分区链路
kb.py search "..." --min-duration 300 --max-blocks 500   # 形式过滤
```

**质量基线**（用条目自身信息造查询、期望命中自己，142 条样本）

| 档 | 仅向量 | 仅 FTS | 融合 RRF |
| :--- | :--- | :--- | :--- |
| 标题 | 88% / 0.91 | 90% / 0.90 | 95% / 0.97 |
| 主题词 | 58% / 0.66 | 5% / 0.05 | 58% / 0.66 |
| 摘要片段 | 70% / 0.72 | 0% / 0.00 | 70% / 0.72 |

（前为 R@1，后为 MRR。对照组「标题词」98%，为主题词档的上限。）

融合参数：`RRF_K=60`（Cormack 2009），实测 K=1~200 中 K≥10 结果一致。

### 反馈

```bash
kb.py pick 3                  # 采纳最近一次搜索的第 3 条
kb.py pick 3 --note "步骤清楚"  # 带理由
kb.py pick --uid BVxxxx       # 指定条目
kb.py pick --list             # 采纳记录与排名分布
python obs.py --report        # 采纳分析：排序准度、评分与实际有用的相关性
```

`pick` 是项目唯一的真实反馈信号，同时记录「对」与「排第几名」。样本数低于 5 时排序调整不稳定，故提示门槛为 5。

### 分级与屏蔽

```bash
kb.py retier         # 重算分级（cache / knowledge / raw / discarded）
kb.py mark BVxxxx    # 标记「这条重要」（评分 marked 维度，权重 0.20）—— 需再跑 retier
kb.py blocksuggest   # 从已淘汰条目里建议屏蔽规则
```

六维评分（收藏 0.28 / 标记 0.20 / 密度 0.18 / 来源 0.14 / 质量 0.12 / 新鲜度 0.08）产出保留价值分，写入 `lifecycle.score`，各维度明细在 `lifecycle.reason`。

档位影响范围：

| 环节 | 是否看档位 |
| :--- | :--- |
| 检索 | 否 —— 全库可搜 |
| 提炼 | 否 —— 全库可提炼 |
| Obsidian 导出 | 是 —— 默认只导 `knowledge` + `raw` |

导出可放宽：

```bash
kb.py note --all --vault <路径> --all-tiers   # 全部
kb.py note --all --vault <路径> --tier cache  # 只导 cache
```

丢失条件（三者满足其一）：命中屏蔽库 · 分数低于 0.18 且存在可替代条目 · TTL 到期。`discarded` 只写标记，内容与向量不被删除；重算时按当前分数重新判定。

### 性能与规模

实测数据（6 万块 / 353 条目）：

| 操作 | 复杂度 | 实测 |
| :--- | :--- | :--- |
| 检索 | O(k log k)，k = candidate_k = 128 | 343ms（含模型加载） |
| 建边 | Σ C(k,2)，有 max_pairs=400 闸门 | 5ms 建 440 条边 |
| 社区发现 | O(m log n) | 261ms（90 节点） |
| 素材指纹 | 每条 O(该条目块数) | 0.35ms/条（最大条目 3562 块时 0.97ms） |

索引：`idx_cb_chars ON (item_uid, kind, LENGTH(text))` 覆盖指纹/冗余度/分段的组合查询；另有 `idx_cb_item`（单列）与 `idx_cb_hash`（唯一，去重）。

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
python check_index.py      # 索引一致性 + 数据完整性抽查 + 判定一致性
python check_index.py --fix
python obs_selfrecall.py   # 检索鲁棒性（四档查询）
python faithfulness.py     # 提炼忠实性（实体级：编造 / 覆盖 / 内部矛盾）
python audit.py            # 端到端审计
```

`faithfulness.py` 的三项读数（依据 Entity-level Factual Consistency, EACL 2021
与 Cross-Examination Framework, ACL 2026）：**Conformity**（提炼提到的实体是否
都在素材里）· **Coverage**（素材强调的实体被覆盖多少）· **Consistency**
（summary 与 key_points 是否互相矛盾）。当前：Conformity 0% 编造 · Consistency
0 处矛盾 · Coverage 6.7% 但**测不准**（简单实体判据会把用户 ID、弹幕 ID、
同词拼写变体也算成「该覆盖的」，做准需要 NER）—— 那项不做结论。

## 数据边界

| 环节 | 在哪 | 说明 |
| :--- | :--- | :--- |
| 抓取 | 出网 | B站 API |
| 存储 | **本地** | 单文件 SQLite + usearch 索引 |
| 检索 | **本地** | 本地 ONNX 嵌入模型，无网络调用 |
| 提炼 | 出网 | 条目原文（约 2000 字）发给 `KB_LLM_BASE` |

想让提炼也不出网：把 `KB_LLM_BASE` 指向本地推理服务，或跳过提炼。

## 架构

| 概念 | 职责 | 主要模块 |
| :--- | :--- | :--- |
| **内容** | 原文与派生物统一进 `content_block` | `core_schema` `sources` `bili_digest` `seg_boundary` |
| **加工** | 判定、提炼、增量、合成 | `classify` `evidence` `extract` `synthesize` |
| **评分** | 六维评分 + 生命周期分级 | `score` `lifecycle` `source_weight` |
| **检索** | 混合检索 + 四种粒度聚合 | `rag_core` `partitioned_search` `retrieve` `temporal` |

配置集中在 `paths.py` · 来源注册表在 `sources.py` · 平台适配在 `adapters.py`

## 已知限制

| 限制 | 现状 |
| :--- | :--- |
| 数据密度 | 条目里 31% 有内容、33% 有提炼（声明曾写「1/4 有内容、1/6 有提炼」，与实测不符） |
| 文本相似度分布 | 实测（1770 对）：min 0.23 · 中位 0.46 · max 0.82；同类之间中位 0.36~0.60，跨类 0.34。声明曾写「任意两段都在 0.7~0.9，故用相对排名 + sigmoid 门控」—— 那个区间不成立（可能来自同视频内的样本），因此分区检索 min_sim 门控的依据需重新审视 —— 实测两组【重叠】（有内容 0.636~0.846 / 无内容 0.517~0.756），没有任何阈值能完全分开；当前 0.72 误丢 2 条有内容的、误留 1 条无内容的，改 0.65 同样总量。所以它的作用是挡掉明显不相关的，边界误判是固有代价（不再调这个值） |
| B站 AI 字幕会串轨 | 偶尔返回与本视频无关的字幕；已加跨度校验拦截（只拦长度不符的，时长相近的会放行） |
| 层间自召回差异 | 用块自身文本查它自己：subtitle_seg 100% / subtitle 95% / comment 95% / danmaku 50%（info_len ≥ 8 的样本）。弹幕低不是检索缺陷 —— 它是对内容的反应而非内容本身，语义指向性弱，会命中语义相近的其它弹幕；而用户不会拿弹幕原文当查询 |
| 评测集 | 已有三档：合成查询（bench3，偏向字面匹配）· 库内文本自召回（obs_selfrecall，四档）· 改写查询（rewrite_eval，用户口吻）。前两档已饱和（摘要档 R@1 100%），改写档仍有分辨力（R@10 88% / MRR 0.775） |
| 半角/全角与拼音 | 未做归一化匹配。向量检索能覆盖部分同音近形错误（实测 5 例中 3 例命中同一条：「鸡踢诶」≡GTA、「叶之城」≡夜之城、「静态变亮」≡静态变量），但对音译外来词（「浮里达」≡Frida，汉字与拉丁字母跨脚本）与部分同音字（「光克机」≡光刻机）不覆盖 |
| 平台仅 B站 | `adapters.py` 未在第二平台验证（无法在无第二平台时验证，此项保持） |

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
