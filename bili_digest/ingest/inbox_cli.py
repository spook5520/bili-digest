"""dsh-superagent bridge: Bilibili DMs and @-mentions as JSON events, plus one reply. """

import argparse
import contextlib
import os
import re
import io
import json
import sys
import tempfile
from datetime import datetime

from bili_digest.ingest.bili_inbox import REPLY_LIMIT


# ── 命令：在 CLI 层拦截，不产出 Trigger、不调模型 ──
#
# 码取子命令首字母而不是编号：长度一样，但看一眼菜单就知道该敲哪个。
# 数字前缀保留为别名，因为按错顺序记的是它。
COMMANDS = {
    "s": ("search", "库里搜"),
    "e": ("expand", "展开上下文"),
    "w": ("why", "条目详情"),
    "t": ("stats", "统计"),
    "g": ("gaps", "缺口"),
    "p": ("popularity", "热度"),
    "h": ("highlights", "高能时刻"),
    "k": ("trends", "趋势"),
    "i": ("discover", "搜候选"),
    "a": ("discover", "采纳候选"),
}

# 别名照旧编号走，不跟 COMMANDS 的当前顺序对齐：人会记住自己敲过的那个数字，
# 重排菜单不该让 /3 突然换成别的命令。菜单里因此不印序号，只按用途分组。
ALIASES = {"1": "s", "3": "w", "4": "e", "5": "t", "6": "g"}

# 菜单分组按「你想干什么」而不是子命令首字母。
#
# 主菜单只放真的会反复用的三条。依据是本机实测：20 条白名单消息里命令只占 6 条，
# 其中 5 条是 /help —— 也就是说除了问「有什么命令」，没人用过任何一条。
# Google 的对话设计指南把话说得更直接：「adapt to the user's word choices,
# instead of forcing the user to memorize a set of commands」。
# 所以命令是快捷方式，不是说明书：核心三条进菜单，其余折进 /help all。
# 删掉菜单条目不等于删能力 —— /t /g /p /h /k 仍然可用，只是不再占据第一屏。
GROUPS = (
    ("找", ("s",)),
    ("存", ("i", "a")),
)
# 参数说明与「落到哪个子命令」是两件事，分开写；缺一个就说明这条命令要参数。
ARGS = {"s": "词", "e": "块号", "w": "条目", "h": "视频号", "k": "数字|词", "i": "关键词", "a": "序号"}

# 不用 ASCII 表格：私信是纯文本、无等宽字体，表格在手机上必然错位
# （ASCII 图表的通行规范也要求 fenced code block + 固定宽度，这里两者都没有）。
# 箭头分组 + 行内分隔符在任何客户端都不会散架。
HELP_TEXT = "\n".join(
    ["可用命令 · 直接发，不走模型", ""]
    + [line for title, codes in GROUPS for line in
       ["→ " + title] + ["  /" + code + ((" " + ARGS[code]) if ARGS.get(code) else "") + " · " + COMMANDS[code][1]
                         for code in codes] + [""]]
    + ["/help · 这张表", "/help all · 其余命令与别名", "",
       "也可以直接说人话：",
       "  「库里有讲 X 的吗」  → 检索",
       "  「帮我存这个视频」    → 入库", ""])

HELP_ALL = """全部命令与别名

别名沿用旧编号：1=s 3=w 4=e 5=t 6=g

/s <词>      混合检索。问「库里有没有讲 X 的」也可以直接说
/e <块号>    展开一个块的上下文
/w <条目>    条目详情：摘要/要点/观众视角/评分
/t           库统计
/g           库缺口
/p           按热度排序
/h <视频号>  弹幕密度高的段落，并判别叫好还是争论
/k <数字>    近期热点 N 条
/k <词>      该词的首发
/i <关键词>  联网搜索候选，列出序号
/a <序号>    采纳上次候选，如 /a 1,3

其余内容交给助手判断。"""


# stats 的原始输出是给机器看的矩形 dump（items / blocks / by_kind 十几个字段），
# 484 字还顶到平台上限。命令回复是给人看的，压成两句。
_KIND_LABEL = {"subtitle": "字幕", "comment": "评论", "danmaku": "弹幕",
               "subtitle_seg": "字幕段", "summary": "摘要", "key_points": "要点",
               "insights": "洞察", "audience": "观众视角", "meta": "元数据"}
