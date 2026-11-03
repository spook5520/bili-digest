"""生成 _vault/_首页.md —— 打开 vault 就能看到东西，不需要先想起要搜什么

依据：Bergman 2021（n=250）—— 84% 的书签从未被重访，
而重访的 16% 里【只有 4% 是通过书签菜单到达的】，其余靠常驻可见的书签栏。
「Out of sight really is out of mind.」

本项目的访问路径几乎全是 kb_search —— 那属于「书签菜单」那一类，需要先想起。
这个首页是那个「常驻书签栏」。
"""
import sys


def main(out: str = "_vault/_首页.md") -> int:
    import sqlite3
    from bili_digest.schema.core_schema import connect
    from bili_digest.paths import DB

    con = connect(DB)
    con.row_factory = sqlite3.Row
    L = ["---", "type: home", "---", "", "# B站收藏知识库", ""]

    tot = con.execute("SELECT COUNT(*) FROM item WHERE platform='bilibili'").fetchone()[0]
    blk = con.execute("SELECT COUNT(*) FROM content_block").fetchone()[0]
    tx = con.execute(
        "SELECT COUNT(DISTINCT item_uid) FROM content_block "
        "WHERE kind IN ('subtitle','subtitle_seg')").fetchone()[0]
    L.append("> %d 条视频 · %d 个内容块 · %d 条有正文（%.0f%%）"
             % (tot, blk, tx, 100 * tx / max(1, tot)))
    L.append("")

    L += ["## 最近入库", ""]
    for r in con.execute(
            "SELECT title, item_id FROM item WHERE platform='bilibili' "
            "ORDER BY saved_at DESC LIMIT 6"):
        L.append("- [[%s]] · %s" % ((r["title"] or "")[:36], r["item_id"]))
    L.append("")

    L += ["## 你问得最多的", ""]
    rows = con.execute(
        "SELECT question, COUNT(*) n FROM query_log "
        "WHERE actor='unknown' OR actor IS NULL "
        "GROUP BY question ORDER BY n DESC LIMIT 6").fetchall()
    if rows:
        for r in rows:
            L.append("- %s · %d 次" % ((r["question"] or "")[:32], r["n"]))
    else:
        L.append("- （还没有查询记录）")
    L.append("")

    L += ["## 随便看看", ""]
    r = con.execute(
        "SELECT i.title, i.item_id FROM item i WHERE i.platform='bilibili' "
        "AND EXISTS(SELECT 1 FROM content_block cb WHERE cb.item_uid=i.uid "
        "AND cb.kind IN ('subtitle','subtitle_seg')) "
        "ORDER BY RANDOM() LIMIT 1").fetchone()
    if r:
        L.append("**%s** · %s" % ((r["title"] or "")[:40], r["item_id"]))
        L.append("")
        pk = con.execute(
            "SELECT text, offset_sec FROM content_block WHERE item_uid=? "
            "AND kind='subtitle_seg' ORDER BY LENGTH(text) DESC LIMIT 1",
            ("bilibili:" + r["item_id"],)).fetchone()
        if pk:
            m, s = divmod(int(pk["offset_sec"] or 0), 60)
            L.append("> `%02d:%02d` %s" % (m, s, " ".join((pk["text"] or "").split())[:100]))
    L.append("")

    L += ["## 入口", "",
          "- [[_全部标签]] · 1701 个主题全在这里（MOC 只收成员 >= 3 的 101 个）",
          "- 笔记在 `B站/` 下，MOC 在 `_主题/` 下", ""]
    L += ["---", "",
          "*这个页面由 `bili_digest/tools/make_home.py` 生成。*",
          "*它的作用是让「打开 vault 就看到东西」成立 —— Bergman 2021 实测："
          "84% 的书签从未被重访，而重访的 16% 里只有 4% 是通过书签菜单到达的。*"]

    con.close()
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(L) + "\n")
    print("生成 %s · %d 行" % (out, len(L)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "_vault/_首页.md"))