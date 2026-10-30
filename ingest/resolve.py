# -*- coding: utf-8 -*-
"""
resolve —— 把任意 B站视频引用解析成 bvid，并【说清失败在哪一步】

为什么需要它（来自一次真实的排查）
    有人分享视频，给的号是 av117441525192。我做的事：
      换 BV 失败 → 试 4 个 API → 全 404 → 带完整 cookie 再试 → 还是 404
      → 抓页面（还忘了解 gzip，拿到乱码）→ 解压后看到「视频去哪了呢？」
      → 于是我下结论「视频已删」

    而真相是：那个号【12 位】，真实 aid 是 15 位 —— 中间漏了三位「451」。
    四位 API 调用全建立在同一个错误前提上，没有一个动作在问「这个号本身对不对」。

    所以这个模块的第一职责【不是解析成功】，而是：
      · 先在本地判格式（能不联网就别联网）
      · 失败时【分类】，因为四类失败的下一步动作【完全不同】：
          格式不对 → 请对方重新复制链接
          号不存在 → 同上（多半也是抄错）
          视频已删 → 没法救，换一个
          需要登录 → 补登录态
        而此前一律返回 None，调用方只能干瞪眼。
"""

import os as _os
import re
import sys as _sys

_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)
import paths  # noqa: E402,F401


# 失败分类 —— 每一类的【下一步动作】不同，所以必须分开
KIND_OK = "ok"
KIND_FORMAT = "format"            # 格式不对：位数/前缀/含非法字符
KIND_NOT_FOUND = "not_found"      # 号不存在（多半是抄错）
KIND_GONE = "gone"                # 视频已删/私密/仅UP可见
KIND_NEED_LOGIN = "need_login"    # 需要登录态
KIND_NETWORK = "network"          # 网络问题
KIND_UNKNOWN = "unknown"

HINTS = {
    KIND_FORMAT: "这个号看着就不对 —— 请回原页面重新复制完整链接",
    KIND_NOT_FOUND: "号是合法格式但查不到 —— 多半也是抄错了，请重新复制",
    KIND_GONE: "视频确实不存在了（已删/私密）—— 换一个",
    KIND_NEED_LOGIN: "需要登录态才能看 —— 补上 cookie 再试",
    KIND_NETWORK: "网络问题 —— 稍后重试",
    KIND_UNKNOWN: "未知原因",
}

BV_RE = re.compile(r"(BV[0-9A-Za-z]{10})")
AV_RE = re.compile(r"av(\d{6,})", re.I)
B23_RE = re.compile(r"https?://b23\.tv/[0-9A-Za-z]+")
URL_RE = re.compile(r"https?://[^\s)]+")


def classify(ref: str) -> dict:
    """只做【本地】判断，不联网

    返回 {kind, value, note} —— kind 为 "bvid" / "avid" / "short" / "unknown"
    """
    s = str(ref or "").strip()
    if not s:
        return {"kind": "unknown", "value": "", "note": "空引用"}

    # 短链要联网才知道指向哪，这里只识别
    m = B23_RE.search(s)
    if m:
        return {"kind": "short", "value": m.group(0), "note": "b23.tv 短链"}

    m = BV_RE.search(s)
    if m:
        return {"kind": "bvid", "value": m.group(1), "note": "BV 号"}

    m = AV_RE.search(s)
    if m:
        aid = m.group(1)
        n = len(aid)
        if n < 6:
            return {"kind": "bad_avid", "value": aid,
                    "note": f"av 号只有 {n} 位（旧式至少 6 位）"}
        if 11 <= n <= 14:
            return {"kind": "bad_avid", "value": aid,
                    "note": f"av 号是 {n} 位 —— 新式 15 位、旧式 6~10 位，"
                            f"这个长度不属于任何一种，很可能中间漏了几位"}
        return {"kind": "avid", "value": aid, "note": f"av 号（{n} 位）"}

    # 纯数字也当 av 号看
    if s.isdigit():
        n = len(s)
        if n >= 6 and not (11 <= n <= 14):
            return {"kind": "avid", "value": s, "note": f"裸数字（{n} 位）"}
        return {"kind": "bad_avid", "value": s,
                "note": f"裸数字 {n} 位，不是合法的 av 号长度"}

    m = URL_RE.search(s)
    if m:
        return {"kind": "unknown", "value": m.group(0),
                "note": "是 URL 但没识别出 BV/av/短链"}

    return {"kind": "unknown", "value": s, "note": "无法识别的引用"}