_SHOW_KINDS = ("subtitle", "comment", "danmaku")


def _clip_plain(text, limit):
    """卡片标题里的极简截断：不加省略号以外的修饰，长度按字符算够用了（标题短）。"""
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _wan(n):
    n = int(n)
    return ("%.1f 万" % (n / 10000.0)) if n >= 10000 else str(n)


def stats_rows():
    """stats → [(标签, 值)]，供卡片渲染；拿不到结构时返回空列表（调用方退回文本）。"""
    text = _kb("stats")
    mi = re.search(r"^\s*items\s+(\d+)", text, re.M)
    mb = re.search(r"^\s*blocks\s+(\d+)", text, re.M)
    if not (mi and mb):
        return []
    kinds = dict(re.findall(r"^\s+(\w+)\s+(\d+)\s*$", text, re.M))
    rows = [("视频条目", mi.group(1)), ("素材块", _wan(mb.group(1)))]
    for k in _SHOW_KINDS:
        if k in kinds:
            rows.append((_KIND_LABEL[k], _wan(kinds[k])))
    return rows


def summarize_stats(text):
    """把 stats 的矩形 dump 压成两句人话。

    解析不出来就原样返回 —— 宁可不好看，也不要因为字段改名而吞掉信息。
    """
    # items 顶格、blocks 缩进两格，所以两处都容忍前导空白。
    mi = re.search(r"^\s*items\s+(\d+)", text, re.M)
    mb = re.search(r"^\s*blocks\s+(\d+)", text, re.M)
    if not (mi and mb):
        return text
    kinds = dict(re.findall(r"^\s+(\w+)\s+(\d+)\s*$", text, re.M))
    lines = ["库：%s 个条目 · %s块" % (mi.group(1), _wan(mb.group(1)))]
    body = " · ".join("%s %s" % (_KIND_LABEL[k], _wan(kinds[k])) for k in _SHOW_KINDS if k in kinds)
    if body:
        lines.append(body)
    return "\n".join(lines)


# 本文件在 <root>/bili_digest/ingest/ 下；上溯三级是项目根。
# 子进程必须在这里跑 —— 它用 `-m bili_digest` 启动，而 -m 只认 cwd 下的包，
# 不继承父进程的 sys.path。原来没设 cwd，于是命令能不能用取决于调用方站在哪：
# 从项目根外调用时子进程直接失败，stats_rows() 解析空字符串返回 []，
# 渲染出来的卡片只有标题没有数据 —— 静默的空卡片。
_PKG_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _kb(*argv, limit_seconds=60):
    """跑一次 kb 子命令，返回它的 stdout（失败时返回 stderr 的第一段）。"""
    import subprocess
    try:
        r = subprocess.run([sys.executable, "-m", "bili_digest", *argv],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=limit_seconds, cwd=_PKG_ROOT)
    except subprocess.TimeoutExpired:
        return "（命令超时）"
    return (r.stdout or "").strip() or (r.stderr or "").strip()


# 「库」+ 询问词 —— 这类问句占真实用法的九成，而它要的东西 kb search 直接给得出。
# 判据故意写得很窄：只认「库里有没有 / 库里讲了 / 库中收录」这几种句式，
# 宁可漏掉几条走模型，也不要把「库里条目最多的是什么」这种统计类问句拐到检索里。
_LOOKUP = re.compile(r"库(里|中)?\s*(有没有|有|讲了|讲过|提到了|提到|收录了|收录)")


def looks_like_lookup(text):
    """问句是不是在问库里有没有某内容；是则可以用检索回答，不必进编排。"""
    return bool(_LOOKUP.search(text or ""))


