"""已做过的实验与它们的结论 —— 保留知识，去掉代码

为什么要有这个文件：项目里有几个模块，功能写得完整、docstring 也写清了实测结论，
但那个结论是【否定】的 —— 它们不该被接上。而直接删掉模块，等于把「测过」这件事也删了，
下一个人会重新造一遍、再测一遍，然后得到同一个否定结论。

所以：**代码删掉，结论留在这里。**

每一项给：做了什么 · 数字 · 结论 · 原模块名（便于 git log 回溯）。
★ 「数字为空」的项表示当时没测到，不是没测。
"""

EXPERIMENTS = {
    "query_expand_cooccur": {
        "what": "库内共现扩展（keyword_block 的二部图，strength = co / sqrt(df_a*df_b)）",
        "module": "bili_digest/distill/query_expand.py（已删，见 git log）",
        "setup": "topic 档 200 条（短/泛，正是「词汇鸿沟」场景），原查询与扩展查询两路结果并集建池，同一套 LLM 判定配对比较",
        "numbers": {"不扩展_nDCG@10": 0.8985, "查询扩展_nDCG@10": 0.7637,
                    "均值差": -0.1347, "MDE": 0.0246, "倍数": 5.5,
                    "Wilcoxon_p": 0.0, "零差": "3/200"},
        "verdict": "显著有害 —— 不接",
        "why": "扩出来的词是噪声。实测「Frida」-> 新增「friday」：某视频同时说了两者，"
               "而 friday 的 df 小 -> 分母小 -> strength 高。稀有词碰巧共现被当成强相关。",
    },
    "query_expand_synonyms": {
        "what": "人工同义词表（19 词条，来自 34 个真实短查询 + 库 top12 topic）",
        "module": "同上（已删）；扩展开关 KB_QUERY_EXPAND 也一并删了",
        "setup": "两档各 80 条：fragment（长查询，nDCG 已饱和）与 topic（短查询，QE 的靶场）",
        "numbers": {"fragment_不扩展": [0.9430, 0.9044], "fragment_扩展": [0.9412, 0.8947],
                    "fragment_差": [-0.0018, -0.0097],
                    "topic_不扩展": [0.8517, 0.7391], "topic_扩展": [0.8290, 0.7057],
                    "topic_差": [-0.0227, -0.0334],
                    "注": "[nDCG@10, CP@10]；两个档位 σ 都涨"},
        "verdict": "两个档位、四个指标全为负；两次 σ 都涨 —— 不接",
        "why": "扩的词都相关，但改变了查询重心。「Frida」-> 「Frida hook 安卓逆向 动态调试」，"
               "语义词重心从「这个工具」偏到「这类方法」，于是命中的是方法论段落而非讲工具本身的条目。",
        "stats_note": "fragment 档可用 TOST 在 Δ=0.05 下证明等价（CI [-0.043,+0.023]）；"
                      "topic 档 σ 大一倍、CI 宽一倍，等价界通不过 —— 只能说点估计为负、两次同向。",
    },
    "faithfulness_check": {
        "what": "实体级一致性检查（EACL 2021 的 entity hallucination 指标）",
        "module": "bili_digest/quality/faithfulness.py ★ 模块保留（见下）",
        "setup": "117 条摘要 / 444 个实体；材料 = 标题 + 时长（多种写法）+ 全部内容块 + extras",
        "numbers": {"实体数": 444, "找不到的": 0, "比例": 0.0},
        "verdict": "检查部分无收益（这个库的实体幻觉率是 0%）—— 不接",
        "why": "EACL 2021 在新闻摘要语料上测出的 30% 实体幻觉比例，不适用于本库。"
               "而它只查 entity level，查不到 relation level（实体在、关系错）。",
        "kept_because": "★ 模块不能删 —— quality/gate.py:102 用它的 entities() 和 materials()。"
                        "删的是「检查」这条链路，不是模块本身。",
    },
    "calibrate": {
        "what": "把「首条语义贴近度」标定成 P(库里确实有相关内容)（逻辑回归）",
        "module": "bili_digest/tools/calibrate.py（已删，见 git log）",
        "setup": "构造样本（正 = 库内条目文本当查询，负 = 无关话题）；对比对象是 partitions.json 的 min_sim",
        "numbers": {"原始_ECE": 0.193, "标定后_ECE": 0.219, "原始_AUROC": 0.908,
                    "标定后_AUROC": 0.908, "p_区间": "0.66~0.84"},
        "verdict": "标定让 ECE 变差 13% —— 不接",
        "why": "AUROC 不变是必然的（逻辑回归是单调变换，改不了区分能力）。"
               "而 p 永远落在 0.66~0.84，不管 top1 多贴都说「66%~84% 概率有」，做不了二分类。",
        "contrast": "它 docstring 引的论文给的是 ECE 0.275~0.711 -> 0.009~0.062（大幅改善），"
                    "但论文用真实标注，这里用构造样本 —— 差别在标签来源，不在方法。",
    },
    "graph_boost": {
        "what": "图邻居加分（把 edge 表的一跳/二跳邻居用于打分）",
        "module": "bili_digest/tools/graph_boost.py（已删，见 git log）",
        "setup": "fragment 档 222 条查询，判定缓存固定、未发起新调用",
        "numbers": {"一跳邻居在top10": 0.140, "二跳": 0.173, "同条目": 0.364, "无关联": 0.323,
                    "一跳_ev>=1": 0.390, "一跳_ev==2": 0.027,
                    "二跳_ev>=1": 0.141, "二跳_ev==2": 0.007},
        "verdict": "当前形态不成立 —— 不接（这是它 docstring 的第一句）",
        "why": ("邻居确实常被召回，但「加分能动的席位本来就有限」——  "
                "top-10 的 2~10 位里无关联的占 32.3%，那部分加分动不了。"),
    },
    "pool_retrieval": {
        "what": "按 provenance 分池检索（federated search + RRF 五路融合）",
        "module": "bili_digest/retrieve/pools.py（保留，默认关闭；KB_USE_POOLS=1 启用）",
        "setup": ("fragment 80 条 + topic 30 条；对照组单池 hybrid；"
                  "MDE(n=80, sd=0.15) 0.063 · MDE(n=30, sd=0.28) 0.102"),
        "numbers": {
            "fragment_单池": {"nDCG@10": 0.9430, "CP@10": 0.9048},
            "fragment_分池": {"nDCG@10": 0.9459, "CP@10": 0.8754},
            "fragment_delta": {"nDCG": 0.0029, "CP": -0.0294},
            "topic_单池": {"nDCG@10": 0.8289, "CP@10": 0.7081},
            "topic_分池": {"nDCG@10": 0.7675, "CP@10": 0.6076},
            "topic_delta": {"nDCG": -0.0614, "CP": -0.1005},
            "topic_分池_per_pool30": {"nDCG@10": 0.7540, "CP@10": 0.5697},
        },
        "verdict": "不接 —— fragment 上不可测（delta 远小于 MDE），topic 上显著更差（CP -0.14 超过 MDE 0.102）",
        "why": (
            "分池的动机是真的：可搜池 218,964 块里 primary 只 1.7%，而 top-10 常被 comment 占满",
            "（「Frida 怎么安装」实测 8 条里 5 条是求助评论）。而分池确实能拿到正文 ——",
            "长查询 / 术语查询时 primary 池稳定给 5 条，单池时是 0 条。",
            "",
            "但它把召回宽度切碎了。单池是 candidate_k=128 + 两路（向量 + FTS）融合，",
            "而分池每池只出 top-N：N=5 时召回窄；提到 N=30 时 CP 反而降到 0.5697。",
            "多路各自 narrow 再融合，不如「宽候选 + 两路」—— 因为 RRF 只在【排名】上融合，",
            "窄候选已经把「某池第 6 名之后」的正确条目丢掉了，融合时无从恢复。",
            "",
            "★ 而更可能的解释是【pooling bias】：这套评测集的 gold 是用【单池候选】",
            "pooling 判出来的，分池引入的新候选从来没被判定过 —— 于是它们一律算不相关。",
            "任何「改变候选池」的改动在这种评测集上都会「看起来更差」，",
            "**测的是「与旧池的重合度」，不是质量。**",
            "要公平比较必须先【用分池重建 gold】（那要重新 LLM 判分），而这没做。",
            "",
            "所以这条结论的准确表述是：**在现有评测集上，分池不可评估，",
            "而 topic 上的 -0.145 有 pooling bias 的嫌疑。**",
            "在重建 gold 之前，不接进生产路径（kb_ask / search）。",
            "",
            "而「角色分布均衡」这个收益 nDCG/CP 测不出来。分池真正的价值是",
            "「top-10 里五个位置五个角色」，不是「相关度更高」—— 那是【展示层】的目标。",
            "所以如果将来要做，该做「取单池 top-10 之后按 provenance 重排展示」，",
            "而不是「改变召回」。",
        ),
    },

    "hebbian_cooccurrence": {
        "what": "赫布式共现二部图（词 × 块）+ 三种关联强度公式的对比",
        "module": "bili_digest/retrieve/keywords.py --edges（表已建：1,795,606 行 / 83,115 词）",
        "setup": "主语 frida（df=93）· 全库 296,488 块 · 三种公式对比 top5",
        "numbers": {
            "co_除以根号": {"hook": 0.1444, "ps": 0.0602, "python": 0.0541,
                           "报错": 0.0480, "调用": 0.0414},
            "PMI": {"hook": 6.02, "ps": 4.90, "python": 4.69, "报错": 4.33},
            "条件概率": {"安装": 0.1828, "up": 0.1613, "hook": 0.1613,
                        "使用": 0.1075, "调用": 0.0968},
        },
        "verdict": "建了但暂不接 —— 三种公式各偏一边，而它的唯一现成消费者 query_expand 已被证否",
        "why": (
            "三种公式的偏差方向实测不同（同一组数据，三种排序）：",
            "  co/sqrt(dfa*dfb)  平衡稀有度与频次 -> hook/ps/python/报错/调用  最像相关词",
            "  PMI                偏稀有词         -> hook/ps/python/报错/调试",
            "  P(b|a)             偏高频功能词     -> 安装/up/hook/使用/调用   up 是「UP主」，垃圾",
            "",
            "所以「条件概率最稳」这个说法在这组数据上不成立 —— 它被高频功能词带偏。",
            "而 hook 在三种公式下都在 top3，说明强关联是真的。",
            "",
            "不接的理由不是「共现没用」，是它的唯一现成消费者 query_expand 已被证否",
            "（Frida -> friday 那次）。而「相关条目推荐」这个更有价值的用途 edge 表已覆盖，",
            "且用内容相似而非词共现，做得更好。",
            "",
            "保留的可能用途：「这个词常和什么一起出现」的展示（不是查询扩展，是提示）。",
            "表已建（约 45 MB），要看时直接查，不必再跑。",
        ),
    },
}

def summary() -> str:
    """一句话概览，供 health / 文档引用"""
    n = len(EXPERIMENTS)
    neg = sum(1 for v in EXPERIMENTS.values() if "不接" in v.get("verdict", ""))
    return "%d 个已做过的实验，其中 %d 个的结论是「不接」" % (n, neg)