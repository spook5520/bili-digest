# Mapping Luhmann's Brain

**The first complete network map of Niklas Luhmann's Zettelkasten.**

> **口径**（下面每个数都带着它——否则半年后读到 18%，分不清那是「当时」的 18% 还是「这个库」的 18%）：
>
> | 数 | 口径 |
> |:---|:---|
> | 73,715 卡 | @2026-11-05 · Bielefeld 开放 API 全量拉取 |
> | 18% 孤立（12,287） | 连接数 = 0 的卡 · 同上 |
> | 0.25 **引用**/卡（人写的） | **出边**均值，不看入边 · 同上 |
> | 2.7% 双向 | 双向边 / 所有边 · 同上 |
>
> 而这份材料在本项目里的用途只有一个：**「每个笔记都要互相关联」是神话** ——
> 一个跑了 40 年、被人当作卡片盒典范的系统，交叉引用密度是 0.25/卡，
> 而 18% 的卡完全孤立。它成立的是「17–18% 的卡可以完全孤立」，不是「每张都要连」。
>
> **⚠ 本库是 1.55「候选边」/卡，不是 1.55「引用」/卡 —— 而这两个量词不一样：**
>
> **量词一换，那句话就不可能再被读成对照。** 而代码里跟着负担的名字不止一个：
> `suggest_related`（说的是建议）· `graph`（说的是图）· `cite_edge`（说的是引用）——
> **三个词都在暗示判断已经被做过，而实际存的是「相似度」和「某次提炼时模型指到过」。**
>
> | | Luhmann 的 0.25 | 本库的 1.55 |
> |:---|:---|:---|
> | 边由谁产生 | **人写的交叉引用** | `suggest_related` **机器生成** |
> | 一条边的含义 | 作者决定「这两张卡有关系」 | 语义相似度超过阈值的两个条目 |
> | 被验证过吗 | 写下来就是一次决定 | `pick_log` 只有 **3 行**，而边有 7,569 条 |
>
> 所以 6 倍不是「本库的链接密度高 6 倍」，是「本库有 6 倍的候选边，而几乎没有人走过其中任何一条」。
> **孤立率（17.4% vs 18%）才是这两个系统真正可比的数** —— 而它几乎一样。
>
> 那句「链接过密可能是另一种病」的判断，正确答案不是「密度高不好」，
> 是**「密度高但没有验证，那密度本身不携带信息」**。

![Luhmann's Brain — Network Visualization](docs/og-image.png)

Aria Khodaverdi, whom I met at the 3rd PKM Summit in the Netherlands, sent me a link to the Niklas Luhmann Archive — a €5 million, 15-year project to digitize 90,000 handwritten note cards. I looked at it and wondered: why does this have to take so long?

This is what happened in under two hours.

## Live demo

**[Explore the network](https://martijnaslander.github.io/luhmann-zettelkasten/)**

## What this is

Niklas Luhmann (1927–1998) built the most famous knowledge system in history: 90,000 handwritten note cards connected through tens of thousands of cross-references. Bielefeld University has been transcribing them since 2015. After 10 years, they're roughly one-third done.

In 70 years of Luhmann scholarship, nobody analysed the cross-references as a network graph. This project does that:

- **73,715 cards** downloaded via Bielefeld's open API *(as of 2026-11-05)*
- **18,289 creative cross-references** (Fernverweise) mapped
- **504 bidirectional links** identified — where Luhmann talked back to his own system
- **43,222 cards** with searchable text (2.4 million words)
- **Interactive network visualization** with search, section filtering, and card detail panel

## Key findings

- The most-referenced card isn't about systems theory — it's about "Identifikation / Funktionalisierung"
- 7 of the top 10 hubs are in ZK I (1950s). His early thinking is the foundation, not the late work
- 18% of all cards (12,287) are completely isolated *(degree = 0, out-edges only)*. Functionally dead
- Only 2.7% of cross-references are bidirectional. True dialogue is rare
- "Geheimhaltung" (secrecy) is the most-indexed keyword — a hidden obsession

Read all [50 findings](https://martijnaslander.github.io/luhmann-zettelkasten/blog/preliminary-findings.html).

## Blog posts

1. [50 Things Nobody Knew About Luhmann's Zettelkasten](https://martijnaslander.github.io/luhmann-zettelkasten/blog/preliminary-findings.html)
2. [What Happens When You Have All 90,000 Cards](https://martijnaslander.github.io/luhmann-zettelkasten/blog/what-happens-next.html)
3. [8 Lessons for Anyone Building a Knowledge System](https://martijnaslander.github.io/luhmann-zettelkasten/blog/lessons-for-knowledge-systems.html)
4. [The Ripple Method — How Context Reads Context](https://martijnaslander.github.io/luhmann-zettelkasten/blog/the-ripple-method.html)
5. [The Architecture Behind It — How ThetaOS Maps Onto Luhmann](https://martijnaslander.github.io/luhmann-zettelkasten/blog/thetaos-architecture.html)

## How it works

The download script makes 9 API calls to `v0.api.niklas-luhmann-archiv.de`:

```bash
API="https://v0.api.niklas-luhmann-archiv.de/ZK/search"

for zk_id in 1 2; do
    page=1
    while true; do
        q="{\"page\":${page},\"rows\":10000,\"zks\":[\"${zk_id}\"]}"
        curl -s -o "zk${zk_id}_p${page}.json" "${API}?q=$(python3 -c "import urllib.parse; print(urllib.parse.quote('$q'))")"
        count=$(python3 -c "import json; print(len(json.load(open('zk${zk_id}_p${page}.json')).get('results',[])))")
        [ "$count" -eq 0 ] && break
        page=$((page + 1))
        sleep 3
    done
done
```

That's it. Luhmann's life's work, in a curl loop.

## Project structure

```
├── docs/                    ← GitHub Pages website
│   ├── index.html           ← Landing page
│   ├── explorer/            ← Interactive network visualization
│   └── blog/                ← Blog posts
├── pipeline/                ← Download & analysis scripts
├── build_database.py        ← JSON → SQLite
├── analyze_network.py       ← Network analysis
├── download.sh              ← API download script
└── output/                  ← Network stats & visualization data
```

## Data source

All data from [Niklas Luhmann-Archiv](https://niklas-luhmann-archiv.de/), Universität Bielefeld, licensed under **CC-BY-NC-SA 4.0**.

## Note on method

I'm not a scientist. I'm a PKM researcher who wanted to see how far one person with AI could get in a single session. No recognized scientific methodology has been applied. The academic edition at Bielefeld is the scholarly standard — this project complements it with a structural perspective.

## Author

**Martijn Aslander** — independent thinker, builder of [ThetaOS](https://world.hey.com/martijnaslander/i-think-i-ve-built-a-mythical-machine-cac6597f), and PKM researcher.

Built with [Claude](https://claude.ai) (Anthropic) as AI collaborator.

[Website](https://martijnaslander.github.io/luhmann-zettelkasten/) · [LinkedIn](https://www.linkedin.com/in/martijnaslander/) · [Blog](https://world.hey.com/martijnaslander)