def run_command(text):
    """匹配 /命令；命中则返回要回复的文本，否则返回 None（交给正常流程）。"""
    t = (text or "").strip()
    if not t.startswith("/"):
        return None
    head, _, rest = t[1:].partition(" ")
    cmd, arg = head.lower(), rest.strip()
    if cmd in ("help", "?", "", "0"):
        # /help all 才展开别名与示例：默认那张表要在手机上一屏看完。
        return HELP_ALL if arg.lower() in ("all", "全部") else HELP_TEXT
    cmd = ALIASES.get(cmd, cmd)
    if cmd not in COMMANDS:
        # 未知的斜杠开头文本不吞掉：可能是自然语言，交给上层判断。
        return None
    sub, label = COMMANDS[cmd]
    if cmd in ("s", "e", "w") and not arg:
        return "用法：/%s 参数\n\n%s" % (cmd, HELP_TEXT)
    if cmd == "t":
        # 统计是最常敲的一条，却原来直接把字段 dump 发出来。
        return summarize_stats(_kb("stats"))
    if cmd == "h":
        # highlights 要一个条目或块标识，没有默认值。
        if not arg:
            return "用法：/h 视频号（例如 /h BVxxxxxxxxxx）"
        return "%s：\n%s" % (label, _kb("highlights", arg)[:REPLY_LIMIT])
    if cmd == "k":
        # trends 没有裸调用：--hot N 按数量，--first 词 按首发。
        if arg.isdigit():
            return "%s（近期 %s 条）：\n%s" % (label, arg, _kb("trends", "--hot", arg)[:REPLY_LIMIT])
        if arg:
            return "%s（首发「%s」）：\n%s" % (label, arg, _kb("trends", "--first", arg)[:REPLY_LIMIT])
        return "%s（近期热点）：\n%s" % (label, _kb("trends", "--hot", "8")[:REPLY_LIMIT])
    if cmd == "i":
        # 入库这条主线此前没有短命令：用户在私信里说「帮我存这个视频」要走模型，
        # 而 discover 本来就支持搜索候选 → 按序号采纳，只是没接到命令层。
        if not arg:
            return "用法：/i 关键词（联网搜候选，再用 /a 序号 采纳）\n\n" + HELP_TEXT
        # 联网搜索比本地检索慢，给它 90 秒而不是默认 60。
        return "%s（「%s」）：\n%s" % (label, arg, _kb("discover", "--keyword", arg, limit_seconds=90)[:REPLY_LIMIT])
    if cmd == "a":
        if not arg:
            return "用法：/a 序号（采纳上次 /i 的候选，如 /a 1,3）\n\n" + HELP_TEXT
        # 采纳会触发采集与提炼，给足两分钟；超时也好过卡住整条私信通道。
        return "%s（%s）：\n%s" % (label, arg, _kb("discover", "--adopt", arg, limit_seconds=120)[:REPLY_LIMIT])
    out = (_kb(sub, arg) if arg else _kb(sub))[:REPLY_LIMIT]
    return "%s：\n%s" % (label, out)

# 卡片落在临时目录：它是渲染产物，不进库也不该被当成用户文件。
CARD_DIR = os.path.join(tempfile.gettempdir(), "bili-digest-cards")


def parse_search(text):
    """search 的文本输出 → [{n, tag, text, bv}]。

    行首是 `[N] [标签] 正文 · BV号`。正文可能跨行（实测第 3 条就折过一次），
    所以不以 [N] 开头的行并进上一条 —— 丢掉续行会让图上出现半句话。
    """
    items = []
    for line in text.splitlines():
        st = line.strip()
        if not st:
            continue
        m = re.match(r"^\[(\d+)\]\s*\[([^\]]+)\]\s*(.*)$", st)
        if m:
            # 标签里的 emoji（👍）在没有 emoji 字形的字体里会渲成方框，先去掉再画。
            tag = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F]", "", m.group(2)).strip()
            body = m.group(3)
            bv = ""
            mb = re.search(r"·\s*(BV[0-9A-Za-z]{10})\s*$", body)
            if mb:
                bv, body = mb.group(1), body[:mb.start()].strip()
            items.append({"n": int(m.group(1)), "tag": tag, "text": body, "bv": bv})
        elif items and len(items[-1]["text"]) < 400:
            items[-1]["text"] += " " + st
            mb = re.search(r"·\s*(BV[0-9A-Za-z]{10})\s*$", items[-1]["text"])
            if mb and not items[-1]["bv"]:
                items[-1]["bv"] = mb.group(1)
                items[-1]["text"] = items[-1]["text"][:mb.start()].strip()
    return items


