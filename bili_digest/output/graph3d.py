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
  <label><input type="checkbox" id="iso"> 显示孤岛（207 个没连上的）</label>
  <div style="margin-top:8px">
    <b style="font-size:11px">布局</b>
    <label><input type="radio" name="L" value="force" checked> <b>球（3D）</b>（默认）</label>
    <label><input type="radio" name="L" value="flat"> 平面（y=0，看起来像 2D）</label>
    <label><input type="radio" name="L" value="shell"> 球壳（内球 MOC / 外球笔记）</label>
    <label><input type="radio" name="L" value="radial"> 放射层级（只对 MOC 有效）</label>
    <label><input type="radio" name="L" value="helix"> 螺旋时间轴</label>
  </div>
  <div class="stat" id="stat"></div>
  <div class="hint">拖拽旋转 · 滚轮缩放 · 点节点看标题</div>
</div>
<div id="g"></div>
<!-- 必须是 https:// 而不是 //unpkg.com —— 后者是「协议相对」，
     在 file:// 下会解析成 file://unpkg.com/...，必然加载失败（2026-11-04 修）。 -->
<script src="https://unpkg.com/3d-force-graph"></script>
<script>
// 加载失败要【看得见】——否则就是白屏，而白屏看起来像「我的代码写错了」。
if (typeof ForceGraph3D === "undefined") {
  document.getElementById("g").innerHTML =
    '<div style="position:fixed;inset:0;display:flex;align-items:center;justify-content:center;'
    + 'flex-direction:column;gap:12px;color:#c9d1d9;font:14px/1.6 sans-serif;text-align:center">'
    + '<b>3d-force-graph 没加载出来</b>'
    + '<div style="color:#8b949e;max-width:420px">这个页面从 CDN 取渲染库。<br>'
    + '如果没网或被墙，它会白屏。<br>'
    + '解法：连上网络重开一次，或跟我说「内联这个库」。</div></div>';
}
</script>
<script>
const D = __DATA__;
let W = false, M = false, SHOW_ISO = false;
const G = ForceGraph3D()(document.getElementById("g"))
  .backgroundColor("#0b0e14")
  // 大小用 sqrt 映射 degree —— 线性映射会让 238 度的 MOC 变成巨球，
  // 而 5 度的笔记缩成看不见的点（实测 MOC 均值 26.9 / 笔记 5.0，差 5.4 倍）
  .nodeVal(n => n.kind === "moc" ? 6 + Math.sqrt(n.deg || 10) : 0.6 + Math.sqrt(n.deg || 1) * 0.5)
  .nodeColor(n => n.group === "MOC" ? "#d4a017" : hue(n.group))
  .nodeLabel(n => "<b>" + esc(n.name) + "</b><br><span style='opacity:.6'>" + esc(n.group) + " · " + n.kind + "</span>")
  .linkOpacity(0.22)
  .linkWidth(0.4)
  // ★ 曲率编码 adjacency（2026-11-04 加）—— 这是「换通道」而不是「换布局」。
  //
  //   Holten 那篇说 compound graph 的两个关系"不该用同一个视觉通道"。
  //   而位置已经被 inclusion 占用了（球壳半径 / 放射角度），
  //   所以 adjacency 该换个通道 —— **曲率是 3D 里最便宜的那个**。
  //
  //   层级边（category / moc_moc）直走：它们是「从属」，方向就是关系本身。
  //   网状边弯曲：它们是「对等」，弯曲让它们从金色骨架里浮出来。
  //
  //   严格的 HEB 要让边经过 LCA（两者共同的 MOC）—— 那要自定义
  //   linkGeometry（约 150~200 行）。先看「按类型给曲率」够不够，
  //   不够再上真 HEB。
  // ★ 抑制透视失真（2026-11-04 加）。
  //
  //   3D 可视化最常见的错误：用【大小】编码 degree，而透视让远的小、近的大
  //   -> 看的人分不清「这个节点小是因为 degree 低，还是因为离得远」。
  //
  //   两个正交的抑制手段（都不需要换 camera 类型，那在 3d-force-graph 里不稳）：
  //     ① 相机拉远 + 小 FOV  ≈ 正交投影（透视被压缩）
  //     ② 节点大小按 degree 的平方根映射（而不是线性），让差异不被距离淹没
  .linkCurvature(l => {
      const k = String((l.source && l.source.kind) || "");
      const t = String((l.target && l.target.kind) || "");
      if (k === "moc" || t === "moc") return 0;      // 层级边：直
      if (l.kind === "moc_moc") return 0;
      return 0.32;                                    // 网状边：弯
  })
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
// 默认力导向球 —— 「球可以」，上一轮我误读成「不要球」而改成平面，
// 而平面 y=0 看起来就是 2D（用户：「你不是 3d 的啊」）。改回球。
let LAYOUT = "force";
// ★ 球壳分层（2026-11-04 加）：把 [层级] 和 [网状] 分到两个球壳上。
//
//   Holten 那篇说 compound graph 难画，是因为 inclusion（包含）与
//   adjacency（邻接）"不该用同一个视觉通道"。力导向把两者都变成「距离」，
//   于是 MOC 的强吸引把所有笔记拉成一团。
//
//   球壳分层换一个通道：**层级用【半径】编码** ——
//     MOC 在内球（r=60），笔记在外球（r=220）
//   于是「笔记属于哪个 MOC」由「它离内球哪个方向最近」表达，
//   而「笔记之间怎么连」在外球表面自由展开。两个关系各占一个通道。
//
//   而这是 3D 才有的 —— 2D 只有一个平面，放不下「同心球」。
function applyShell(dur){
  const D3 = G.graphData();
  const R = {moc: 60, note: 220};
  D3.nodes.forEach(n => {
    const r0 = Math.hypot(n.x||0, n.y||0, n.z||0) || 1;
    const t = R[n.kind] || 220;
    const k = t / r0;
    G.nodeRel(n)({x: (n.x||0)*k, y: (n.y||0)*k, z: (n.z||0)*k}, dur);
  });
}
function applyHelix(){
  const D3 = G.graphData();
  const notes = D3.nodes.filter(n => n.kind !== "moc");
  const n = Math.max(1, notes.length);
  notes.forEach((d, i) => {
    const t = i / n;
    const ang = t * Math.PI * 2 * 6;          // 6 圈
    const rad = 120 + t * 220;
    G.nodeRel(d)({x: Math.cos(ang) * rad, y: (t - 0.5) * 700, z: Math.sin(ang) * rad}, 800);
  });
  D3.nodes.filter(n => n.kind === "moc").forEach(d => G.nodeRel(d)({x:0, y:0, z:0}, 800));
}
// ★ semantic zoom：点 MOC 只显示它的成员 + 点笔记只显示一度邻居（2026-11-04 加）。
//
//   为什么这个比换布局有用：1,403 个节点一屏看不过来，而「聚焦 + 上下文」
//   （focus+context）是可视化里比「换个坐标系」有效得多的做法。
//
//   而对 compound graph 最自然的交互是「点 MOC 展开它的成员」——
//   因为 inclusion 关系本来就在数据里（MOC-笔记 2,390 条），不用另算。
// 相机：拉远 + 小 FOV，近似正交（减少「近大远小」污染大小编码）
// ★ 相机放在【斜角】并自动旋转（2026-11-04 修「到底哪里有 3D」）。
//
//   之前是 cameraPosition({x:0, y:0, z:1400}) —— **正对球心**。
//   而正对看一个 3D 球，看到的就是一个【圆】：没有透视、没有遮挡、没有纵深线索。
//   **所以页面到底有没有 3D，取决于相机在哪，而不是场景有没有 z 轴。**
//
//   三件事让「3D」一眼可见：
//     ① 相机放斜角（x/y/z 都不为 0）-> 球体前后层分离，能看出纵深
//     ② 自动旋转（慢速）-> 转动本身就是最强的 3D 线索（motion parallax）
//     ③ FOV 22（略窄）-> 透视不那么夸张，但保留
// ★ 相机与自转（2026-11-04 第三次修，前两次没转是因为 controls 还没就绪）
//
//   1) 相机斜角：正对球心看 3D 球 = 看一个圆，没有纵深线索
//   2) 自转：调 G.controls() 拿 OrbitControls，而它在页面刚加载时是 null
//      -> 单次 setTimeout 里拿不到就静默跳过了
//      -> 改成【轮询 60 次 / 每 100ms】，拿到就设，拿不到就放弃
//   3) 兜底：如果 controls 一直不来（库版本差异），用 rAF 直接推相机
setTimeout(() => {
  try {
    G.cameraPosition({x: 900, y: 620, z: 1100});
    const cam = G.camera();
    if (cam && cam.fov !== undefined) { cam.fov = 26; cam.updateProjectionMatrix(); }
  } catch (e) {}
}, 60);

