# 架构决策记录

这份文档补的是一条一直没写的欠账：**存储层为什么是 SQLite**。
代码里已经有 8 处带实测数据的选型理由（集中在 `rag_core.py` 1-30 行），
但存储层的根决策——单文件、无服务、WAL 并发、FTS5 同库——全部由它决定，却零处讨论。

---

## 一、为什么是 SQLite，不是 PostgreSQL

### 「因为更适配 Python」这个理由不成立

`psycopg2` / `asyncpg` 在 Python 里同样成熟，Django / SQLAlchemy / FastAPI 生态
全都把 PG 当一等公民。这个说法把「生态习惯」当成了「技术优势」。

### 真正的理由：它竞争的对象是 `fopen()`

SQLite 官方文档第一段：

> SQLite does not compete with client/server databases. **SQLite competes with `fopen()`.**
> Client/server engines strive to implement a **shared repository of enterprise data**;
> SQLite strives to provide **local data storage for individual applications and devices**.

PG 是一个**服务**（要部署、要连、要管、要备份、要升级）；SQLite 是一个**文件**
（open 它、read/write 它、复制它）。按实际收益排序：

```
① 零运维       没有服务进程、没有端口、没有用户/权限/连接池
② 单文件可拷   knowledge.db 一个文件就是全部（配合 VACUUM INTO）
③ 嵌入进程     Python 直接 import sqlite3，没有客户端库版本问题
④ 单事务域     单文件 = 单事务域，不会出现「连错库」
```

官方还把「桌面应用的磁盘格式」列为正式适用场景，原文是 **media cataloging** ——
本项目就是 media cataloging。

### 官方给的三条「该换 client/server」判据，一条都不满足

| 判据 | 官方原文 | 本项目 |
|:---|:---|:---|
| 数据在另一台设备 | if the data is on a **separate device** | 同机 |
| 多并发写 | **Many concurrent writers? → choose client/server** | 单用户，ingest 时写 |
| TB 级数据 | when the size might creep into the **terabyte range** | **276.8 MB，差 3600 倍** |

官方结论句：**Otherwise → choose SQLite!**

关于「单写者」这条，官方自己就驳了：

> a write transaction only takes milliseconds and so multiple writers can simply take turns.
> **SQLite will handle more write concurrency than many people suspect.**

### 实测延迟（本项目，5 次取中位）

```
FTS5 MATCH 'frida'     0.1 ms
按 item 取 50 块        1.0 ms
COUNT(*) 全表           8.0 ms
分组统计 top10         51.7 ms
```

**三个数量级都远低于人类感知阈值。**

---

## 二、两条真限制（都已付过代价）

### ① `INTEGER PRIMARY KEY` 会复用被删的最大 id —— 这是「块 id 失效」的真正根因

SQLite 文档：没有 `AUTOINCREMENT` 时，`INTEGER PRIMARY KEY` **会复用已被删除的最大 id**。

实测本项目：

```
MAX(id) 506464 | COUNT 298807 | 空洞 207657
AUTOINCREMENT: False
```

**50 万个 id 里只活下来 29.8 万个 —— 20.7 万个洞，全部会被复用。**

后果比「失效」严重：`seg_boundary` 重建的做法是 `DELETE 旧块 → INSERT 新块`，
新块会拿到被删的 id。于是笔记里的 `^b221306`：

```
失效   找不到 221306 —— 读者知道坏了
复用   找到 221306，但它是【另一个块】—— 读者不知道坏了
```

实测 7948 条引用里只有 1485 条（19%）还指得对。**但这 19% 也要重新审视** ——
其中一部分可能是「指向了错误但存在的块」，而不是「指向了正确的块」。

**这一条 PostgreSQL 也不会替你解决** —— 它是 schema 设计问题（要不要 AUTOINCREMENT、
要不要稳定的业务主键），不是数据库引擎问题。

### ② `-wal` 让朴素备份丢数据

```
knowledge.db        276.8 MB
knowledge.db-wal     27.9 MB   <-- 直接拷 .db 会丢这部分
knowledge.db-shm      0.1 MB
```

正确做法是 `VACUUM INTO 'backup.db'` 或 backup API，不是 `cp knowledge.db`。
**这一条 PG 也不会让事情更简单**（PG 要 pg_dump + WAL 归档）。

---

## 三、真正的拐点不在行数，在写事务时长