def search_reply(query):
    """检索 → (文本含可点链接, 卡片路径)。

    /s 和「库里有没有讲 X 的」共用这一条路径。为什么自然语言也要给卡片：
    实测那个入口才是人真正在用的（20 条消息里 14 条是自然语言），而它原来只回
    480 字截断的纯文本 —— 卡片的收益在这里最大，不在没人敲的 /s 上。
    """
    from bili_digest.ingest.render_card import render_list_card, save_card

    # 先用正文检索，评论只作补充。
    #
    # 实测（2026-11-25）：默认混合检索下「Docker」返回的 6 条全是观众评论，
    # 一条视频原话都没有；限定 --sources primary 后同样的查询返回 5 条视频原话。
    # 评论的证据链是「视频原话 → 观众用 AI 总结一版 → 我们读评论再提炼 → 你读到」，
    # 比正文弱一档，而混在一起时检索无从分辨 —— 强证据被弱证据稀释了。
    found = _kb("search", query, "--sources", "primary", "--top-k", "6")
    items = parse_search(found)
    degraded = False
    if not items:
        # 正文里确实没有，才退回全来源 —— 但必须在卡片上说明，不能让人以为
        # 这些是视频原话。「弹幕文化」就是这种：库里只有评论，没有正文。
        found = _kb("search", query, "--top-k", "6")
        items = parse_search(found)
        degraded = True
    if not items:
        return None, None
    # 同一视频的不同块会给出同一个 BV：合一行并列序号，既省字数又不丢序号对应。
    grouped = {}
    for it in items:
        if it.get("bv"):
            grouped.setdefault(it["bv"], []).append(str(it["n"]))
    links = "\n".join("%s https://www.bilibili.com/video/%s" % (",".join(ns), bv)
                      for bv, ns in grouped.items())
    head_line = "搜到 %d 条：%s" % (len(items), _clip_plain(query, 24))
    text = (head_line + "\n" + links) if links else head_line
    # 副标题说明证据强度：这是 README 反复强调的 evidence_basis，读者有权知道自己
    # 读到的是原话还是二手转述。
    sub = ("库里没有正文，以下全是评论 —— 结论请自行复核" if degraded
           else "证据：视频原话 · 回序号继续：/a 3 或 /a 1,3")
    img = render_list_card(head_line, items, sub=sub,
                           footer="bili-digest", stamp=datetime.now().strftime("%m-%d %H:%M"))
    os.makedirs(CARD_DIR, exist_ok=True)
    path = save_card(img, os.path.join(CARD_DIR, "search-%s.png" % datetime.now().strftime("%Y%m%d-%H%M%S")))
    return text, path


def render_reply(text):
    """命令 → (要发的文本, 可选的卡片图片路径)。

    以 ! 结尾的卡片命令额外产出一张 PNG。为什么需要：私信单次约 500 字 / 2000 字节，
    长内容只能截断，而截断后的半句话恰恰最没用。图片不受这个上限约束。
    目前只有统计有现成的结构化数据；其余命令仍回文本 —— 宁可少一张图，
    也不要为了凑图把文本硬塞进格子。
    """
    t = (text or "").strip()
    # 默认就给卡片，不再要求敲感叹号。
    #
    # 加 ! 那套是自作聪明：命令的价值在信息量，而文本通道只有 480 字，本来就不够；
    # 让人先记住「加个感叹号才有图」只是多一道心智负担 —— 实测第一反应就是「为啥要多打一个符号」。
    # 需要纯文本的场合（省流量、快速扫一眼）不值得为它牺牲默认体验。
    reply = run_command(t)
    if reply is None or not t.startswith("/"):
        return reply, None
    base = t
    parts = base[1:].split(" ", 1)
    head = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""
    if head == "s":
        if not arg:
            return reply, None
        try:
            text, path = search_reply(arg)
            return (text or reply), path
        except Exception:
            return reply, None
    if head != "t":
        return reply, None
    try:
        from bili_digest.ingest.render_card import render_card, save_card
        rows = stats_rows()
        if not rows:
            return reply, None
        # 第一项是条数、第二项是素材总量：它们撑起主数字与副标题，其余进数据条。
        # KPI 卡片只给一个数没有意义，读者无法判断好坏；主数字旁边必须给出分母。
        headline, subline, body = "", "", rows
        if len(rows) >= 3:
            headline = rows[0][1]
            subline = "%s · %s块素材" % (rows[0][0].replace("视频条目", "个视频"), rows[1][1])
            body = rows[2:]
        img = render_card("库统计", body, headline=headline, subline=subline,
                          note="以弹幕评论为主 · 检索按内容匹配",
                          footer="bili-digest", stamp=datetime.now().strftime("%m-%d %H:%M"))
        os.makedirs(CARD_DIR, exist_ok=True)
        path = save_card(img, os.path.join(CARD_DIR, "stats-%s.png" % datetime.now().strftime("%Y%m%d-%H%M%S")))
        return reply, path
    except Exception:
        # 画不出来就退回文本：卡片是增强，不该成为新的失败点。
        return reply, None


