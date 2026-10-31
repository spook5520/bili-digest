#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""kb asr —— 按需转写（把「有内容但没字幕」的条目变得可读）

为什么不做批量：261 条待转写、81.6 小时音频，实测 2.5x 实时 → 批量约 32 小时机时。
这条路的成败判据是「单条要等多久」，所以命令默认限 30 分钟，并先把实测耗时打出来。
"""

import sys

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

from bili_digest.cli.helpers import db_of, _as_uid


def cmd_asr(a) -> None:
    """按需转写：下载音频 → 转写 → 写成 subtitle_seg → 增量索引"""
    from bili_digest.ingest import asr as A
    from bili_digest.quality import kb_cov
    con = db_of(a)
    try:
        av = A.available()

        if a.list:
            rows = A.candidates(con, limit=a.limit,
                                hi=int((a.max_minutes or 30) * 60))
            if not rows:
                print("  没有符合条件的条目（有内容但无字幕、时长在范围内）")
                return
            print("  有内容但无字幕，按时长升序（便宜的先转）：")
            for r in rows:
                print("    %-42s %5ds  %s" % (
                    r["uid"], r["duration_sec"] or 0, (r["title"] or "")[:40]))
            print("  以上只列 ≤%.0f 分钟的条目（限时长默认值）；更长的用 "
                  "--max-minutes 放宽，或直接 asr <uid> --all 整条转" % (
                      a.max_minutes or 30))
            print("  用法：kb asr BVxxxxxxxxxx")
            return

        if not a.uid:
            print("  给一个条目：kb asr BVxxxxxxxxxx   （--list 看候选）")
            return

        uid = _as_uid(a.uid)
        row = con.execute("SELECT duration_sec FROM item WHERE uid=?",
                          (uid,)).fetchone()
        if not row:
            print("  库里没有这条：%s" % uid)
            return

        # 时长优先信「已有块的最远 offset」—— duration_sec 实测会与内容矛盾
        # （1.8% 的条目里最夸张的标称 23s、内容到 1562s），与 kb_cov 同口径。
        dur = row[0] or 0
        mx = con.execute("SELECT MAX(offset_sec) FROM content_block WHERE item_uid=?",
                         (uid,)).fetchone()[0]
        if mx and mx > dur:
            dur = mx
        max_sec = None if a.all else (a.max_minutes or 30) * 60
        est = A.estimate(min(dur, max_sec) if max_sec else dur)

        dep = av["ffmpeg"] and (a.audio or av["yt_dlp"])
        if a.dry:
            print("  %s" % uid)
            print("    时长 %ds（按 %.0f 分钟/条折算）· 本次将转 %.0fs" % (
                dur, dur / 60.0, est["audio_sec"]))
            print("    估转写 %.1f 分钟（%.1fx 实时，仅供对比，真值看实跑）" % (
                est["est_min"], est["speed"]))
            if max_sec and dur > max_sec:
                print("    [!] 超过 %.0f 分钟，默认只转前 %.0f 分钟；整条转用 --all" % (
                    a.max_minutes, a.max_minutes))
            print("    依赖：ffmpeg %s / yt-dlp %s / faster-whisper %s" % (
                "OK" if av["ffmpeg"] else "缺",
                "OK" if av["yt_dlp"] else "缺",
                "OK" if av["faster_whisper"] else "缺"))
            print("    模型 %s（缓存在 %s）" % (a.model, A.paths.ASR_MODEL_DIR))
            return

        hint = A.install_hint(av)
        if hint or not dep:
            print("  " + (hint or "缺 ffmpeg"))
            return

        cov = kb_cov.of_item(con, uid)
        print("  %s" % uid)
        print("    覆盖 %s（%s）" % (cov["level"], cov["gap"]))
        if max_sec and dur > max_sec:
            print("    [!] 时长 %ds 超过 %.0f 分钟 —— 只转前 %.0f 分钟"
                  "（整条转：--all）" % (dur, a.max_minutes, a.max_minutes))

        r = A.asr_item(con, uid, model=a.model, max_sec=max_sec,
                       language=a.language, force=a.force,
                       keep_audio=a.keep_audio, audio=a.audio,
                       index=not a.no_index, threads=a.threads)
        if not r.get("ok"):
            print("  [x] %s" % r.get("error"))
            return

        tr = r["transcribe"]
        print("  [ok] %d 段语音 → %d 个段落块 · %d 字" % (
            r["segments"], r["write"]["blocks"], r["write"]["chars"]))
        print("       %ds 音频 / %.1fs 转写 = %.2fx 实时（单条耗时 %.1f 分钟）" % (
            tr["duration"], tr["elapsed"], tr["speed"],
            (r["clip"]["seconds"] + tr["load_sec"] + tr["elapsed"]) / 60.0))
        print("       覆盖 %s → %s" % (r.get("before"), r.get("after")))
        if r.get("before") in ("partial", "meta_only"):
            print("       注：该条的摘要/要点是基于「无字幕」素材提炼的，已过时；"
                  "要更新跑 kb derive --uid %s --force" % uid)
        for b in con.execute(
                "SELECT offset_sec, substr(text,1,54) FROM content_block "
                "WHERE item_uid=? AND kind='subtitle_seg' "
                "AND json_extract(COALESCE(extras,'{}'),'$.producer')='asr' "
                "ORDER BY offset_sec LIMIT 3", (uid,)):
            print("       [%05.1fs] %s" % (b[0] or 0, b[1]))
        if not a.no_index:
            print("       现在可以直接：kb search <关键词>")
    finally:
        con.close()