// ★ 自转改为【无条件 rAF 推相机】（2026-11-04 第四次修，前三次都没转）
//
//   三家文档说得很清楚：
//     three.js OrbitControls  →「if this is enabled, you must call update() in your animation loop」
//     StackOverflow           →「autoRotate only works if you call controls.update() in your animation loop.
//                                You can't use automatic rotation with on-demand rendering」
//     而 3d-force-graph 源码   → this.autoRotate && this.state === NONE && this._rotateLeft(...)
//                                **state 必须是 NONE**，否则 autoRotate 被跳过
//
//   -> 依赖 controls 有三个前置条件（拿到实例 / 每帧 update / state 为 NONE），
//      任何一个不满足就静默不动 —— 而我看不到浏览器，无法判断卡在哪。
//
//   -> 所以放弃 controls，直接每帧写相机位置：**这条路只有两个已知量（角度、半径），
//      没有第三方内部状态，数学上必然转。**
let _ang = 0.6, _frames = 0, _last = 0;
function spinLoop(ts){
  if (!_last) _last = ts;
  const dt = Math.min(64, ts - _last);   // 限步长，切标签页回来不会瞬移
  _last = ts;
  _ang += dt * 0.00022;                  // 约 28 秒一圈
  _frames++;
  try {
    const r = 1400 * Math.cos(0.0);
    G.cameraPosition({
      x: r * Math.cos(_ang),
      y: 620,
      z: r * Math.sin(_ang)
    });
    G.lookAt(0, 0, 0);
  } catch (e) { return; }
  if (_frames % 10 === 0) {
    const el = document.getElementById("stat");
    if (el) el.setAttribute("data-spin", "f=" + _frames + " a=" + _ang.toFixed(2));
  }
  requestAnimationFrame(spinLoop);
}
requestAnimationFrame(spinLoop);

