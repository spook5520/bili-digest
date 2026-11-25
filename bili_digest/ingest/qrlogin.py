#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""B站扫码登录 —— 生成二维码、轮询、拿到 SESSDATA

接口依据 bilibili-API-collect 的 QR 登录文档（项目 README 里列的借鉴来源）：
  ① 申请二维码  GET  passport.bilibili.com/x/passport-login/web/qrcode/generate
       → data.url（生成二维码用）、data.qrcode_key（轮询用），密钥 180 秒超时
  ② 轮询         GET  passport.bilibili.com/x/passport-login/web/qrcode/poll?qrcode_key=
       → data.code：86101 未扫码 · 86090 已扫未确认 · 0 成功 · 86038 已失效
       → 成功时 Cookie 在【响应头】里（SESSDATA / bili_jct / DedeUserID）

用法：
  python qrlogin.py            # 生成二维码 → 保存 PNG → 轮询 → 写 .env
  python qrlogin.py --no-save  # 只打印，不写 .env

生成的二维码存成 PNG（终端也能看，但手机扫图更可靠）。扫码后凭证写入项目
根目录的 .env（已在 .gitignore 的忽略范围里）。
"""
import os as _os
import sys as _sys

# 分目录后要先挂【仓库根】才能 import 到 paths ——
# 它负责把各子目录也挂上 sys.path，于是下面的短名导入才成立。
# （此前脚本插的是自己所在的子目录，那对短名导入没有帮助。）
from bili_digest import paths  # noqa: E402,F401


import argparse
import json
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).parent
GEN = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
POLL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

STATUS = {86101: "未扫码", 86090: "已扫码，请在手机上确认",
          86038: "二维码已失效", 0: "登录成功"}


def _get(url: str, timeout: int = 15):
    req = urllib.request.Request(url, headers={"User-Agent": UA,
                                               "Referer": "https://www.bilibili.com/"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = json.loads(r.read().decode("utf-8", errors="ignore") or "{}")
        return body, r.headers


def generate():
    body, _ = _get(GEN)
    d = body.get("data") or {}
    if not d.get("url") or not d.get("qrcode_key"):
        raise SystemExit(f"申请二维码失败：{body}")
    return d["url"], d["qrcode_key"]


def make_image(url: str, out: Path) -> bool:
    try:
        import qrcode
    except ImportError:
        print("  [!] 未装 qrcode（pip install qrcode）—— 只能打印链接，"
              "而链接需要在手机上打开才能扫")
        return False
    img = qrcode.make(url)
    img.save(str(out))
    return True


def poll_once(key: str):
    body, headers = _get(f"{POLL}?{urllib.parse.urlencode({'qrcode_key': key})}")
    code = ((body.get("data") or {}).get("code"))
    raw = headers.get_all("Set-Cookie") or []
    cred = {}
    for c in raw:
        kv = c.split(";", 1)[0]
        if "=" in kv:
            k, v = kv.split("=", 1)
            if k in ("SESSDATA", "bili_jct", "DedeUserID"):
                cred[k] = v
    return code, cred


def _env_path() -> Path:
    """写哪 —— 必须与【读的地方】是同一个文件

    ★ 2026-11-25 修：此前这里写 paths.HERE / ".env"（项目根），
      而 extract._load_env_file() 的搜索顺序是
        ~/.config/bili-digest/.env  →  包内  →  _DATA_DIR
      用户配置目录**优先**（那是为了不让「顺手 cat .env」读到 SESSDATA）。

      后果实测：扫码登录成功、凭据写进了项目根 .env，
      而 load_credential() 读的是 ~/.config 那份 —— 于是「登录成功却还是旧账号」，
      两次扫的是不同账号，读到的 mid 一直没变。

      两个 .env 并存时，「写」和「读」必须指向同一个路径，否则扫码永远「只接了一半」。
    """
    cfg = Path.home() / ".config" / "bili-digest"
    if cfg.exists() or not (paths.HERE / ".env").exists():
        return cfg / ".env"
    return paths.HERE / ".env"


def save_env(cred: dict) -> Path:
    p = _env_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    if p.exists():
        # 换账号前留一份：两个账号的 SESSDATA 都还有效，覆盖掉就只能重扫
        b = p.with_suffix(".env.bak")
        try:
            b.write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
        except OSError:
            pass
        lines = [l for l in p.read_text(encoding="utf-8").splitlines()
                 if not l.startswith("KB_BILI_")]
    lines.append(f"KB_BILI_SESSDATA={cred['SESSDATA']}")
    if cred.get("bili_jct"):
        lines.append(f"KB_BILI_JCT={cred['bili_jct']}")
    if cred.get("DedeUserID"):
        lines.append(f"KB_BILI_DEDEUSERID={cred['DedeUserID']}")
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p


def main() -> int:
    ap = argparse.ArgumentParser(description="B站扫码登录")
    ap.add_argument("--no-save", action="store_true", help="只打印，不写 .env")
    ap.add_argument("--timeout", type=int, default=180, help="等待秒数（默认 180）")
    a = ap.parse_args()

    url, key = generate()
    png = paths.HERE / "qrcode.png"
    ok = make_image(url, png)
    print("  用手机 B站 App 扫码登录：")
    if ok:
        print(f"    二维码图片：{png}")
    print(f"    或在手机上打开：{url}")
    print(f"  （{a.timeout} 秒内有效）\n")

    t0 = time.time()
    last = None
    while time.time() - t0 < a.timeout:
        code, cred = poll_once(key)
        msg = STATUS.get(code, f"未知状态 {code}")
        if msg != last:
            print(f"    [{int(time.time()-t0):>3}s] {msg}")
            last = msg
        if code == 0 and cred.get("SESSDATA"):
            print("\n  ✓ 登录成功")
            if a.no_save:
                print("  （--no-save：未写文件）")
            else:
                print(f"  ✓ 凭证已写入 {save_env(cred)}（不进版本库）")
            return 0
        if code == 86038:
            print("\n  二维码已失效，重跑一次即可")
            return 1
        time.sleep(2)
    print("\n  等待超时，重跑一次即可")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