```
行数    1 亿行以内都不是问题（现在 30 万，差 300 倍）
文件    10 GB 以上 VACUUM INTO 开始难受（现在 0.3 GB，差 30 倍）
写事务  ★ 超过 30 秒的全量重建会让「边写边读」变卡
        现在 index 全量 693 秒 —— 已经在边界上
```

**所以唯一值得优化的不是换库，是把 693 秒的全量 index 改成增量。**
那是写锁持续时间的来源，也是这一夜反复踩的那条线（每次改块都要重建索引）。

---

## 四、代码里已经写下的 8 条选型理由

集中在 `bili_digest/retrieve/rag_core.py` 的模块 docstring（1-30 行）与实现处：

| 位置 | 决策 | 理由（原文要点） |
|:---|:---|:---|
| 9-13 | HNSW 而非暴力扫描 | 2678 条 6.95ms 外推，200 万条会到 5 秒级 |
| 17-18 | jieba 而非 trigram | trigram 对 2 字中文词零召回（枪械/造枪/鲁迅/原神 全为 0） |
| 19-21 | 不用 tantivy-py | 默认中文不分词，Python 绑定未暴露 TokenizerManager |
| 23-25 | RRF 而非分数加权 | 两路量纲不同（距离 vs BM25），RRF 只融合排名 |
| 27-29 | 不下 bge-reranker | 官方只有 FP32 ONNX（1060.9 MB），cross-encoder 在 CPU 上更慢 |
| 72 | 扩候选池而非换模型 | 换 bge-base 编码慢 2 倍且 R@1 -3pt |
| 459-468 | M=32 而非默认 16 | 三档实测：16 → 97.5%/99.0%；32 → 100%/100%（内存都是 68.3 MB）；48 → 99.5% 但涨到 84.3 MB |
| 472-480 | 索引版本化 + CURRENT 指针 | Windows 上 mmap 打开的文件在解除前不能改名，`os.replace` 必失败 |

**这些理由内嵌在代码里，好处是不会与代码分离；坏处是想横向看全部决策得逐文件翻。**
这份文档就是为了那个「横向看」的需求而存在的。

---

## 五、还没写的两条

```
△ bge-small-zh-v1.5 为什么选 small 而不是 base/large
  现在只有「不换更大的因为编码慢 2 倍且 R@1 -3pt」——
  那是关于「换不换」的，不是关于「一开始为什么选这个尺寸」的。
  缺的是：C-MTEB 上的分数，以及当时为什么接受这个精度换速度。

△ 为什么不用 sqlite-vec（把向量也存在 SQLite 里）
  这样能省掉「两套存储」的同步问题 —— 而本项目恰好踩过
  「向量索引与 content_block 不一致」的坑（索引 211261 vs 块 216084）。
  docs-向量库选型.md 给的理由是「性能与成熟度未验证」，不是「测过不好」。

---

## 六、定位边界：这是外部知识库，不是 agent 的会话记忆

对标 dsh-unified-memory（L0 对话流 / 会话交接 / agent 自我反思）时，
「为什么没有会话记忆」会被反复当成缺口提出来。这里把边界定死（2026-11-11），
**它不是待办，是决策**：

```
本项目记的是   用户看过什么视频 —— 外部世界的内容
不记的是       AI 和用户聊了什么 —— 交互过程本身
```

`quality/query_log.py` 只留一行 query，不记回答、不做会话交接。
**那是边界，不是漏做的功能。** 理由不是省事，是 schema 不兼容：

| 会话记忆需要 | 本项目现有 |
|:--|:--|
| 轮次 / 角色（user / assistant / tool） | 无 |
| 指代消解（「它」「上面那个」指哪条） | 无 |
| 会话边界与交接摘要 | 无 |
| 回答与引用的绑定 | 只到 query 一行 |

把会话历史塞进来，不会得到「更全的记忆」，只会得到一个**半吊子的
agent 记忆**：既稀释了已有的「可检索外部知识」这条主线，又给不出
会话记忆真正需要的结构。两者该是两套 schema，不是一个库的两种模式。

由此得到一条对照外部项目时的判据：

- **对象是「AI 自己做过什么 / 说过什么」的机制**（对话流、会话交接、
  agent 自我反思）→ 不算本项目的缺口，不必再讨论。
- **对象是「库里这条外部知识是否可信 / 是否被用到」的机制**
  （结论级反驳 `quality/refute.py`、usage 反馈闭环）→ 才算缺口。

反过来也别过度延伸：本库给 AI 当检索源、供 AI 读，不等于它要记住 AI。
「给 AI 用的知识库」与「AI 的记忆」是两件事。
```