// ★ 用力强度表达「嵌套」（2026-11-04 加）。
//
//   报告说 inclusion 该用【嵌套/边界】编码（位置是最强通道），
//   而我之前用「球壳半径」是【深度】（定量通道排第 6）。
//
//   而 3D 里最接近「嵌套」的不是画一个球把笔记圈起来（球会互相穿插），
//   是【让分类边的力远强于网状边】——
//     category（MOC-笔记）strength 1.0  -> 成员被牢牢拉到 MOC 周围
//     moc_moc            strength 0.6
//     笔记-笔记          strength 0.05   -> 松散，自由展开
//   于是每个 MOC 自然形成一个「星团」，成员围绕它，而星团之间被网状边轻连。
//   那就是「嵌套」在力导向里的等价物 —— 而它不需要我算圆的位置。
let ALL = null;
let FOCUS = null;
try {
  const _ls = G.d3Force("link");
  if (_ls) {
    if (_ls.strength) {
      _ls.strength(l => {
        const k = l.kind || "";
        if (k === "category") return 1.0;
        if (k === "moc_moc") return 0.8;
        return 0.06;
      });
    }
    if (_ls.distance) {
      _ls.distance(l => (l.kind === "category" || l.kind === "moc_moc") ? 45 : 130);
    }
  }
  // 斥力：默认 -30 对 1,403 个节点远远不够，全被压成一个球
  const _ch = G.d3Force("charge");
  if (_ch && _ch.strength) _ch.strength(-160);
} catch (e) { /* d3Force API 变化就退回默认 */ }
G.onNodeClick(n => {
    if (!ALL) ALL = G.graphData();
    if (FOCUS === n.id) {                              // 再点一次取消
        FOCUS = null;
        if (ALL) { G.graphData(ALL); ALL = null; }
        return;
    }
    FOCUS = n.id;
    const keep = new Set([n.id]);
    const cur = G.graphData();
    cur.links.forEach(l => {
        const s = l.source && l.source.id, t = l.target && l.target.id;
        if (s === n.id) keep.add(t);
        if (t === n.id) keep.add(s);
    });
    const nodes = cur.nodes.filter(x => keep.has(x.id));
    const ids = new Set(nodes.map(x => x.id));
    const links = cur.links.filter(l => ids.has(l.source.id) && ids.has(l.target.id));
    G.graphData({nodes: nodes, links: links});
    document.getElementById("stat").textContent =
        "聚焦 " + (n.name || n.id) + " · " + nodes.length + " 节点 · " + links.length + " 边";
});
// ★ 平面 2.5D（2026-11-04 加）。
//
//   力导向在 3D 里自然成球 —— 因为各方向没有约束，对称就是默认。
//   而那正是「用【深度】编码层级」的来源（球壳半径 = 深度，Munzner 排第 6）。
//
//   平面的做法不是「关闭 3D」，是把 y 固定为 0：
//     -> 力只在 xz 平面里算，于是节点铺成一张网
//     -> 而「深度」这个弱通道消失，剩下的只有【位置】（最强通道）
//     -> 那时 MOC 强吸引形成星团 = 「点在圆内」的近似，
//        人在平面里读「包含」比在球里读「半径」快得多
//
//   代价：失去「旋转遍历」—— 而那是 3D 唯一真正值得保留的东西。
//   所以两者并存：flat 看结构，force 转着看探索。
function applyFlat(on){
  const D3 = G.graphData();
  D3.nodes.forEach(n => {
    if (on) { n.fy = 0; G.nodeRel(n)({x: n.x || 0, y: 0, z: n.z || 0}, 700); }
    else { n.fy = undefined; }
  });
}
function build(){
  let links = M ? D.strong.filter(l => String(l.source).startsWith("moc:") && String(l.target).startsWith("moc:"))
                : D.strong.slice();
  if (W && !M) links = links.concat(D.weak);
  const keep = new Set();
  links.forEach(l => { keep.add(l.source); keep.add(l.target); });
  const nodeById = new Map(D.nodes.map(n => [n.id, n]));
  // ★ 默认隐藏「没有任何边」的节点（2026-11-04 修「太密集」）。
  //
  //   实测 224 个孤岛（度数 0）—— 它们在球里是飘着的一团，而看不到任何结构。
  //   而那 207 个（修过 topic_member 之后）正是「还没连上任何主题」的条目。
  //   隐藏不等于删除：勾上「显示孤岛」就回来。
  const nodes = M ? D.nodes.filter(n => n.kind === "moc")
                  : (SHOW_ISO ? D.nodes : D.nodes.filter(n => keep.has(n.id)));
  const ids = new Set(nodes.map(n => n.id));
  const L = links.filter(l => ids.has(l.source) && ids.has(l.target))
                 .map(l => ({source: nodeById.get(l.source), target: nodeById.get(l.target)}));
  if (LAYOUT === "radial") {
      G.dagMode(M ? "radialout" : null).dagLevelDistance(28);
  } else {
      G.dagMode(null);
  }
  G.graphData({nodes: nodes, links: L});
  applyFlat(LAYOUT === "flat");
  if (LAYOUT === "shell") setTimeout(() => applyShell(600), 300);
  if (LAYOUT === "helix") setTimeout(applyHelix, 300);
  document.getElementById("stat").textContent = nodes.length + " 节点 · " + L.length + " 边";
  document.title = "B站知识库 · " + nodes.length + " 节点 " + L.length + " 边";
}
build();
// 全部铺开后自动适配视野 —— 否则 1,403 个点会有一部分在屏幕外
setTimeout(() => { try { G.zoomToFit(900, 40); } catch (e) {} }, 2500);
document.getElementById("w").onchange = e => { W = e.target.checked; build(); };
document.getElementById("m").onchange = e => { M = e.target.checked; build(); };
document.getElementById("iso").onchange = e => { SHOW_ISO = e.target.checked; build(); };
document.querySelectorAll('input[name="L"]').forEach(el => {
  el.onchange = e => { LAYOUT = e.target.value; build(); };
});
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
    # ★ 内联渲染库（2026-11-04 加）。
    #
    #   为什么：之前用 <script src="//unpkg.com/3d-force-graph">，而那是
    #   「协议相对」URL —— 在 file:// 下会解析成 file://unpkg.com/...，必然失败。
    #   **改 https:// 能修，但那还要联网，而双击打开的直觉是「它就该能看」。**
    #
    #   所以：库文件放到 output/vendor/（1.3 MB，含 three.js 的 standalone 版），
    #   生成时内联进 HTML —— 于是产物 4 MB 但**零网络依赖**，双击即看。
    #   没有 vendor 文件时退回 CDN（并保留「加载失败」的可见提示）。
    _v = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                      "vendor", "3d-force-graph.min.js")
    if os.path.exists(_v):
        try:
            _lib = open(_v, encoding="utf-8").read()
            html = html.replace(
                '<script src="https://unpkg.com/3d-force-graph"></script>',
                "<script>" + _lib + "</script>")
        except OSError:
            pass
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
