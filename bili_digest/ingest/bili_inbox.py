#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""bili_inbox —— 私信 / @ 触发：发条视频链接就自动总结

用法（B站任意账号 → 给登录的这个号发私信带链接，或在评论区 @ 它）：

    python bili_inbox.py --once              # 处理一轮（演练：只显示会回什么）
    python bili_inbox.py --once --send       # 真的回复
    python bili_inbox.py --loop --send --interval 90
    python bili_inbox.py --check             # 只看凭据与接口是否可用

边界（先写清，避免误解）
    · 只处理【别人发给你的】消息 —— 自己发的会被跳过（sender_uid 过滤）
    · 视频不在收藏夹里也能总结：抓取按 bvid 走，不依赖收藏关系
    · 回复是写操作，比读敏感得多 —— 默认演练模式，加 --send 才真发
    · 幂等：处理过的消息落 inbox_log，重复轮询不会重复总结、不会重复回复

实现取向
    不重写抓取与提炼：走 refine 的三个 step（fetch / import / extract）；
    请求走 bili_shelf.request_json（自带节流、重试、风控退避）。
    本模块只做「收信 → 解析 → 触发 → 回信」这条编排。
"""
import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


import argparse
import json
import re
import sqlite3
import sys
import time
from pathlib import Path

# 统一走 paths 的入口 —— 它除了 UTF-8 还开了【行缓冲】。
# 这两个脚本会长时间后台跑（--loop / 分批抓取），而 Python 的 stdout 在
# 非终端下是块缓冲的：不加这个，日志文件里半天看不到内容，
# 分不清「还在跑」与「已卡死」，只能靠读文件时间戳猜。
from bili_digest.paths import enable_utf8_stdout  # noqa: E402

enable_utf8_stdout()

HERE = Path(__file__).parent

from bili_digest.schema.core_schema import connect, now_sec  # noqa: E402
from bili_digest.paths import DB, bili_uid  # noqa: E402

def allowed_talkers() -> set:
    """允许触发的发送者 uid 白名单（环境变量 KB_INBOX_ALLOW，逗号分隔）

    为什么必须有这一层：私信通道意味着「谁能给你发消息，谁就能用你的知识库」。
    不加限制的话，任何人对这个账号发一条消息就能检索你的全部收藏。
    空值 = 谁都不许（只保留「不回复」的默认），要放行必须显式列出 uid。
    """
    import os
    raw = (os.environ.get("KB_INBOX_ALLOW") or "").strip()
    if not raw:
        # 回退到项目目录的 .env。
        #
        # 为什么必须有这一步：白名单是【配置】，而配置通常写在 .env 里。
        # 只读环境变量的话，「我明明配了」与「它说不在白名单」会同时成立 ——
        # 实测踩到：.env 里写了 KB_INBOX_ALLOW=498382069，
        # 而这里读不到，三条私信被持续拒绝，日志只显示「不在白名单」，
        # 看不出是「没配」还是「配了没读到」。
        #
        # 复用 bili_digest._env_file_value（项目里已有的 .env 读取实现）——
        # 不再写第三份 .env 解析（extract._load_env_file 是唯一实现）。
        try:
            from bili_digest.ingest.fetcher import _env_file_value
            raw = (_env_file_value("KB_INBOX_ALLOW") or "").strip()
        except Exception:
            pass
    return {x.strip() for x in raw.split(",") if x.strip()}


# 研究式意图词 —— 表达的是「给我一段综合」，而不是「列出你有的」。
# 命中任一即走 research（搜集 + 合成），否则走检索（只列清单）。
# 为什么用词表而不是调 LLM 判断：这一层要在【决定花不花钱】之前跑，
# 用 LLM 判断本身就是一次调用；而意图词是有限且稳定的。
RESEARCH_CUES = (
    "需要", "帮我找", "帮我查", "帮我搜集", "搜集", "调研", "汇总", "综述",
    "总结一下", "整理一下", "给我讲讲", "讲讲", "了解一下", "研究",
)
RESEARCH_MIN_LEN = 6      # 太短的话多半是「需要吗」这种闲聊，不触发


def is_research_intent(q: str) -> bool:
    """是不是研究式请求（要一段综合，而非一张清单）"""
    s = (q or "").strip()
    if len(s) < RESEARCH_MIN_LEN:
        return False
    if "http" in s.lower() or "BV" in s or "bilibili.com" in s.lower():
        return False          # 带链接的走抓取那条路
    return any(c in s for c in RESEARCH_CUES)


BV_RE = re.compile(r"(BV[0-9A-Za-z]{10})")
# B站分享链接有两种：/video/BV1xx… 与 /video/av117434220549692。
# 手机端点「分享」给的常是 av 形式 —— 只认 BV 会漏掉一半以上的分享。
AV_RE = re.compile(r"\bav(\d{6,})\b", re.I)
# 回复长度上限。原来写 900，而实测/第三方实现的上限更小：多个独立实现
# （Bilibili Messager、bilibili-mcp、bilibili-agent-mcp）一致给出「单次约 500 字 /
# 2000 字节」。900 个中文字约 2700 字节，超限后 send_msg 返回非 0，而 send_dm 只打一行
# ✗ 就结束 —— 超长回复会静默失败，不重试也不提示用户。留 20 字余量给省略标记。
REPLY_LIMIT = 480
# 截断时补这句，让人知道是被截了而不是内容就这么点。short(text) 是唯一的截断入口。
TRUNCATED_NOTE = "\n…（已截断，内容比这长）"


def short(text: str, limit: int = REPLY_LIMIT) -> str:
    """截到平台上限，并明确标出「被截了」。

    各处原来直接 [ : REPLY_LIMIT]，截断无声：人看到半句话，以为内容就这么多。
    平台超限时 send_msg 返回非 0、send_dm 只打一行 ✗，于是超长回复静默失败 ——
    所以上限要小于平台值，且截断必须可见。
    """
    if len(text) <= limit:
        return text
    return text[:max(0, limit - len(TRUNCATED_NOTE))].rstrip() + TRUNCATED_NOTE


def ensure_table(con) -> None:
    con.executescript("""
    CREATE TABLE IF NOT EXISTS inbox_log (
        msg_id  TEXT PRIMARY KEY,   -- 私信 msg_key / @ 通知 id
        kind    TEXT NOT NULL,      -- dm | at
        talker  TEXT,               -- 发送者 uid
        bvid    TEXT,               -- 解析到的视频
        status  TEXT,               -- ok | no_bvid | failed | dry
        reply   TEXT,               -- 实际（或将要）回复的内容
        ts      INTEGER
    );
    """)
    con.commit()


# 哪些状态算「处理完成」——重复轮询时跳过：
#   ok        真的回复成功了（不会重复打扰对方）
#   dry       演练模式下的「已生成回复」（避免演练时每轮重跑总结，很贵）
#   no_bvid   确认没有视频链接（普通聊天）—— 跳过它【不花 token】，
#             但每轮都要重新拉取那条未读消息并重写一次记录。私信里普通
#             对话占多数，长期挂着会让「拉消息」这个网络请求白跑很多次。
#             解析口径要变时用 --recheck 重扫，不必靠每轮重试来兜。
# 而 failed 不算：它表示「这次没办成」，下轮重试是对的。
DONE_STATUS = ("ok", "dry", "no_bvid")


def already_done(con, msg_id: str) -> bool:
    # 占位符按 DONE_STATUS 的长度生成 —— 写死 (?,?) 会在集合扩容时静默出错
    # （实测：加了第三个状态后报 "statement uses 3, and there are 4 supplied"）
    ph = ",".join("?" * len(DONE_STATUS))
    return con.execute(
        f"SELECT 1 FROM inbox_log WHERE msg_id=? AND status IN ({ph})",
        (msg_id, *DONE_STATUS)).fetchone() is not None


def record(con, msg_id, kind, talker, bvid, status, reply) -> None:
    con.execute("INSERT OR REPLACE INTO inbox_log"
                "(msg_id,kind,talker,bvid,status,reply,ts) VALUES(?,?,?,?,?,?,?)",
                (msg_id, kind, talker, bvid, status, (reply or "")[:4000],
                 now_sec()))
    con.commit()


def parse_video_ref(*texts) -> tuple:
    """解析视频引用 —— 返回 ("bv", "BV…") / ("av", "123…") / (None, None)

    只负责识别，不做网络请求：av → BV 的换算要调接口，放在 handle_once 里，
    这样解析函数保持纯的、可单测。
    """
    for t in texts:
        if not t:
            continue
        m = BV_RE.search(str(t))
        if m:
            return "bv", m.group(1)
        m = AV_RE.search(str(t))
        if m:
            return "av", m.group(1)
    return None, None


def av_to_bvid(cred: dict, aid: str, th) -> str | None:
    """av 号 → BV 号（项目内部一律用 BV 做标识与目录名）

    ★ 先做【位数检查】—— 这是实测踩出来的：

    B站有两种 av 号：
      旧式   av170001             6~10 位
      新式   av117441451525192    15 位（BV 号的十进制表示）

    而人手抄/复制时容易【漏位数】：实测有人给的是「av117441525192」（12 位），
    真实的 aid 是「117441451525192」（15 位）—— 少了中间三位。
    此时 API 返回 -404「啥都木有」，和「视频真的被删」长得一模一样，
    光看报错根本分不清是号码错了还是内容没了。

    位数不符时【当场报出来】并说明可能漏了数，比等 API 404 有用得多。
    """
    from bili_digest.ingest import bili_shelf as bs
    s = str(aid or "").strip()
    if not s.isdigit():
        print(f"    ! av{s} 不是纯数字")
        return None
    if len(s) < 6:
        print(f"    ! av{s} 只有 {len(s)} 位 —— 旧式 av 号至少 6 位，可能是复制时截断了")
        return None
    if 11 <= len(s) <= 14:
        print(f"    ! av{s} 是 {len(s)} 位 —— 新式 av 号是 15 位、旧式是 6~10 位，"
              f"这个长度不属于任何一种，很可能【中间漏了几位】。"
              f"请回原页面重新复制完整链接。")
        return None
    d = bs.request_json(
        f"https://api.bilibili.com/x/web-interface/view?aid={s}", cred, throttle=th)
    if d.get("code") != 0:
        print(f"    ! av{s} 换 BV 失败 code={d.get('code')} {d.get('message')}"
              f"（位数正常，所以更可能是视频已被删除/设为私密，"
              f"或需要登录态）")
        return None
    return (d.get("data") or {}).get("bvid")


def dm_text(msg: dict) -> str:
    """私信正文 —— 文本(1)与分享卡片(7)都要能取出可用文本"""
    raw = msg.get("content") or ""
    try:
        c = json.loads(raw)
    except Exception:
        return str(raw)
    if not isinstance(c, dict):
        return str(raw)
    parts = [str(c.get("content") or "")]
    for k in ("title", "bvid", "url", "jump_url", "desc"):
        if c.get(k):
            parts.append(str(c[k]))
    return " ".join(p for p in parts if p)


def fetch_dms(cred: dict, th, only_unread: bool = True) -> list:
    """拉私信 —— 会话列表 → 每个有未读的会话拉最近消息"""
    from bili_digest.ingest import bili_shelf as bs
    me = str(cred.get("dedeuserid") or "")
    out = []
    d = bs.request_json(
        "https://api.vc.bilibili.com/session_svr/v1/session_svr/get_sessions"
        "?session_type=1&group_fold=1&unfollow_fold=0&sort_rule=2&build=0&mobi_app=web",
        cred, throttle=th)
    if d.get("code") != 0:
        print(f"  ! 会话列表拉取失败 code={d.get('code')} {d.get('message')}")
        return out
    for s in (d.get("data") or {}).get("session_list") or []:
        if s.get("session_type") != 1:
            continue                      # 只处理 1v1 私信，跳过粉丝团等
        if only_unread and not s.get("unread_count"):
            continue
        talker = s.get("talker_id")
        d2 = bs.request_json(
            "https://api.vc.bilibili.com/svr_sync/v1/svr_sync/fetch_session_msgs"
            f"?talker_id={talker}&session_type=1&size=20", cred, throttle=th)
        if d2.get("code") != 0:
            continue
        for m in (d2.get("data") or {}).get("messages") or []:
            if str(m.get("sender_uid")) == me:
                continue                  # 自己发的不处理
            # msg_type 1 is plain text; 7 is a share card (video, column, live), 2 an image. The share
            # titles look like message text once flattened, so downstream filters need the raw type.
            # ★ 带上 timestamp（B站给的是【秒】，统一成毫秒）。
            #   不带的话，下游每条 Trigger 的 at 只能取「发现它的那一刻」——
            #   面板排序、时序统计、Chain of Recall 全都建立在假时间上，
            #   误差最大一个轮询周期（默认 120 秒）。
            out.append({"msg_id": str(m.get("msg_key")), "kind": "dm",
                        "talker": str(talker), "text": dm_text(m),
                        "msg_type": m.get("msg_type"),
                        "ts": int(m.get("timestamp") or 0) * 1000})
    return out


def fetch_ats(cred: dict, th) -> list:
    """拉 @ 通知"""
    from bili_digest.ingest import bili_shelf as bs
    out = []
    d = bs.request_json("https://api.bilibili.com/x/msgfeed/at?build=0&mobi_app=web",
                        cred, throttle=th)
    if d.get("code") != 0:
        print(f"  ! @ 通知拉取失败 code={d.get('code')} {d.get('message')}")
        return out
    for it in (d.get("data") or {}).get("items") or []:
        item = it.get("item") or {}
        # 被 @ 的那条评论 = source_id；它的根评论 = root_id（楼中楼时两者不同）。
        # 回复接口要求 root 是楼根、parent 才是被回复的那条 —— 都填同一个值
        # 会把回复挂到错误的位置（在楼中楼里表现为"回复到了楼外"）。
        src = str(item.get("source_id") or "").strip()
        root = str(item.get("root_id") or "").strip()
        rpid = src or str(it.get("id") or "")
        out.append({
            "msg_id": "at:%s" % it.get("id"),
            "kind": "at",
            "talker": str((it.get("user") or {}).get("mid") or ""),
            # source_content 是「@ 我时说/写的内容」——那正是要当作查询的文本
            "text": " ".join(str(item.get(k) or "")
                             for k in ("source_content", "title", "uri")),
            "oid": str(item.get("subject_id") or ""),
            "rpid": rpid,
            "root": root or rpid,
            # 与私信同一约定：毫秒。@ 通知的 at_time 是秒。
            "ts": int(it.get("at_time") or 0) * 1000,
        })
    return out


def pick_original(con, uid: str):
    """挑一句原话配时间戳 —— 取 subtitle_seg 里最长的那段

    为什么取最长：短段多是「嗯」「对」这类口播碎片，信息量低；
    最长的那段通常是 UP 在完整讲一件事。

    返回 (text, offset_sec) 或 None。
    """
    try:
        r = con.execute(
            "SELECT text, offset_sec FROM content_block "
            "WHERE item_uid=? AND kind='subtitle_seg' AND offset_sec IS NOT NULL "
            "AND LENGTH(text) BETWEEN 40 AND 200 "
            "ORDER BY LENGTH(text) DESC LIMIT 1", (uid,)).fetchone()
        if r:
            return (r[0], r[1])
    except Exception:
        pass
    return None


def related_in_library(con, uid: str, limit: int = 3) -> list:
    """这条视频和库里其它条目的关系 —— 用 topic_member 纯 SQL，不碰向量

    为什么不走 kb_related（它要加载 usearch 索引）：
      私信回复是秒级的短消息，加载 275MB 索引要 0.4~1.5 秒，不值得；
      而「同主题」这个信号 topic_member 里本来就有（3996 条成员关系）。

    返回 [(title, 共同主题, 那块视频有没有正文)]，最多 limit 条。
    """
    try:
        rows = con.execute("""
            SELECT i2.uid, i2.title, t1.topic,
                   EXISTS(SELECT 1 FROM content_block cb
                          WHERE cb.item_uid = i2.uid
                            AND cb.kind IN ('subtitle', 'subtitle_seg')) AS has_text
            FROM topic_member t1
            JOIN topic_member t2 ON t2.topic = t1.topic AND t2.item_uid != t1.item_uid
            JOIN item i2 ON i2.uid = t2.item_uid
            WHERE t1.item_uid = ?
            GROUP BY i2.uid
            ORDER BY has_text DESC, i2.saved_at DESC
            LIMIT ?""", (uid, limit)).fetchall()
        return [(r[1], r[2], bool(r[3])) for r in rows]
    except Exception:
        return []


def compose_reply(title: str, d: dict, related: list = None,
                  original: tuple = None) -> str:
    """把提炼结果拼成【给人看】的回复

    与 kb_mcp 的输出刻意不同：那边是给模型读的 JSON（带数据边界声明），
    这边是给人读的短消息 —— 越干净越好，不带任何给模型看的标记。

    related：同主题的其它条目（来自 related_in_library）。
      这一段是「别的私信 bot 给不了」的东西 —— 它们只能总结你发的那一条，
      而这里能说「这条和你收藏里的哪几期是同一个主题、其中哪几期有原话」。
    """
    title = (title or "总结").strip()
    # 标题本身常带【】：再包一层会变成【【…】】。已有就原样用。
    lines = [title if title.startswith("【") else "【%s】" % title]

    # ★ 结论前置（BLUF）—— 这是本轮最重要的一改，依据是 LY×北大那条实验：
    #   「信息充实度在 300~400 字附近饱和」——300 字之后加的内容不会让人觉得
    #   「信息更多」，只会觉得「更长」。所以不该压字数，该把「要读什么决定」提到第一行。
    #
    #   拿什么当结论：insights[0]。它本来就是提炼里最接近「核心发现」的那条
    #   （实测：它是「具体可操作的判断」，而 summary 是「这是 UP 主 X 对 Y 的介绍」）——
    #   前者能回答「值不值得看」，后者只回答「这是什么」。
    #
    #   注意：BLUF 是写作惯例，没有对照实验证明它提高理解度（另一路搜了，
    #   只找到军方规范与新闻倒金字塔）。这里用它是因为「第一句是空话」这件事本身
    #   可判，不依赖 BLUF 的效果证据。
    _ins0 = next((i.get("claim") for i in (d.get("insights") or [])
                  if isinstance(i, dict) and i.get("claim")), None)
    if _ins0:
        lines += ["", str(_ins0).strip()]
    # ★ 摘要截到 120 字。实测输出 200+ 字，在手机上要划两屏才看到要点 ——
    #   而私信这条消息的作用是「决定要不要点开看」，不是「把内容说完」。
    #   保留第一句（通常是「这是什么」），后面的细节交给要点。
    # 摘要只在【没有洞察可当结论】时兜底 —— 有洞察时它和上面的结论重复，
    # 而私信要的是「值不值得看」，不是「这是什么」。
    _sm = str(d.get("summary") or "").strip()
    if _sm and not _ins0:
        if len(_sm) > 100:
            _cut = max(_sm.rfind("。", 0, 100), _sm.rfind("；", 0, 100))
            _sm = _sm[: _cut + 1] if _cut >= 40 else _sm[:100] + "…"
        lines += ["", _sm]
    # key_points 的元素是 {"point": …, "cites": [...]} —— 不是纯字符串。
    # 直接 str() 会把整个 dict 打给用户（实测踩到）。
    def _pt(k):
        return (k.get("point") if isinstance(k, dict) else str(k)) or ""

    # 要点 4 条 → 3 条。依据：6 行已经占满私信可视区，而前 3 条通常覆盖主干。
    # （这是「10 块里能撑起要点的通常只有 2~3 块」这个分布推出来的，不是文献说的）
    kps = [t for t in (_pt(k) for k in (d.get("key_points") or [])) if t][:3]
    if kps:
        lines += [""] + ["· %s" % k for k in kps]
    # ★ 引一句原话 + 时间戳 —— 这是这个库的独有能力，而摘要与要点都给不了它。
    #   key_points 是纯字符串（实测：没有 cites、没有时间），所以只能从
    #   subtitle_seg 里取一段带 offset_sec 的。取最长的那段（信息量最大）。
    # 只有【确实有提炼结果】时才说「这条没字幕」——
    # 空数据（{}）是「还没提炼」，不是「没字幕」，那时什么都不该说（会留空段）。
    if original is None and (d.get("summary") or d.get("key_points") or _ins0):
        lines += ["", "（这条没有字幕，所以引不了原话）"]
    if original:
        _txt, _off = original
        _m, _s = divmod(int(_off), 60)
        _ts = ("%02d:%02d" % (_m, _s)) if _m < 60 else ("%d:%02d" % (_m // 60, _m % 60))
        # 截 60 字：subtitle_seg 是空格分隔的字幕词，没有句读，143 字连成一片读不动。
        # 60 字在手机上约两行，够看出「这句在讲什么」，又不至于塞满屏。
        _q = _txt.strip().replace(" ", "")
        lines += ["", "原话（%s）：" % _ts,
                  "「%s%s」" % (_q[:60], "…" if len(_q) > 60 else "")]

    # 洞察已在顶部当结论用过了 —— 不再重复。
    # 也不再列「再看：」——私信场景用户只要「值不值得看」，多给一条洞察是噪音。
    # （实测：原来那段「洞察」在私信里占 3 行，而它提供的信息量与顶部那句结论高度重叠）
    # ★ 这一段是差异化：库里同主题的还有哪些，其中有没有带原话的
    #   只列 3 条，且优先列「有正文」的 —— 那才是能真正回答问题的
    if related:
        _with_text = [r for r in related if r[2]]
        lines += ["", "你收藏里同主题的还有："]
        for t, topic, has_text in related[:3]:
            mark = "" if has_text else "（无字幕）"
            lines.append("· %s%s  · %s" % ((t or "")[:26], mark, (topic or "")[:10]))
        if _with_text:
            lines.append("  其中 %d 条有原话可引" % len(_with_text))

    # 无内容时不留空段（否则会出现「【标题】\n\n— …」这种空档）
    if len(lines) > 1:
        lines.append("")
    lines.append("— bili-digest 自动总结")
    return short("\n".join(lines))


def _reply(con, cred: dict, m: dict, text: str, dry: bool, th) -> bool:
    """统一回复入口 —— 私信走私信、@ 走评论，免得每处都写一遍分支

    ★ 这里同时是【唯一的对外动作出口】，所以预算闸与记账都放在这一处，
      不散到四个调用点（规则性：约束写成规则，不是每个调用点的 if）。

      只对【真发】扣额度：演练不改外部状态，扣额度会让「先看一眼」
      变成有成本的试探，人就不敢演练了 —— 而演练正是最该鼓励的动作。

      reversible=False：发出去的消息撤不回来。账本要如实标这一条，
      否则「可撤销」这个词会用在一个不可撤销的动作上。
    """
    from bili_digest.quality import budget as _bg
    if not dry:
        _bg.check(con, actor="inbox", step="inbox_reply", inbox=1)
    sent = (send_dm(cred, m["talker"], text, dry, th) if m["kind"] == "dm"
            else reply_at(cred, m, text, dry, th))
    if not dry:
        _bg.record(con, actor="inbox", step="inbox_reply",
                   status="ok" if sent else "fail", rows=0, reversible=False,
                   detail=f"{m['msg_id']} {m['kind']}")
    return sent


def _reply_image(con, cred: dict, m: dict, path: str, dry: bool, th) -> bool:
    """发一张图片卡片。走和 _reply 同一道预算闸与账本。

    为什么不直接调 send_dm_image：_reply 的注释写着「这里是唯一的对外动作出口，
    预算闸与记账都放在这一处」。图片同样是不可撤销的对外动作，绕过这道口子会让
    账本少掉一部分真实开销 —— 而账本正是「要不要继续用」的唯一依据。

    上传失败不算一次发送（没出网），直接返回 False，让调用方保持文本可用。
    """
    from bili_digest.quality import budget as _bg
    image = upload_bfs(cred, path)
    if not image:
        return False
    if not dry:
        _bg.check(con, actor="inbox", step="inbox_reply", inbox=1)
    sent = send_dm_image(cred, m["talker"], image, dry, th)
    if not dry:
        _bg.record(con, actor="inbox", step="inbox_reply",
                   status="ok" if sent else "fail", rows=0, reversible=False,
                   detail="%s image" % m["msg_id"])
    return sent


def summarize_existing(con, bvid: str) -> tuple:
    """库里已有这条：直接取提炼结果拼回复

    不抓取也不调 LLM —— 用户选中的候选本来就在库里，没必要再花一次钱。
    这正是「检索不必调 LLM」在选定环节的延续。
    """
    from bili_digest.distill import extract as ex
    uid = bili_uid(bvid)
    d = ex.get_derived(con, uid) or {}
    if not d.get("summary"):
        return None, "库里这条还没有提炼结果（可以发它的链接让我抓取提炼）"
    row = con.execute("SELECT title FROM item WHERE uid=?", (uid,)).fetchone()
    return compose_reply(row["title"] if row else bvid, d,
                         related_in_library(con, uid),
                         pick_original(con, uid)), ""


def summarize(con, bvid: str, th, verbose: bool = True) -> tuple:
    """抓取 → 入库 → 判定 → 提炼，返回 (回复文本, 错误说明)

    走 refine 的既有三步，不另写抓取：那里的 sources 参数直接决定风控压力，
    私信场景用 meta,sub,dm,reply（少了广告段，省一次请求）。
    """
    from bili_digest.ingest import refine as rf
    if verbose:
        print(f"    抓取 {bvid} …")
    ok, msg = rf.step_fetch(bvid, sources="meta,sub,dm,reply")
    if not ok:
        return None, f"抓取失败：{str(msg)[:80]}"
    r = rf.step_import(con, bvid)
    if r.get("error"):
        return None, f"入库失败：{r['error']}"
    uid = bili_uid(bvid)
    rf.step_judge(con, uid)
    rf.step_extract(con, uid)
    # 新抓的内容要进索引 —— 少了这一步，刚总结的视频在后续检索里查不到。
    # step_index 是增量的（只编码新增块），实测一条视频约 1~2 秒。
    rf.step_index(verbose=False)
    from bili_digest.distill import extract as ex
    d = ex.get_derived(con, uid) or {}
    if not d.get("summary"):
        return None, "素材不足（可能没有字幕/评论），无法总结"
    row = con.execute("SELECT title FROM item WHERE uid=?", (uid,)).fetchone()
    return compose_reply(row["title"] if row else bvid, d,
                         related_in_library(con, uid),
                         pick_original(con, uid)), ""


def ensure_pending_table(con) -> None:
    """记下每个对话「上一轮给出的候选」，好让用户回一个序号就能选定

    没有它就没法做「先给候选、再选一条」——序号必须能对应回具体视频。
    """
    con.executescript("""
    CREATE TABLE IF NOT EXISTS inbox_pending (
        talker TEXT PRIMARY KEY,
        query  TEXT,
        items  TEXT,
        ts     INTEGER
    );
    """)
    con.commit()


def save_pending(con, talker: str, query: str, items: list) -> None:
    ensure_pending_table(con)
    con.execute("INSERT OR REPLACE INTO inbox_pending(talker,query,items,ts)"
                " VALUES(?,?,?,?)",
                (talker, query, json.dumps(items, ensure_ascii=False), now_sec()))
    con.commit()


def load_pending(con, talker: str) -> tuple:
    ensure_pending_table(con)
    r = con.execute("SELECT query, items, ts FROM inbox_pending WHERE talker=?",
                    (talker,)).fetchone()
    if not r:
        return None, []
    import time as _t
    if now_sec() - (r["ts"] or 0) > 900:      # 15 分钟前的候选不再算数
        return None, []
    try:
        return r["query"], list(json.loads(r["items"]) or [])
    except Exception:
        return None, []


def search_local(con, query: str, top_k: int) -> list:
    """第一层：本地检索（零 LLM、零网络）"""
    from bili_digest.retrieve import rag_core as rc
    from bili_digest.retrieve import retrieve as rv
    from bili_digest.paths import VEC
    vi = rc.VectorIndex(str(VEC))
    return rv.retrieve(con, vi, query, granularity="item", top_k=top_k)


def search_web(query: str, top_k: int = 4) -> list:
    """第二层：站内主动搜索（一次 API 调用，无 LLM）

    只在本地命中不足时才走 —— 库里没收录的主题，强行在库里找只会
    给出几个"最近邻"假装命中，不如去站内找真的。
    """
    try:
        from bili_digest.ingest import discover
        rows = discover.do_search(query, page=1, pages=1)
    except Exception as e:
        print("    ! 站内搜索失败：%s: %s" % (type(e).__name__, str(e)[:60]))
        return []
    return [{"web": True, "bvid": r.get("item_id"), "title": r.get("title"),
             "url": r.get("url"), "author": r.get("author_name")}
            for r in rows[:top_k] if r.get("item_id")]


def search_reply(con, query: str, top_k: int = 4, local_min: int = 0) -> tuple:
    """三层里的前两层：本地 + 站内。返回 (回复文本, 候选列表)

    ★ 这一层【不调 LLM】：检索与站内搜索都不花钱（后者只走 B站 API）。
      只有当用户从候选里选定一条时，才进入第三层（抓取 + 提炼）。

    为什么【总是】两边都给，而不是「本地够了就不搜站外」：
      本地检索是语义最近邻，【总有结果】—— 实测「如何用 rust 写操作系统」
      在库里查不到，却仍返回了「SMM 内存读取 / easytier 组网 / 虚拟机选型」
      三条毫不相干的条目。所以「命中了几条」根本不能代表「库里有没有」，
      拿它当门控只会挡住真正该去站内找的那次搜索。
      代价是多一次 B站搜索 API（无 LLM）—— 用这点成本换「不会假装命中」是值得的。
    """
    hits = search_local(con, query, top_k)
    items = [{"in_lib": True, "bvid": h.get("item_uid", "").split(":")[-1],
              "title": h.get("title"), "url": h.get("url"),
              "evidence": (h.get("evidence") or {}).get("text") or h.get("text") or ""}
             for h in hits]
    # 无条件搜站内：本地那几条【不足以说明库里有】——它们是最近邻的产物，
    # 而站内搜索才是「这个主题到底有没有」的真实答案。（见 docstring）
    web = search_web(query, top_k)
    items += web

    if not items:
        return ("没找到相关内容，站内搜索也没有结果。\n\n"
                "换个说法再试（检索按字面+语义匹配，口语化的长句容易失配）。"), []

    lines = ["【%s】" % query.strip()[:40], ""]
    n = 0
    if any(i.get("in_lib") for i in items):
        lines.append("① 已经在库：")
        for i in items:
            if not i.get("in_lib"):
                continue
            n += 1
            lines.append("%d. %s" % (n, (i.get("title") or "")[:50]))
            ev = " ".join(str(i.get("evidence") or "").split())[:70]
            if ev:
                lines.append("   " + ev)
            lines.append("   " + str(i.get("url") or ""))
    if web:
        lines += ["", "② 站内搜到（尚未收录）："]
        for i in web:
            n += 1
            lines.append("%d. %s" % (n, (i.get("title") or "")[:50]))
            lines.append("   " + str(i.get("url") or ""))
    lines += ["",
              "回序号即可：库里那条直接给总结；站内那条我先抓取再提炼。",
              "（上面这步没花钱，选定后才用 LLM）"]
    # 本地那几条是【语义最近邻】，总有结果 —— 它们只表示"库里最接近的"，
    # 不表示"库里真的有"。实测「如何用 rust 写操作系统」返回的
    # SMM/组网/虚拟机选型就是这种情况。所以并列站内结果，并明说这一点。
    if any(i.get("in_lib") for i in items):
        lines.append("※ 库内结果按相近度排序，只说明最接近，不代表相关。")
    lines.append("— bili-digest")
    return short("\n".join(lines)), items
def send_dm(cred: dict, talker: str, text: str, dry: bool, th) -> bool:
    """发私信 —— 写操作，串行 + 节流；dry 时只打印"""
    from bili_digest.ingest import bili_shelf as bs
    if dry:
        print("    [演练] 将回复私信：")
        for ln in text.splitlines():
            print("      " + ln)
        return True
    if not cred.get("bili_jct"):
        print("    ! 缺 bili_jct，无法发送")
        return False
    payload = {
        "msg[sender_uid]": str(cred.get("dedeuserid") or ""),
        "msg[receiver_id]": str(talker),
        "msg[receiver_type]": 1,
        "msg[msg_type]": 1,
        "msg[dev_id]": "00000000-0000-0000-0000-000000000000",
        "msg[timestamp]": now_sec(),
        "msg[content]": json.dumps({"content": text}, ensure_ascii=False),
        "csrf": cred["bili_jct"],
    }
    d = bs.request_json("https://api.vc.bilibili.com/web_im/v1/web_im/send_msg",
                        cred, method="POST", data=payload, throttle=th)
    ok = d.get("code") == 0
    print("    %s 私信回复 %s" % ("✓" if ok else "✗", d.get("message", "")))
    return ok


# ── 图片：上传到 B站图床再发私信 ──
#
# 为什么必须走图床：私信图片消息（msg_type=2）要求 content.url 是 B站图床地址，
# 否则接口报 21037「图片格式不合法」。外部图床链接一律被拒。
#
# 项目不引第三方 HTTP 库，multipart 用标准库手工拼 —— 只有两个字段，不值得为它加依赖。
UPLOAD_BFS = "https://api.bilibili.com/x/dynamic/feed/draw/upload_bfs"


def upload_bfs(cred: dict, path: str, timeout: int = 60) -> dict | None:
    """把本地 PNG 传到 B站图床，返回 {url, width, height, size}；失败返回 None。

    这是写操作：会占用账号的图床配额，也可能触发风控。调用方先 dry 跑一遍。
    """
    import io as _io
    import os as _os
    import uuid as _uuid
    import urllib.request as _rq

    if not cred.get("bili_jct"):
        print("    ! 缺 bili_jct，无法上传")
        return None
    with open(path, "rb") as fh:
        blob = fh.read()
    boundary = "----bilidigest" + _uuid.uuid4().hex
    body = _io.BytesIO()
    body.write(("--%s\r\n" % boundary).encode())
    body.write(('Content-Disposition: form-data; name="file_up"; filename="%s"\r\n'
                % _os.path.basename(path)).encode())
    body.write(b"Content-Type: image/png\r\n\r\n")
    body.write(blob)
    body.write(("\r\n--%s\r\n" % boundary).encode())
    body.write(b'Content-Disposition: form-data; name="csrf"\r\n\r\n')
    body.write(str(cred["bili_jct"]).encode())
    body.write(("\r\n--%s--\r\n" % boundary).encode())

    # UA 与 cookie 拼装定义在 bili_shelf 里，这里不复制一份 —— 两份 UA 漂移过一次。
    from bili_digest.ingest import bili_shelf as _bs
    req = _rq.Request(UPLOAD_BFS, data=body.getvalue(), method="POST")
    req.add_header("User-Agent", _bs.UA)
    req.add_header("Referer", "https://www.bilibili.com/")
    req.add_header("Cookie", _bs.cookie(cred))
    req.add_header("Content-Type", "multipart/form-data; boundary=%s" % boundary)
    try:
        with _rq.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:
        print("    ✗ 上传失败: %s" % e)
        return None
    if d.get("code") != 0:
        print("    ✗ 上传被拒: %s (code=%s)" % (d.get("message"), d.get("code")))
        return None
    data = d.get("data") or {}
    url = data.get("image_url") or data.get("imageUrl")
    if not url:
        print("    ✗ 上传成功但没拿到 image_url")
        return None
    return {"url": url, "width": data.get("image_width"), "height": data.get("image_height"),
            "size": data.get("img_size")}


def send_dm_image(cred: dict, talker: str, image: dict, dry: bool = True, th=None) -> bool:
    """发一条图片私信。字段按 bilibili-API-collect 的 msg_type=2 约定：
    url 必须是图床地址，width/height 给客户端预先排版，缺了会显示成一条空白气泡。"""
    from bili_digest.ingest import bili_shelf as bs
    if dry:
        print("    [演练] 将发送图片私信给 %s：%s (%sx%s)" % (talker, image.get("url"), image.get("width"), image.get("height")))
        return True
    if not cred.get("bili_jct"):
        print("    ! 缺 bili_jct，无法发送")
        return False
    content = {"url": image["url"], "width": image.get("width") or 900,
               "height": image.get("height") or 500, "imageType": "png",
               "original": 1, "size": image.get("size") or 0}
    payload = {
        "msg[sender_uid]": str(cred.get("dedeuserid") or ""),
        "msg[receiver_id]": str(talker),
        "msg[receiver_type]": 1,
        "msg[msg_type]": 2,
        "msg[dev_id]": "00000000-0000-0000-0000-000000000000",
        "msg[timestamp]": now_sec(),
        "msg[content]": json.dumps(content, ensure_ascii=False),
        "csrf": cred["bili_jct"],
    }
    d = bs.request_json("https://api.vc.bilibili.com/web_im/v1/web_im/send_msg",
                        cred, method="POST", data=payload, throttle=th)
    ok = d.get("code") == 0
    print("    %s 图片私信 %s" % ("✓" if ok else "✗", d.get("message", "")))
    return ok


def reply_at(cred: dict, item: dict, text: str, dry: bool, th) -> bool:
    """回复 @ 的那条评论 —— 走既有的 /x/v2/reply/add（需要 oid 与 rpid）"""
    from bili_digest.ingest import bili_shelf as bs
    oid, rpid = item.get("oid"), item.get("rpid")
    if not (oid and rpid):
        print("    ! @ 通知里缺 oid/rpid，跳过回复")
        return False
    if dry:
        print("    [演练] 将在视频 %s 下回复 rpid=%s：" % (oid, rpid))
        for ln in text.splitlines():
            print("      " + ln)
        return True
    payload = {"oid": oid, "type": 1, "message": text,
               "root": item.get("root") or rpid,   # 楼根
               "parent": rpid,                      # 被回复的那条
               "csrf": cred["bili_jct"], "plat": 1}
    d = bs.request_json("https://api.bilibili.com/x/v2/reply/add", cred,
                        method="POST", data=payload, throttle=th)
    ok = d.get("code") == 0
    print("    %s 评论回复 %s" % ("✓" if ok else "✗", d.get("message", "")))
    return ok


def handle_once(con, cred: dict, dry: bool = True, verbose: bool = True,
                recheck: bool = False) -> dict:
    """处理一轮：拉消息 → 逐条解析 → 总结 → 回复 → 记账

    recheck=True 时忽略「已处理」记录，把所有未读消息重新过一遍 ——
    解析口径改进后（比如新增支持某种链接形式）用它补课。
    """
    from bili_digest.ingest import bili_shelf as bs
    from bili_digest.ingest.refine import FetchThrottle
    # 两个节流器职责不同，别混：
    #   bs.Throttle      —— HTTP 层：单次请求的间隔与风控退避（request_json 要它）
    #   FetchThrottle    —— 条目之间：跨视频的抓取间隔（refine 的抓取链路要它）
    th = bs.Throttle()
    fth = FetchThrottle()
    st = {"dm": 0, "at": 0, "ok": 0, "no_bvid": 0, "failed": 0,
          "skipped": 0, "denied": 0}

    msgs = []
    try:
        msgs += fetch_dms(cred, th)
    except Exception as e:
        print(f"  ! 私信拉取异常：{type(e).__name__}: {str(e)[:80]}")
    try:
        msgs += fetch_ats(cred, th)
    except Exception as e:
        print(f"  ! @ 通知拉取异常：{type(e).__name__}: {str(e)[:80]}")

    allowed = allowed_talkers()
    for m in msgs:
        st[m["kind"]] += 1
        if not recheck and already_done(con, m["msg_id"]):
            st["skipped"] += 1
            continue
        # 白名单：不做的话，任何能给你发消息的人都能用你的知识库
        if m["talker"] not in allowed:
            record(con, m["msg_id"], m["kind"], m["talker"], None,
                   "denied", "")
            st["denied"] = st.get("denied", 0) + 1
            if verbose:
                print("  · 发送者 %s 不在白名单，忽略" % m["talker"])
            continue
        kind, ref = parse_video_ref(m.get("text"))
        if not ref:
            q = (m.get("text") or "").strip()
            if len(q) < 1:
                record(con, m["msg_id"], m["kind"], m["talker"], None,
                       "no_bvid", "")
                st["no_bvid"] += 1
                continue

            # ── 一层：用户回了一个序号 → 选上一轮候选里的那一条 ──
            m_idx = re.fullmatch(r"\s*(\d{1,2})\s*", q)
            if m_idx:
                pq, pitems = load_pending(con, m["talker"])
                i = int(m_idx.group(1)) - 1
                if not pitems or not (0 <= i < len(pitems)):
                    text = ("没有可选的候选（或已过期）。\n\n"
                            "先发一句话让我检索，再回序号。")
                    sent = _reply(con, cred, m, text, dry, th)
                    record(con, m["msg_id"], m["kind"], m["talker"], None,
                           "dry" if dry else ("ok" if sent else "failed"), text)
                    st["ok"] += 1
                    continue
                pick = pitems[i]
                bvid = pick.get("bvid")
                if verbose:
                    print("  · 选定第 %d 条 → %s" % (i + 1, bvid))
                if pick.get("in_lib"):
                    # 已在库里：直接总结，不必再抓
                    text, err = summarize_existing(con, bvid)
                else:
                    fth.wait()
                    text, err = summarize(con, bvid, th, verbose=verbose)
                    fth.note(not err, err)
                if not text:
                    text = "这条没能处理：%s" % err
                sent = _reply(con, cred, m, text, dry, th)
                record(con, m["msg_id"], m["kind"], m["talker"], bvid,
                       "dry" if dry else ("ok" if sent else "failed"), text)
                st["ok"] += 1
                continue

            # ── 研究式请求 → 搜集 + 合成（会调 LLM） ──
            #
            # 与下面「零层」的区别：零层回答「有没有」（列清单，零 LLM）；
            # 这一层回答「给我讲讲」（去搜集、提炼、合成一段综述）。
            # 判据是【意图词】——「需要资料」「帮我找」「调研」「汇总」这类说法
            # 表达的是「我要一段综合」，而不是「列出你有的」。
            if is_research_intent(q):
                if verbose:
                    print("  · 研究式请求：%s" % q[:40])
                try:
                    from bili_digest.distill import research as rs
                    r = rs.research(con, q, verbose=False)
                    if r.get("ok"):
                        rep = r["report"] or {}
                        lines = ["【%s】" % q[:36], ""]
                        ov = rep.get("overview")
                        if ov:
                            lines.append(str(ov))
                        for th in (rep.get("themes") or [])[:4]:
                            lines.append("")
                            lines.append("%s：" % th.get("name"))
                            lines.append("  %s" % str(th.get("note") or "")[:120])
                        gaps = rep.get("gaps") or []
                        if gaps:
                            lines.append("")
                            lines.append("还不知道：%s" % "；".join(str(g)[:40] for g in gaps[:3]))
                        col = r.get("collected") or {}
                        if col.get("done"):
                            lines.append("")
                            lines.append("（本次新收了 %d 条）" % len(col["done"]))
                        text = chr(10).join(lines)
                    else:
                        text = "没找到可用素材：%s" % r.get("note", "")
                except Exception as e:
                    text = "研究失败：%s: %s" % (type(e).__name__, str(e)[:60])
                sent = _reply(con, cred, m, text, dry, th)
                record(con, m["msg_id"], m["kind"], m["talker"], None,
                       "dry" if dry else ("ok" if sent else "failed"), text)
                st["ok"] += 1
                fth.wait()
                continue

            # ── 零层：普通查询 → 本地检索 + （不进站搜索）──
            #    这一层不调 LLM；只有用户从候选里选定后才进入提炼。
            if verbose:
                print("  · 检索：%s" % q[:40])
            text, items = search_reply(con, q)
            if items:
                save_pending(con, m["talker"], q, items)
            sent = _reply(con, cred, m, text, dry, th)
            record(con, m["msg_id"], m["kind"], m["talker"], None,
                   "dry" if dry else ("ok" if sent else "failed"), text)
            st["ok"] += 1
            fth.wait()
            continue
        bvid = ref
        if kind == "av":
            bvid = av_to_bvid(cred, ref, th)
            if not bvid:
                record(con, m["msg_id"], m["kind"], m["talker"], None,
                       "failed", "av → BV 换算失败")
                st["failed"] += 1
                continue
            if verbose:
                print("  · av%s → %s" % (ref, bvid))
        if verbose:
            print("  · %s → %s" % (m["msg_id"], bvid))
        fth.wait()          # 跨视频节流：抓取是重请求，连着来会触发 412
        text, err = summarize(con, bvid, th, verbose=verbose)
        fth.note(not err, err)
        if not text:
            record(con, m["msg_id"], m["kind"], m["talker"], bvid,
                   "failed", err)
            st["failed"] += 1
            if verbose:
                print("    ✗ " + err)
            continue
        sent = _reply(con, cred, m, text, dry, th)
        record(con, m["msg_id"], m["kind"], m["talker"], bvid,
               "dry" if dry else ("ok" if sent else "failed"), text)
        st["ok"] += 1
        fth.wait()         # 回复之间也留间隔：写操作比读敏感
                           # （wait 在 FetchThrottle 上，不是在 Throttle 上）
    return st


def main() -> int:
    ap = argparse.ArgumentParser(description="私信 / @ 触发的自动总结")
    ap.add_argument("--once", action="store_true", help="处理一轮")
    ap.add_argument("--loop", action="store_true", help="常驻轮询")
    ap.add_argument("--interval", type=int, default=90, help="轮询间隔秒（默认 90）")
    ap.add_argument("--send", action="store_true", help="真的发送（默认演练）")
    ap.add_argument("--check", action="store_true", help="只检查凭据与接口")
    ap.add_argument("--recheck", action="store_true",
                    help="忽略已处理记录，重扫所有未读（解析口径改动后用）")
    a = ap.parse_args()

    from bili_digest.ingest import bili_shelf as bs
    from bili_digest.ingest import fetcher as bd
    cred = bd.load_credential()

    if a.check:
        ok_id = bool(cred.get("dedeuserid"))
        print(f"  凭据：sessdata {'有' if cred.get('sessdata') else '无'}"
              f" · bili_jct {'有' if cred.get('bili_jct') else '无（无法回复）'}"
              f" · DedeUserID {cred.get('dedeuserid') or '无'}")
        th = bs.Throttle()
        n = len(fetch_dms(cred, th, only_unread=False))
        m = len(fetch_ats(cred, th))
        print(f"  接口：私信会话 {n} 条 · @ 通知 {m} 条")
        return 0 if (cred.get("sessdata") and ok_id) else 1

    if not (a.once or a.loop):
        ap.print_help()
        return 0

    con = connect(DB)
    con.row_factory = sqlite3.Row
    ensure_table(con)
    dry = not a.send
    if dry:
        print("  （演练模式：只显示会回复什么，不实际发送。加 --send 真发）")

    while True:
        print(f"\n══ {time.strftime('%H:%M:%S')} 处理一轮 ══")
        try:
            st = handle_once(con, cred, dry=dry, recheck=a.recheck)
        except Exception as e:
            print(f"  ! 本轮异常：{type(e).__name__}: {str(e)[:120]}")
            st = {}
        if st:
            print("  私信 %d · @ %d → 回复 %d · 无链接 %d · 失败 %d · 已处理过 %d"
                  " · 白名单外 %d"
                  % (st["dm"], st["at"], st["ok"], st["no_bvid"],
                     st["failed"], st["skipped"], st.get("denied", 0)))
        if not a.loop:
            break
        time.sleep(max(30, a.interval))
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

