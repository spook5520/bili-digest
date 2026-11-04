"""graph3d —— 导出 3D 知识图谱（一个自包含 HTML，双击即看）

为什么需要（2026-11-04）：

  Obsidian 官方 Graph View 有两个硬限制：
    ① 2D 力导向，1,000+ 节点时挤成一团
    ② 所有节点同大同色，而本项目 MOC 平均度 26.9、笔记 5.0（差 5.4 倍）
       —— 视线被 5 个巨枢纽吸走，笔记层糊成背景

  而实测边权分布揭示了另一件事：
    shared_topic  20,664 条（68%）平均权重只 0.3    <- 同主题的弱边，就是它糊成一团
    wikilink       4,546 条 权重 1.0                 <- 「相关笔记」段的真边
    same_author    1,270 条 权重 1.0
    shared_tag       520 条 权重 1.0
    same_batch     1,392 条 平均 0.8

  所以默认只画强边（10,041 条），弱边做成开关。

技术选型（查过）：
  3d-force-graph   graphData({nodes, links}) 直接吃 JSON，CDN 单文件，零构建
  cosmos.gl        GPU，~1M 节点 60FPS（本项目 1,397 节点，用不上）
  3D Hierarchical Edge Bundling  有专门研究，但需要自己实现布局

用法
    python -m bili_digest.output.graph3d            # 写到 _vault/3D图谱.html
    python -m bili_digest.output.graph3d --out x.html
"""
import json
import os
import re
import sys


_TMPL = """<!doctype html><meta charset="utf-8">
<title>B站知识库 · 3D 图谱</title>
<style>
  body{margin:0;background:#0b0e14;font:13px/1.5 -apple-system,"Segoe UI",sans-serif;color:#c9d1d9}
  #g{width:100vw;height:100vh;display:block}
  #ui{position:fixed;top:12px;left:12px;background:#161b22cc;padding:10px 12px;
      border-radius:8px;backdrop-filter:blur(6px);font-size:12px;max-width:290px}
  #ui b{color:#e6edf3}
  #ui label{display:block;margin:4px 0;cursor:pointer}
  #ui .hint{color:#8b949e;margin-top:6px;line-height:1.4}
  #ui .stat{color:#58a6ff;margin-top:6px}
</style>
<div id="ui">
  <b>B站知识库 3D 图谱</b>
  <div class="hint">节点大小 = 连线数 · 颜色 = 社区簇 · 金色 = 主题 MOC</div>
  <label><input type="checkbox" id="w"> 显示弱边（同主题，会糊）</label>
  <label><input type="checkbox" id="m"> 只看 MOC 层级</label>
  <div class="stat" id="stat"></div>
  <div class="hint">拖拽旋转 · 滚轮缩放 · 点节点看标题</div>
</div>
<div id="g"></div>
<script src="//unpkg.com/3d-force-graph"></script>
<script>
const D = __DATA__;
let W = false, M = false;
const G = ForceGraph3D()(document.getElementById("g"))
  .backgroundColor("#0b0e14")
  .nodeVal(n => n.kind === "moc" ? 14 : 1)
  .nodeColor(n => n.group === "MOC" ? "#d4a017" : hue(n.group))
  .nodeLabel(n => "<b>" + esc(n.name) + "</b><br><span style='opacity:.6'>" + esc(n.group) + " · " + n.kind + "</span>")
  .linkOpacity(0.22)
  .linkWidth(0.4)
  // ★ 按【边类型】上色（2026-11-04 改）。此前只分「MOC 相关 / 其他」两类。
  //
  //   本项目有三种边，而它们的语义完全不同：
  //     category   MOC-笔记 2,313   分类边（层级）—— 一对多，MOC 名字就是类名
  //     moc_moc    MOC-MOC    202   上层边（层级）—— 主题之间的上层关系
  //     其他       笔记-笔记 2,011  关联边（网状）—— 对等、无语义
  //
  //   而插件给不了这个区分（它们只有一种 wikilink 边）—— 所以这张图上
  //   **金色骨架 = 层级，灰蓝雾 = 网状**，那是唯一能同时看出两种结构的做法。
  .linkColor(l => {
      const k = l.kind || "";
      if (k === "moc_moc") return "#f0c040cc";   // 亮金：层级的上层
      if (k === "category") return "#d4a01766";  // 金：层级
      return "#3b82f633";                        // 蓝灰：网状
  });
function hue(s){ let h = 0; s = String(s || ""); for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) % 360; return "hsl(" + h + ",70%,62%)"; }
function esc(s){ return String(s || "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c])); }
function build(){
  let links = M ? D.strong.filter(l => String(l.source).startsWith("moc:") && String(l.target).startsWith("moc:"))
                : D.strong.slice();
  if (W && !M) links = links.concat(D.weak);
  const keep = new Set();
  links.forEach(l => { keep.add(l.source); keep.add(l.target); });
  const nodeById = new Map(D.nodes.map(n => [n.id, n]));
  const nodes = M ? D.nodes.filter(n => n.kind === "moc")
                  : D.nodes.filter(n => keep.has(n.id));
  const ids = new Set(nodes.map(n => n.id));
  const L = links.filter(l => ids.has(l.source) && ids.has(l.target))
                 .map(l => ({source: nodeById.get(l.source), target: nodeById.get(l.target)}));
  G.graphData({nodes: nodes, links: L});
  document.getElementById("stat").textContent = nodes.length + " 节点 · " + L.length + " 边";
  document.title = "B站知识库 · " + nodes.length + " 节点 " + L.length + " 边";
}
build();
document.getElementById("w").onchange = e => { W = e.target.checked; build(); };
document.getElementById("m").onchange = e => { M = e.target.checked; build(); };
</script>"""