def _utf8():
    # superagent reads stdout as UTF-8; the Windows console default would mangle Chinese.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass


_BV_RE = None


def _extract_bv(text: str) -> str:
    """从一段文字里取出 BV 号；没有就返回空串。"""
    global _BV_RE
    if _BV_RE is None:
        import re as _re
        _BV_RE = _re.compile(r"BV[0-9A-Za-z]{10}")
    m = _BV_RE.search(text or "")
    return m.group(0) if m else ""


def _record_share(msg: dict) -> bool:
    """把私信里的分享卡片记进 shelf 作为「视频来源」—— 但不产生 Trigger。

    ★ 为什么两件事要分开（2026-11-25）：
      原逻辑把分享卡片直接 continue 丢掉，注释理由是对的 ——
      「somebody forwarding a video, not asking the agent for work」，
      它确实不是请求，不该产生 Trigger。
      但它同时是【视频来源】：别人发给我、我大概想看的视频。
      丢掉它等于把三个来源里的一个整个删了（另两个是收藏夹、稍后再看）。

      所以：事件流里仍然不出现（判断保留），但 shelf 里要留痕。

    解析：分享卡片的正文形如「[标题] + 视频链接 + 站点名」，
    标题在方括号里，BV 号在链接里。拿不到 BV 就当没发生。
    """
    try:
        from bili_digest.ingest import bili_shelf as _bs
    except Exception:
        return False
    text = msg.get("text") or ""
    bv = _extract_bv(text)
    if not bv:
        # 有的卡片把链接放在 extras/结构化字段里
        for k in ("bvid", "bv", "url", "link"):
            bv = _extract_bv(str(msg.get(k) or ""))
            if bv:
                break
    if not bv:
        return False
    title = ""
    import re as _re
    mt = _re.match(r"\s*[\[【]([^\]】]{1,120})[\]】]", text)
    if mt:
        title = mt.group(1)
    try:
        con = _bs.connect()
        try:
            return _bs.record_share(con, bv, title, str(msg.get("sender") or ""),
                                    _as_int(msg.get("ts")) or 0)
        finally:
            con.close()
    except Exception:
        return False


def _looks_like_share(text):
    """Tell a forwarded video apart from a request, using the shape the Bilibili client sends.

    A share carries a title in brackets plus a video link and nothing else, while a request adds words
    asking for something to be done with it. Links alone therefore decide nothing: the verb decides.
    """
    import re
    body = (text or "").strip()
    # The client's own share format: a bracketed title followed by the site name. A request written around
    # a link does not carry that trailing brand, so this signature settles the common case without guessing.
    link = re.search(r"(bilibili\.com|b23\.tv|BV[0-9A-Za-z]{10}|\bav\d{6,})", body)
    if body.startswith("【") and link:
        return True
    if not link:
        return False
    request = re.search(
        r"帮我|帮忙|请|能不能|能否|可以|麻烦|总结|摘要|提炼|归纳|整理|翻译|解释|讲讲|说说|"
        r"查一下|找一下|搜一下|看看|读一下|改成|修复|优化|实现|加一个|去掉",
        body)
    return request is None


def _is_chatter(text):
    """Automated greetings and follow notices are not work either."""
    body = (text or "").strip()
    return not body or body.startswith("我们已互相关注") or body.startswith("开始聊天吧")


def _emit(payload):
    # Write UTF-8 bytes directly: a Windows pipe would otherwise re-encode through the ANSI code page
    # and split surrogate pairs, which corrupts the JSON the caller has to parse.
    text = json.dumps(payload, ensure_ascii=False)
    try:
        sys.stdout.buffer.write(text.encode("utf-8"))
        sys.stdout.buffer.flush()
    except AttributeError:
        # 输出流被换成没有 buffer 的对象时（测试里的 StringIO 就是），退回文本写入。
        sys.stdout.write(text)
        sys.stdout.flush()


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _cred():
    from bili_digest.ingest import bili_shelf as bs
    return bs.load_credential()


