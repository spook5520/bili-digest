"""dsh-superagent bridge: Bilibili DMs and @-mentions as JSON events, plus one reply. """

import argparse
import contextlib
import io
import json
import sys


def _utf8():
    # superagent reads stdout as UTF-8; the Windows console default would mangle Chinese.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass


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
    import sys
    sys.stdout.buffer.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    sys.stdout.buffer.flush()


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _cred():
    from bili_digest.ingest import bili_shelf as bs
    return bs.load_credential()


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
    if not args.mentions_only:
        for m in _quiet(bi.fetch_dms, cred, th, not args.all):
            # A share card is somebody forwarding a video, not asking the agent for work; keep it out of the
            # event stream so it never becomes a Trigger. --include-shares exists for inspection only.
            if not args.include_shares and _as_int(m.get("msg_type")) != 1:
                skipped += 1
                continue
            if not args.include_shares and (_looks_like_share(m.get("text")) or _is_chatter(m.get("text"))):
                skipped += 1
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
    _emit({"items": items, "skipped": skipped})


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
    r.set_defaults(func=cmd_reply)

    a = ap.parse_args()
    return a.func(a) or 0


if __name__ == "__main__":
    sys.exit(main())