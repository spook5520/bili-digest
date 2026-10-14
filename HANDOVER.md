# 交接说明（HANDOVER）

给接手这个仓库的下一个 AI/人。**先读这份，再读 README。**

---

## 一句话现状

`bili-digest`：把 B站收藏抓成本地可检索知识库。**功能完整、测试全绿、状态干净**，
但有几条**未完成的线索**和一个**必须知道的工作流约束**。

```
条目 353 · 已有内容 237 · 待抓 116 · 内容块 75924 · FTS 索引 73302
向量 / FTS / 镜像三方一致 · 119 个测试全过 · 本地与远程同一个 commit
```

---

## ⚠️ 先知道三件事

### 1. 不要直接 `git push`

本地仓库与远程是**故意不同步**的：

```
本地  含完整注释，是开发版
远程  由 _publish.py 剥离注释后生成的「干净版」（孤儿提交）
```

发布流程是 `python _publish.py`，它会：跑测试门禁 → 剥离注释 → 生成 `_release/`
→ force push 一个孤儿提交。**直接 push 会把带注释的版本推上去。**

### 2. 这些文件只在本地，远程没有

全部在 `.gitignore` 里，**接手前先确认它们还在**：

| 文件 | 作用 |
|:---|:---|
| `_publish.py` | 发布（含「测试不绿不许发布」的门禁） |
| `_precheck.py` | 提交前扫敏感内容（替代了已删除的 git hooks） |
| `_strip_comments.py` | 剥离注释生成干净版 |
| `_mutation_test.py` | 变异测试：验证测试本身是否有效 |
| `_audit_portability.py` | 可移植性审计 |
| `docs-*.md`（5 份） | 设计/概念/算法/观测/选型 审计文档 |
| `_survey.md` | 早期调研 |
| `.env` | 凭据（B站 SESSDATA + LLM key），**绝不入库** |

`docs-*.md` 那几份是**项目的设计思考**，读它们能省很多事——里面记着
「为什么这样设计」以及「哪些假设还没验证」。

### 3. 凭据

```bash
python qrlogin.py        # 扫码登录 B站，凭证写 .env
```

`KB_LLM_KEY`（提炼用）也要在 `.env` 里。取凭据的顺序：
`--sessdata` → `KB_BILI_HIVE` → `KB_BILI_SESSDATA` → `.env`

---

## 日常命令

```bash
python -m unittest test_core          # 119 个测试
python check_index.py                 # 索引一致性 + 判定一致性 + FTS 实查
python doctor.py                      # 配置自检
python faithfulness.py                # 提炼忠实性（实体级）
python calibrate.py                   # 标定「库里有没有」的概率

python batch_refine.py --batch 5 --cooldown 60 --max 30   # 抓取+提炼
python kb.py search "查询"            # 检索
python kb.py retier [--apply]         # 重算分档
```

---

## 未完成的线索（按价值排序）

### ① 用能分辨的尺子重判参数（**最该做**）

`rag_core.py:196` 那处注释自己写着：

> 「我**不直接改这个数**：标题档评估已经饱和（R@1=100%，改阈值无变化），
> 测不出改动的好坏。要调它得先有一套能分辨的评估」

那个工具**已经建好了**（`eval_retrieval.py`，用 LLM 打相关性标签），而且是
可用状态。缺的只是**跑它**：

```bash
python eval_retrieval.py 150 --qkind title --compare
```

它会给**分辨率下限**和「要测出某个效应量需要多少查询」。**关键约束**：

```
每查询 nDCG 标准差 σ_q ≈ 0.087 · 查询数 143
→ 可检测的最小 delta ≈ 0.021
   测 delta=0.02 需 153 条 · delta=0.05 需 25 条 · delta=0.10 需 7 条
```

**待判的参数**（都是我自己判过「不敏感」、但那时用的是饱和评估）：
`SHORT_PENALTY` · `KIND_WEIGHT["danmaku"]` · `auto_top_k` 的启发式规则。

### ② 抓取还差 116 条

```
python batch_refine.py --batch 5 --cooldown 60 --max 40
```

已实测可连抓 60 条零风控（退避策略会记住触发风控的冷却值，
见 `batch_refine.next_cooldown`）。**别一次跑太久**——风控是累积的。

### ③ 社区检索那一层留了接口没启用

`community.py` 算 Louvain 社区并写表，但**那张表没人读**（`graph.py` 只用了
同 UP / 共享主题 / 双链）。`community.py` 的 docstring 写着「留接口，不急于启用」
——那是**库还小的时候**的判断，现在数据多了可以重新掂量。

### ④ 提炼的 Coverage 测不准

`faithfulness.py` 三项里，Conformity（0% 编造）与 Consistency（0 矛盾）可信，
**Coverage 不做结论**——简单实体判据会把用户 ID、弹幕 ID、同词拼写变体也算成
「该覆盖的实体」。做准需要 NER，与项目的零依赖取向冲突。

---

## 几条经验（血泪）

这些都是**实际踩过**的，写在前面省得重蹈：

```
① 「测不出」不等于「没有」
   样本量决定分辨率下限。我判过 SHORT_PENALTY「无差别」，实际是样本不够。

② 修一处要扫同类
   「只查 kind='subtitle' 而漏了 subtitle_seg」这一处修完，
   扫同类又找到一处更严重的（影响分档，会让有内容的条目被丢进 discarded）。

③ 静默失败最危险
   一个 except 吞掉了「列名写错」（整条 FTS 路恒空）和「查询含操作符」
   （部分查询失败）两类错误，几个月都没人发现。
   把宽泛的 except 收窄，本身就是发现手段。

④ 加检查要验证检查本身
   check_index 的 FTS 项曾只比对【行数】，而索引在、查询全空是看不出来的。
   现在它会做一次真实检索。加完要【故意制造一次故障】验证它能抓到。

⑤ 落地要验证到底
   _publish.py 曾在删不掉 _release/.git 时静默继续，
   于是发布链失效而后面的输出还显示「✓ 已推送」。
```

---

## 边界与取向

```
· 依赖只 4 个（fastembed/usearch/jieba/numpy）+ 可选 qrcode
  —— 能不引库就不引，所以没上 NER、没上 sklearn
· 纯 Python，单文件 SQLite，本地 ONNX 嵌入，可离线
· 提交前跑 _precheck.py；发布走 _publish.py（有测试门禁）
· 本地与远程故意不同步：本地留注释，远程是剥离版
```
