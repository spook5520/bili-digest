# 引用归属：外部实践与本库的对照（2026-11-05）

来源：

- *Span-level citations*（The Neural Base，Hallucination Mitigation 课程，2026-04 复核）
- OneUptime：*How to Distinguish Healthy Zero from Missing or Frozen Prometheus Metrics*（2026-09）

## 那篇 Team Note 的四点，逐条对本库

| 外部说法 | 本库的现状 |
|:---|:---|
| `extract_claims()` 非平凡 —— 要 fine-tuned NER 或 LLM 标注 | 用了 LLM 逐条判（`traceability.py --claims`），对应 |
| 字符级 `char_range` 在多语言与预处理后会坏；要在预处理**之前**存位置，或用 token offsets | 用 `block_id` + `offset_sec`，**比字符偏移稳**：块 id 是数据库主键，不吃预处理 |
| post-hoc matching 对**否定**与**推理步骤**静默失败，多跳论断要单独标记 | **没做** —— 见下 |
| 生产环境用 **structured output** 让模型在生成时给引用，而不是事后匹配；那消除对齐误差 | **没做** —— 那正是「derive 正文渲染」那一处的工业名 |

## 第三条：我的判据会把「库里没有 X」判成 unsupported

`traceability.py` 的 prompt 写的是「原话里必须有讲同一件事的内容」。而一个正确的论断是：

```
「库里没有讲 Nginx 调优的内容」   <- 真的（确实没有）
```

**它永远判 unsupported，因为它要的证据恰好是「不存在」。**
而它和「凭空生成」在输出里长得一样 —— 那又是一次「两种东西共用一个值」。

而那类论断在本库里不算少数：`kb gaps` / `kb clues` 的产出**天生是否定式的**
（「你从没收藏但反复被指向的」）。

**所以论断级税率的 0.139 里，混了第三种失败**：

```
真的生成        ?
判据太严        已确认（睡大觉 47 次、拉链头两说）
口径            已修
否定式论断      未分离 —— 它永远判 unsupported 而非「不可测」
```

## 第四条：structured output 才是那条路的名字

我这一夜把它描述成「让喂素材的代码记 `i` 与 `offset_sec`，模型只回显 `i`」。
**那件事的工业名叫 structured output with citations during generation** —— 而它的对立面，
正是我在做的事：**post-hoc matching**（生成完再去找证据）。

而那篇把两者的差别说死了：

> 事后匹配 **eliminates alignment errors** 的反面 —— 它自己就是 alignment error 的来源。

**所以「derive 正文渲染」那一处不只是「更彻底」，是换了一整类方法：**
从「生成完再验」到「生成时就只准指位置」。

## 而本库有一处比两者都好

`block_id` + `offset_sec` 比字符偏移稳，因为**块 id 是数据库主键，不是文本里的坐标**。
文本一重新切段、一预处理，字符偏移就全错；而块 id 只在重建时才变，而那时有 `cite_hash` 兜。

**那是这一夜做的少数「比参考做法更对」的地方** —— 而它是被 `seg_boundary` 重建块那件事逼出来的。