def build(con=None, vault: str = "_vault") -> dict:
    """导出 {nodes, strong, weak} —— strong 是强边，weak 默认不画"""
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB
    own = con is None
    if own:
        con = connect(DB)
        con.row_factory = __import__("sqlite3").Row
    try:
        rows = list(con.execute("SELECT uid, title FROM item"))
        uids = {r["uid"] for r in rows}
        comm = {}
        try:
            for r in con.execute("SELECT item_uid, comm_id, size, rep_terms FROM community"):
                try:
                    t = json.loads(r["rep_terms"] or "[]")
                except Exception:
                    t = []
                comm[r["item_uid"]] = (t[0] if t else "") or (
                    "孤立" if r["size"] <= 1 else "簇%s" % r["comm_id"])
        except Exception:
            pass

        nodes, strong, weak = [], [], []
        for r in rows:
            nodes.append({"id": r["uid"], "name": (r["title"] or "")[:38],
                          "group": comm.get(r["uid"], "未分组"), "kind": "note"})

        md = os.path.join(vault, "_主题")
        n_moc = 0
        if os.path.isdir(md):
            for f in os.listdir(md):
                if not f.endswith(".md") or f.startswith("_"):
                    continue
                name = f[:-3]
                try:
                    txt = open(os.path.join(md, f), encoding="utf-8").read()
                except OSError:
                    continue
                bvs = set(re.findall(r"\((BV[0-9A-Za-z]+)\)", txt))
                if not bvs:
                    continue
                nodes.append({"id": "moc:" + name, "name": name,
                              "group": "MOC", "kind": "moc"})
                n_moc += 1
                for bv in bvs:
                    strong.append({"source": "moc:" + name, "target": "bilibili:" + bv,
                                   "kind": "category"})
                # ★ MOC-MOC 边（2026-11-04 补）。
                #
                #   之前漏了它，于是「层级骨架」缺了上层连接 —— 101 个 MOC
                #   在图上是一堆互不相连的金色球，而它们本来就该连成网。
                #
                #   数据在 MOC 文件的「## 相关主题」段：
                #     [[Minecraft 模组]]（共 39） · [[游戏模组]]（共 39）
                #   而那段是 `write_moc` 按「共享成员 >= 3」生成的 —— 所以它是真的。
                _i = txt.find("## 相关主题")
                if _i >= 0:
                    _seg = txt[_i:].split("\n## ")[0]
                    for _t in re.findall(r"\[\[([^\]|#]+)", _seg):
                        _t = _t.strip()
                        if _t and _t != name:
                            strong.append({"source": "moc:" + name,
                                           "target": "moc:" + _t,
                                           "kind": "moc_moc"})

        try:
            for r in con.execute("SELECT src, dst, kind FROM edge"):
                if r["src"] not in uids or r["dst"] not in uids:
                    continue
                d = {"source": r["src"], "target": r["dst"], "kind": r["kind"]}
                (weak if r["kind"] == "shared_topic" else strong).append(d)
        except Exception:
            pass
        return {"nodes": nodes, "strong": strong, "weak": weak,
                "n_note": len(rows), "n_moc": n_moc}
    finally:
        if own:
            con.close()


def write(con=None, vault: str = "_vault", out: str = "") -> str:
    d = build(con, vault)
    if not out:
        out = os.path.join(vault, "3D图谱.html")
    html = _TMPL.replace("__DATA__", json.dumps(
        {"nodes": d["nodes"], "strong": d["strong"], "weak": d["weak"]},
        ensure_ascii=False))
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        f.write(html)
    return out


def main() -> int:
    import argparse
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="导出 3D 知识图谱（自包含 HTML）")
    ap.add_argument("--vault", default="_vault")
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    p = write(vault=a.vault, out=a.out)
    d = build(vault=a.vault)
    print("  节点 %d（笔记 %d + MOC %d）" % (len(d["nodes"]), d["n_note"], d["n_moc"]))
    print("  强边 %d · 弱边 %d（默认关闭）" % (len(d["strong"]), len(d["weak"])))
    print("  -> %s（%.1f MB）" % (p, os.path.getsize(p) / 1048576))
    return 0


if __name__ == "__main__":
    sys.exit(main())
