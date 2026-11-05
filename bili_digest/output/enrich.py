"""按需补全 —— 看哪篇补哪篇，没看的不花一分钱

为什么要有这一层：
  实测库里 1187 条缺 aid/cid/tname（旧抓取路径没存），全量补要 40 分钟机器时间。
  而人一天只看几篇笔记 —— **为没看的那 1180 篇先付 40 分钟，是拿总量换可用性**。

  这和 lateon 是同一个道理：1.25 GB 的重排模型「只在被显式调用时才构建，
  不能让它成为默认要下」。补全同理 —— **写哪篇补哪篇**。

两件事，成本差一个量级：
  chapters()   纯计算，零成本，零网络   ->  默认开启
  ensure_meta() 要出网（一次 /view），可能失败 -> 默认开启但失败不阻塞
"""
import sys, json, sqlite3


def chapters(con, item_uid, window: int = 300, max_n: int = 16, min_seg: int = 2):
    """按固定时间窗口切章节，每组取【最长的 seg】当代表句

    参数为什么是这样（都是实测出来的，不是拍的）：
      window=300  5 分钟。66 分钟的《计算机网络》切成 13 段，
                  顺序与一门课几乎一致（07:39 分层 / 19:56 滑动窗口 /
                  23:03 CSMA/CD / 30:32 IP 首部 / 35:10 CIDR）。
      max_n=16    上限，超过就加大窗口 —— 一屏放不下 30 条。
      取最长 seg  **实测优于「组内第一段」和「实词最密」**：
                  第一段常是「上一组的尾巴」（硬切落在段中间）；
                  实词最密挑出的是讲细节的句子。
                  而 seg_boundary 按语义切段，**一段越长说明它承载的完整论述越多**。

    返回 [{"t": 秒, "text": 代表句, "n": 该组段数}]，段数不足 min_seg 的组丢弃。
    """
    rows = list(con.execute(
        "SELECT offset_sec, text FROM content_block "
        "WHERE item_uid=? AND kind='subtitle_seg' ORDER BY offset_sec",
        (item_uid,)))
    if not rows:
        return []
    # 段太少就不切 —— 3 段硬切两章没有意义
    if len(rows) < max(4, min_seg * 2):
        return []
    span = (rows[-1]["offset_sec"] or 0) - (rows[0]["offset_sec"] or 0)
    w = max(window, int(span / max_n) if max_n else window)
    buckets = {}
    for r in rows:
        t = int((r["offset_sec"] or 0) // w) * w
        buckets.setdefault(t, []).append(r)
    out = []
    for t in sorted(buckets):
        grp = buckets[t]
        if len(grp) < min_seg:
            continue
        best = max(grp, key=lambda x: len((x["text"] or "").strip()))
        txt = " ".join((best["text"] or "").split())[:96]
        if txt:
            out.append({"t": t, "text": txt, "n": len(grp)})
    return out


def ensure_meta(con, item_uid, timeout: float = 15.0) -> dict:
    """缺 cid/tname 就现补一次 —— 失败返回 {}，绝不抛异常

    为什么失败不能抛：这只是一个「顺手补」，补不上笔记照样能写。
    而写笔记是主流程 —— 观测/增强不该成为主流程的失败点（这是本项目一贯的取舍）。
    """
    row = con.execute("SELECT item_id, extras FROM item WHERE uid=?", (item_uid,)).fetchone()
    if not row:
        return {}
    try:
        cur = json.loads(row["extras"] or "{}")
    except (ValueError, TypeError):
        cur = {}
    if cur.get("cid") and cur.get("tname"):
        return cur
    try:
        from bili_digest.adapters.adapters import get_adapter
        ad = get_adapter("bilibili")     # 走注册表，不直构（同 discover / pursue）
        meta = ad.fetch_item(row["item_id"]) or {}
        ex = meta.get("extras") or {}
        add = {k: ex[k] for k in ("aid", "cid", "tname", "tname_v2", "desc", "view")
               if ex.get(k) is not None and cur.get(k) is None}
        if not add:
            return cur
        cur.update(add)
        con.execute("UPDATE item SET extras=? WHERE uid=?",
                    (json.dumps(cur, ensure_ascii=False), item_uid))
        con.commit()
        return cur
    except Exception:
        return cur


def enrich(con, item_uid, online: bool = False) -> dict:
    """统一入口 —— 写笔记前调一次

    online=False 时只做纯计算部分（章节），不出网。
    这是默认：**写笔记不该因为网络卡住**。
    """
    out = {"chapters": chapters(con, item_uid)}
    if online:
        out["meta"] = ensure_meta(con, item_uid)
    return out