# 图片连续失败几次就停手。图床或私信在拦的时候，每轮重试只是白费请求，
# 还可能把风控喂得更重 —— 而用户那边文本已经拿到了，图缺席不是故障。
_CARD_FAILS = {"n": 0}


def _send_card(con, cred, m, path, th):
    """发卡片（带熔断）。失败不改调用方的 sent —— 文本才是主交付。"""
    if _CARD_FAILS["n"] >= 3:
        print("    ! 图片连续失败 %d 次，暂不再尝试" % _CARD_FAILS["n"], file=sys.stderr)
        return False
    ok = _quiet(bi._reply_image, con, cred, m, path, False, th)
    _CARD_FAILS["n"] = 0 if ok else _CARD_FAILS["n"] + 1
    return ok


def _quiet(fn, *args, **kwargs):
    """Run a library call whose own progress prints must not pollute the JSON on stdout."""
    noise = io.StringIO()
    with contextlib.redirect_stdout(noise):
        value = fn(*args, **kwargs)
    if noise.getvalue():
        sys.stderr.write(noise.getvalue())
    return value


def cmd_pull(args):
    from bili_digest.ingest import bili_inbox as bi
    from bili_digest.ingest import bili_shelf as bs
    cred = _cred()
    th = bs.Throttle()
    items = []
    skipped = 0
    handled = 0
    # 名单在这里也守一遍。
    #
    # fetch_dms 返回的是【所有】会话的消息，包括 B站 系统通知号。而命令分支
    # （/help /t /g …）在 CLI 层就直接跑 kb 并回复，它不经过 superagent 的
    # intake，所以 policy.sources.bilibili.allowed 管不到它 —— 实测任何人敲 /t
    # 都能拿到库统计。名单有两份，但这里至少要守住自己这一份。
    allowed = set(bi.allowed_talkers())
    if not args.mentions_only:
        for m in _quiet(bi.fetch_dms, cred, th, not args.all):
            if str(m.get("talker") or "") not in allowed:
                skipped += 1
                continue
            # A share card is somebody forwarding a video, not asking the agent for work; keep it out of the
            # event stream so it never becomes a Trigger. --include-shares exists for inspection only.
            #
            # ★ 但「不产生 Trigger」不等于「丢掉」（2026-11-25 修）：
            #   分享卡片是三个视频来源之一（收藏夹 / 稍后再看 / 私信发来），
            #   原先直接 continue，等于把私信这条来源整个删了。
            #   现在先记进 shelf（只记来源），再照旧跳过事件流。
            if not args.include_shares and _as_int(m.get("msg_type")) != 1:
                _record_share(m)
                skipped += 1
                continue
            if not args.include_shares and _looks_like_share(m.get("text")):
                _record_share(m)
                skipped += 1
                continue
            # 闲聊不是来源，也不该入库 —— 它与分享卡片分开判断。
            if not args.include_shares and _is_chatter(m.get("text")):
                skipped += 1
                continue
            # 命令在 CLI 层就地执行并回复，不产出 Trigger：零 LLM、零 Ticket、毫秒级。
            # 只有 /2（问库）需要模型，命令层对它返回 None，落到正常流程。
            # render_reply 而不是 run_command：后者不认 /t! /s 词! 这种带感叹号的
            # 卡片指令，直接用 run_command 会让它们变成「未知斜杠」丢给模型 ——
            # 卡片功能做了却永远走不到（上一版就是这样断在最后一环）。
            reply_text, card_path = render_reply(m.get("text"))
            if reply_text is None and looks_like_lookup(m.get("text")):
                # 「库里有没有讲 X 的」这类问句，kb search 直接答得出（它自己分词，
                # 会忽略模板词）。走这条路是毫秒级，而走编排要一次 Eval + 一个 worker。
                # 回复里明说这是检索结果，避免它被当成一个确定答案。
                # 这个入口才是人真正在用的（20 条消息里 14 条自然语言），原来只回
                # 480 字截断的纯文本。卡片在这里收益最大，不在没人敲的 /s 上。
                # 画不出来就退回纯文本 —— 增强项不该变成新的失败点。
                try:
                    reply_text, card_path = search_reply(m.get("text") or "")
                except Exception:
                    reply_text, card_path = None, None
                if reply_text is None:
                    hits = _kb("search", m.get("text") or "")[:REPLY_LIMIT]
                    reply_text = "从库里检索到的：\n%s\n\n（想要一段整理好的回答，接着问一句就行）" % hits
            if reply_text is not None:
                con = bi.connect(bi.DB)
                try:
                    bi.ensure_table(con)
                    # 幂等：fetch_dms 回的是历史私信而不是"仅未读"，所以同一条命令
                    # 会被每一轮 pull 重新看到。不做去重就会每 120 秒重发一次菜单。
                    # 普通消息靠 intake 按 trigger.id 去重，命令这条路径绕过了它。
                    if not bi.already_done(con, m["msg_id"]):
                        message = {"msg_id": m["msg_id"], "kind": "dm", "talker": m["talker"], "text": reply_text}
                        sent = _quiet(bi._reply, con, cred, message, reply_text, False, th)
                        if sent:
                            bi.record(con, m["msg_id"], "dm", m["talker"], "", "ok", reply_text[:200])
                            # 图是增强，不是必需：文本已经带着链接送达了。
                            # 所以图片失败只记日志，不改 sent、不影响记账。
                            if card_path:
                                _send_card(con, cred, m, card_path, th)
                    handled += 1
                finally:
                    con.close()
                continue
            items.append({
                "id": m["msg_id"],
                "kind": "dm",
                "sender": m["talker"],
                "thread": "dm:" + m["talker"],
                "text": m["text"],
                "msg_type": _as_int(m.get("msg_type")),
                # 毫秒；0 表示 B站没给，TS 侧会退回当前时间
                "ts": _as_int(m.get("ts")),
                "addressed": True,
            })
    if not args.dm_only:
        for m in _quiet(bi.fetch_ats, cred, th):
            items.append({
                "id": m["msg_id"],
                "kind": "at",
                "sender": m.get("talker") or m.get("sender") or "",
                "thread": "at:" + m["msg_id"],
                "text": m["text"],
                "ts": _as_int(m.get("ts")),
                "addressed": True,
            })
    # 说清楚这一轮实际读的是哪个库。cwd（决定 import 到哪个包）和 DB（真正打开的文件）
    # 是两份可能漂移的配置：MCP 那份 cwd 与 Source 这份各写一遍，没有东西保证它们一致。
    # 与其加一个"比对期望值"的机制（那要求期望值本身可信），不如把实际值暴露出来：
    # 不一致时它会在 health 里显形，而不是静默读另一个库。
    # 连名单一起报。谁能派活这件事有两份副本：CLI 认的（KB_INBOX_ALLOW）和
    # superagent policy 里那份 allowed。两边不一致时，命令层守 CLI 这份、
    # Trigger 守 policy 那份 —— 于是同一个人可能能敲 /t 却不能建工单，或者反过来。
    # 与其加同步机制（那要求某一方是权威，而两边都合理地各有主张），
    # 不如各报各的，让不一致在 health 里显形。
    _emit({"items": items, "skipped": skipped, "commands": handled,
           "db": str(bi.DB), "allow": sorted(allowed)})


