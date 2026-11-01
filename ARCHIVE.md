# ARCHIVE —— 半年后接手先读这一页

> 写于 2026-11-01。判据：**半年后的自己，不靠记忆也能跑起来、定位到、验证掉。**
> 这份文件不是介绍（那是 README），是交接。**凡是这里说「已知限制」的，都不要当 bug 去修。**

## 一、三条命令（在干净 shell 里能跑通 = 项目还活着）

```bash
cd D:/prompts/bili-digest
python -m bili_digest status          # 一屏看完：覆盖/认识论/预算/一致性 + 该先做哪件
python -m bili_digest search "任意词"  # 混合检索；--pick N 当场采纳，--note N "…" 当场批注
python -m bili_digest health          # 8 项一致性自检；有 FAIL 时退出码 2
```

三条都跑不通 → 先看第四节「已知不修项」，别从代码开始查。

## 二、当前状态（2026-11-01 实测）

```
代码      146 个 .py · 40,364 行 · 99 模块 · 486 测试全绿
库        1271 条收藏（full 493 / partial 263 / meta_only 28 / empty 487）
          knowledge.db 141 MB · 块级 CP 0.9346 · R@10 98%（fragment 档）
认识论    validated 202 · provisional 112 · reject 12
预算      抓取 95/250 · 写入 27307/20000 超 · LLM 101/400 · 重建 2/4
```

**项目的真实状态是「技术完成，用途未定」** —— 不是 abandoned（还在维护），不是 done（完成判据 C1~C5 满足 0 条）。

`599 次抓取 : 3 次采纳` 这组数字说明了它是什么：一个跑得很好的系统，但跑出来的东西没有反过来改变人的行为。
**这不一定是失败**，也可能是它本来就是学习载体 / 工程练习场 / 检索实验装置，而不是「用来产出文章的工具」。

## 三、死代码与已知限制

**已删（2026-11-01）**：13 个真死函数（_norm_tags / merge_hint / factor_ratio / _weight_jaccard /
_status / _leaky / context_of_hit / boosted_score / unchanged / score_with / ci_line / n_for_width / asr_block_ids）。

**仍然「有代码但无触发面」的**（不是 bug，是设计）：

- R1 越权规则在 selfheal 里**结构上不可触发**（execute 遍历的就是 acts，actual ⊆ proposed 恒成立）
- R2 需要「跳过不可逆确认」才触发，而不可逆动作在第一关就被跳过
- gate 的 epistemic 分层**不进检索**（有意的：tier 与 score 是两把尺，混用会打架）
- cite_channel 引用检索通道**默认关**（+1.0pt < 标准误 1.9pt，测不出效果）

**53 个「死参数」多数是接口契约**（adapters 基类、装饰器注册的抽取器），不要删。

## 四、已知不修项（半年后别当 bug）

1. **Obsidian 块锚点「点下去真跳」本机验不了**。笔记里已写 `^b<block_id>`，但 `_vault` 不是 Obsidian
   打开过的库（没有 `.obsidian`），本机无法驱动 GUI 点击验证。**能证明的只有格式/唯一性/幂等/单行性。**
   要验：把 `_vault` 加成库，在任意笔记写 `[[笔记名#^b221306]]`，点它。
2. **`kb index` 保存时会报 `Permission denied`** —— 只要 `bili_digest.mcp.server` 活着，`vectors.usearch`
   就被它占着。**建索引前先停 MCP。** 而进度条会显示「已索引 N/N」像成功，实际退出码 1
   （`| tail` 会把 traceback 藏掉，别用）。
3. **大量测试依赖真库**（requires_library）—— 这是写清的限制，不是要修的 bug。
4. **`docs-*.md` 有 113 份**，其中若干已过时。索引见 `docs-INDEX.md`；过时的会在头部标 `[过时·YYYY-MM]`。

## 五、可以永远欠着（判据：Internal details invisible from outside）

- 53 个死参数（接口契约）
- lifecycle / gate 不进检索（只有在「要产出」时才有意义）
- 剩余 487 条空壳（输入侧已 599:3 过剩，再抓只会加剧失衡）

## 六、想继续做的话，唯一的下一步

**不是加功能。** 五条完成判据里三条只能人做：

```
C2 问题池 >=10    现在 3    -> kb question --add "…"
C3 采纳 >=20      现在 3    -> kb search "…" --pick N
C4 批注 >=10      现在 4    -> kb search "…" --note N "…"
```

`--pick` / `--note` / `--pin` 已经把这三件事折进检索那一条命令里了（原先要用 2 次进程）。

**4 周后如果这三条一个都没动，那不是「还没开始」，是「不会开始」** ——
那时该做的不是加功能，是承认它对没用然后砍到只留检索。

---

*写这份文件花的时间，比再写一个模块少得多。Greg Wilson 说过一句反直觉的话：*
*preparing for the end can make it less likely —— 写清楚了，反而敢开始用了。*

## 七、同类项目（2026-11-01 实查，不是「据我所知」）

**先纠一条自己说错的**：曾判断「跨视频的收藏夹→个人知识库在学术上没有可比研究，这个细分是空白」。
**这句话是错的**，实际去查至少三类可比，其中两个几乎同构：

| 项目 | 形态 | 与我们差别 |
|:---|:---|:---|
| [star-owner（星藏家）](https://github.com/Fenglin-Maple/star-owner) | B站收藏夹桌面应用：同步 + 缓存 + ASR + **关键帧** + 字幕比较 + AI 总结 + Markdown 库 + RAG 对话 + GUI | **比我们更全面**（有 GUI、有多模态关键帧）。我们用 CLI、有分级与评估体系 |
| [tars1230/douyin-favorites-to-knowledge](https://github.com/tars1230/douyin-favorites-to-knowledge) | 抖音收藏 → 本地 Markdown（MIT） | 单平台、纯转写落盘，无提炼分级 |
| PVCAIS (IEEE) | 个人视频会议归档索引 | 学术，但语料是会议录像 |
| Personal video manager | managing and mining home video collections | 家庭录像，非收藏 |

**所以「我们是唯一」不成立**；能说的是「我们的侧重不同」：

- 我们没做 GUI，做了**分级 + 评估 + 可观测**（lifecycle / gate / budget / health / status）；
- 我们没做关键帧，做了**弹幕/评论作为内容信号**（权重比 1.9 是关键）；
- 我们最大的差异不是功能，是**留了一份完整的失败记录**（5 份 Rejected ADR + 113 份 docs）。

**写「空白」这个词之前必须搜**：同类项目在 GitHub 上随手可见。
一旦把「据我所知 X 是空白」写进文档，下一个人就不会再去搜了。