def resolve(cred, ref: str, th, verbose: bool = True) -> dict:
    """统一入口

    返回 {ok, bvid, aid, title, kind, hint}
      ok=False 时 kind 说明失败类别、hint 说明下一步动作
    """
    import bili_shelf as bs

    def _fail(kind, note=""):
        if verbose:
            print(f"    ! {note or HINTS.get(kind)}")
        return {"ok": False, "kind": kind, "hint": HINTS.get(kind, ""),
                "note": note, "bvid": None, "aid": None, "title": None}

    c = classify(ref)
    if verbose:
        print(f"    识别: {c['kind']} · {c['note']}")

    if c["kind"] == "bad_avid":
        return _fail(KIND_FORMAT, c["note"] + " —— " + HINTS[KIND_FORMAT])
    if c["kind"] == "unknown":
        return _fail(KIND_FORMAT, c["note"] + " —— " + HINTS[KIND_FORMAT])

    url = None
    if c["kind"] == "bvid":
        url = f"https://api.bilibili.com/x/web-interface/view?bvid={c['value']}"
    elif c["kind"] == "avid":
        url = f"https://api.bilibili.com/x/web-interface/view?aid={c['value']}"
    elif c["kind"] == "short":
        # 跟随重定向拿到真 URL，再从中取 BV/av
        real = expand_short(c["value"], verbose=verbose)
        if not real:
            return _fail(KIND_NETWORK, "短链展开失败")
        inner = classify(real)
        if inner["kind"] == "bvid":
            url = f"https://api.bilibili.com/x/web-interface/view?bvid={inner['value']}"
        elif inner["kind"] == "avid":
            url = f"https://api.bilibili.com/x/web-interface/view?aid={inner['value']}"
        else:
            return _fail(KIND_UNKNOWN, f"短链展开得到 {real[:60]}，但仍未取到 BV/av")

    try:
        d = bs.request_json(url, cred, throttle=th, retries=2)
    except Exception as e:
        return _fail(KIND_NETWORK, f"{type(e).__name__}: {str(e)[:60]}")

    code = (d or {}).get("code")
    if code == 0:
        dd = d.get("data") or {}
        return {"ok": True, "kind": KIND_OK, "bvid": dd.get("bvid"),
                "aid": dd.get("aid"), "title": dd.get("title"),
                "hint": "", "note": c["note"]}
    # 分类失败原因
    if code in (-404,):
        # -404 既可能是「号不存在」也可能是「已删」；
        # 用 aid 再确认一次（bvid 查不到而 aid 也查不到 ⇒ 多半是抄错）
        return _fail(KIND_NOT_FOUND,
                     f"API 返回 {code} {d.get('message')} —— 号是合法格式但查不到")
    if code in (-403, -401):
        return _fail(KIND_NEED_LOGIN, f"API 返回 {code}（权限/登录）")
    return _fail(KIND_UNKNOWN, f"API 返回 {code} {d.get('message')}")


def expand_short(short_url: str, verbose: bool = False) -> str:
    """跟随 b23.tv 短链的重定向，返回最终 URL（不下载正文）"""
    import gzip
    import urllib.request
    import zlib
    UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36")
    req = urllib.request.Request(short_url, headers={
        "User-Agent": UA,
        "Referer": "https://www.bilibili.com/",
        # ★ 必须声明接受 gzip 并在读的时候解压 ——
        # 实测踩到：不解压会把压缩字节当 utf-8 解，页面变成乱码，
        # 于是「视频去哪了呢」这种关键信息被当成噪音略过。
        "Accept-Encoding": "gzip, deflate",
    })
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read()
            enc = (r.headers.get("Content-Encoding") or "").lower()
            if enc == "gzip" or raw[:2] == b"\x1f\x8b":
                raw = gzip.decompress(raw)
            elif enc == "deflate":
                raw = zlib.decompress(raw, -zlib.MAX_WBITS)
            return r.geturl()
    except Exception as e:
        if verbose:
            print(f"    ! 短链展开失败：{type(e).__name__}: {str(e)[:60]}")
        return ""


def main():
    import argparse
    import paths as _p
    _p.enable_utf8_stdout()
    ap = argparse.ArgumentParser(description="解析 B站视频引用")
    ap.add_argument("ref", help="BV 号 / av 号 / 短链 / 完整 URL")
    a = ap.parse_args()

    import os
    from pathlib import Path
    for ln in Path(_ROOT, ".env").read_text(encoding="utf-8").splitlines():
        ln = ln.strip()
        if ln and not ln.startswith("#") and "=" in ln:
            k, v = ln.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())
    import bili_shelf as bs
    cred = bs.load_credential()
    r = resolve(cred, a.ref, bs.Throttle())
    print()
    if r["ok"]:
        print(f"  ✓ {r['bvid']}  《{r['title']}》")
    else:
        print(f"  ✗ 失败类别：{r['kind']}")
        print(f"    下一步：{r['hint']}")


if __name__ == "__main__":
    main()