def cmd_talkers(args):
    from bili_digest.ingest import bili_inbox as bi
    talkers = sorted(bi.allowed_talkers())
    _emit({"talkers": talkers})


def cmd_reply(args):
    # 文本走 stdin 而不是命令行。经过 cmd.exe /c 之后，含中文标点和引号的长文本会被
    # 重新解析并拆坏（实测 argparse 报 usage，重试 5 次全失败）。--text - 表示从 stdin 读。
    if args.text == "-":
        # 直接读字节再按 UTF-8 解码：Windows 的 sys.stdin 会用 locale 编码（cp936）解，
        # 于是 UTF-8 的中文变成 surrogate，随后写 stderr 时炸 UnicodeEncodeError。
        args.text = sys.stdin.buffer.read().decode("utf-8", "replace")
    from bili_digest.ingest import bili_inbox as bi
    from bili_digest.ingest import bili_shelf as bs
    cred = _cred()
    th = bs.Throttle()
    con = bi.connect(bi.DB)
    try:
        # 幂等的第二层。框架的 outbox 保证同一个 message.id 只入队一次，但那防不住
        # 「发出去之后、记账之前进程崩了」——重启会重发。而私信不可撤回，所以这里
        # 按 key 再查一次：发过就当成功，不再发。
        if args.key and bi.already_done(con, args.key):
            _emit({"sent": True, "id": args.id, "skipped": "already-sent"})
            return 0
        bi.ensure_table(con)
        message = {"msg_id": args.id, "kind": args.kind, "talker": args.talker, "text": args.text}
        sent = _quiet(bi._reply, con, cred, message, args.text, args.dry, th)
        if sent and not args.dry:
            # 记在 inbox 那张去重表里，key 是框架的消息 id 而不是 B站 msg_key：
            # 一条出站消息可能在同一个会话里回复多次，而每次 reply 有不同的 id。
            # 状态写 "ok" 而不是 "sent" —— DONE_STATUS 只认 ok/dry/no_bvid，
            # 写别的值会构造一条 already_done 永远查不到的记录（静默失效）。
            bi.record(con, args.key, args.kind, args.talker, "", "ok", args.text[:200])
            # ★ 长回复补一张全文图（2026-11-25）。
            #
            # 文本照发、截断到 REPLY_LIMIT —— 但截掉的常常正是结论。
            # 图不是替代，是补充：图里的字复制不出来、搜不到、链接点不了，
            # 所以链接和「前 480 字」仍靠文本，图只承载长到放不下的那部分。
            # 失败只记日志：文本已经送达，图缺席不是故障。
            if not args.dry and not args.no_card and len(args.text or "") > REPLY_LIMIT:
                try:
                    from bili_digest.ingest.render_card import render_text_card, save_card
                    _first = next((l.strip() for l in (args.text or "").split("\n") if l.strip()), "回复")
                    img = render_text_card(
                        (getattr(args, "title", None) or _first)[:40], args.text,
                        footer="全文 · bili-digest",
                        stamp=datetime.now().strftime("%m-%d %H:%M"))
                    os.makedirs(CARD_DIR, exist_ok=True)
                    _p = save_card(img, os.path.join(
                        CARD_DIR, "reply-%s.png" % datetime.now().strftime("%Y%m%d-%H%M%S")))
                    _quiet(bi._reply_image, con, cred, message, _p, False, th)
                except Exception as _e:
                    print("    ! 长回复转图失败：%s: %s" % (type(_e).__name__, _e),
                          file=sys.stderr)
    finally:
        con.close()
    _emit({"sent": bool(sent), "id": args.id, "dry": bool(args.dry)})
    return 0 if sent or args.dry else 1


def main():
    _utf8()
    ap = argparse.ArgumentParser(description="Bilibili inbox as superagent events")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("pull", help="unread DMs and @-mentions as JSON")
    p.add_argument("--all", action="store_true", help="read every session, not only unread ones")
    p.add_argument("--dm-only", action="store_true")
    p.add_argument("--mentions-only", action="store_true")
    p.add_argument("--include-shares", action="store_true", help="also emit share cards and images (inspection only)")
    p.set_defaults(func=cmd_pull)

    t = sub.add_parser("talkers", help="the allowed sender ids")
    t.set_defaults(func=cmd_talkers)

    r = sub.add_parser("reply", help="reply to one DM")
    r.add_argument("--id", required=True)
    r.add_argument("--talker", required=True)
    r.add_argument("--text", required=True, help="回复正文；传 - 则从 stdin 读（长文本/含引号时用这个）")
    r.add_argument("--kind", default="dm", choices=["dm", "at"])
    r.add_argument("--dry", action="store_true")
    r.add_argument("--key", default="", help="幂等键（框架的消息 id）：同一个 key 只发一次")
    r.add_argument("--no-card", action="store_true",
                   help="长回复不补全文图（图里的字复制不出来，需要纯文本时用）")
    r.add_argument("--title", default=None, help="全文图的标题，缺省取正文第一行")
    r.set_defaults(func=cmd_reply)

    a = ap.parse_args()
    return a.func(a) or 0


if __name__ == "__main__":
    sys.exit(main())