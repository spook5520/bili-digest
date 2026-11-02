# -*- coding: utf-8 -*-
"""ingest_job —— 把「搜到 → 入库」做成可后台跑、可查进度、可取消的任务

为什么不是一个同步函数：
    一条 19 小时的课，抓内容 + 切段 + 提炼 + 索引要几小时（ASR 尤其）。
    MCP 工具是同步调用，跑满就得等满，期间 agent 完全卡住。
    所以这里只做三件事：起进程、落状态、读状态。真正的活还在 CLI 那条链上。

状态存文件而不是表：
    任务是一次性的（跑完就没价值），塞进 job_log 会污染那张「谁改过库」的账。
    这里只在 job_log 里留一条终态记录（ok/fail），过程走 state.json。
"""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from bili_digest import paths


def jobs_dir() -> Path:
    d = Path(paths.DATA_DIR) / ".cache" / "ingest"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _state_path(job_id: str) -> Path:
    return jobs_dir() / job_id / "state.json"


def _read(job_id: str) -> dict:
    p = _state_path(job_id)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _write(job_id: str, st: dict) -> None:
    p = _state_path(job_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")


def new_job_id(bvid: str) -> str:
    return "%s-%s" % (time.strftime("%Y%m%d-%H%M%S"), bvid[-6:])


def _pipeline(bvid: str, refine: bool) -> list:
    """五步链路 —— 顺序不能换，但中间两步可跳

    fetch    抓元数据 + 内容块 + 分级（唯一一次联网）
    seg      切段（有字幕才需要；纯音乐/无字幕条目此步空转，不做也合法）
    derive   提炼（要钱，¥0.008/条）
    index    建索引（本地 CPU，必须最后做 —— 前面变了它才需要重建）
    """
    py = sys.executable
    steps = [
        ("fetch", [py, "-m", "bili_digest", "fetch", bvid]),
        # 切段没有 kb 子命令，只有模块入口 —— 实测 `kb seg_boundary` 报 invalid choice。
        ("seg", [py, "-m", "bili_digest.distill.seg_boundary", "--build"]),
    ]
    if refine:
        steps.append(("derive", [py, "-m", "bili_digest", "derive",
                                 "--uid", "bilibili:" + bvid]))
    steps.append(("index", [py, "-m", "bili_digest", "index"]))
    return steps


def start(bvid: str, refine: bool = True) -> dict:
    """起后台任务，立刻返回 job_id —— 不等它跑完"""
    job_id = new_job_id(bvid)
    d = jobs_dir() / job_id
    d.mkdir(parents=True, exist_ok=True)
    log = d / "log.txt"
    steps = _pipeline(bvid, refine)
    st = {
        "job_id": job_id,
        "bvid": bvid,
        "refine": refine,
        "status": "running",
        "step": steps[0][0],
        "steps": [s[0] for s in steps],
        "done_steps": [],
        "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "log": str(log),
    }
    _write(job_id, st)
    with open(log, "a", encoding="utf-8") as fh:
        fh.write("=== %s %s ===\n" % (st["started_at"], job_id))
        # 逐段跑并回写 state：串 shell 的话中断后只剩一行「跑到一半」，看不出断在哪步。
    root = str(paths.HERE)
    runner = [sys.executable, "-c", _CHILD % (job_id, bvid, refine, root)]
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = 0x00000008 | 0x00000200  # DETACHED | NEW_GROUP
    else:
        kw["start_new_session"] = True
    subprocess.Popen(runner, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, cwd=root, **kw)
    return st


_CHILD = ("from bili_digest.ingest.ingest_job import child_run; "
          "child_run(%r, %r, %r, %r)")


def child_run(job_id: str, bvid: str, refine: bool, root: str) -> None:
    """子进程入口：逐步执行、每步回写 state、失败即停"""
    import time
    log = jobs_dir() / job_id / "log.txt"
    st = _read(job_id)
    for name, cmd in _pipeline(bvid, refine):
        st.update(step=name, status="running")
        _write(job_id, st)
        t0 = time.time()
        with open(log, "a", encoding="utf-8") as fh:
            fh.write("--- %s start ---\n" % name)
            r = subprocess.run(cmd, stdout=fh, stderr=subprocess.STDOUT, cwd=root)
            fh.write("--- %s rc=%d %.1fs ---\n" % (name, r.returncode, time.time() - t0))
        if r.returncode != 0:
            st.update(status="failed", failed_step=name,
                      finished_at=time.strftime("%Y-%m-%d %H:%M:%S"))
            _write(job_id, st)
            return
        st.setdefault("done_steps", []).append(name)
        _write(job_id, st)
    st.update(status="done", step="",
              finished_at=time.strftime("%Y-%m-%d %H:%M:%S"))
    _write(job_id, st)


def status(job_id: str, tail: int = 12) -> dict:
    """读任务状态；顺带给出日志末尾几行（判断「在跑」还是「卡死」）"""
    st = _read(job_id)
    if not st:
        return {"error": "没有这个任务：%s" % job_id}
    tail_lines = []
    p = Path(st.get("log", ""))
    if p.exists():
        try:
            alll = p.read_text(encoding="utf-8", errors="replace").splitlines()
            tail_lines = alll[-tail:]
        except Exception:
            pass
    st["log_tail"] = tail_lines

    # ★ 活死判定：进程被杀后 state 会永远停在 {step: X, status: running}，
    #   而 status() 只是把它读出来 —— 用户看到「running」以为还在跑，其实早死了。
    #
    #   实测（2026-11-02）：kb_ingest 提交后 11.6 分钟仍在 index，
    #   中途 kill 掉进程，state 就永久停在 running，没有任何超时判定。
    #
    #   修法：用「日志文件的最后修改时间」当心跳 —— 比 started_at 准，
    #   因为 started_at 只说明什么时候开始，不说明还活着没有。
    if st.get("status") == "running":
        import time as _t
        last = None
        try:
            if p.exists():
                last = p.stat().st_mtime
        except Exception:
            pass
        if last is None:
            last = st.get("started_at") or st.get("ts")
        if isinstance(last, str):
            try:
                last = float(last)
            except Exception:
                last = None
        if last:
            idle = _t.time() - float(last)
            st["idle_sec"] = round(idle, 1)
            # 15 分钟没有任何日志变化 = 大概率已死（正常一步最长是 index，且它有进度输出）
            if idle > 900:
                st["status"] = "stalled"
                st["hint"] = ("已 %d 分钟没有日志变化，进程可能已死。"
                              "可 kb_task_status 确认后重跑，或 kb_ingest_cancel 清理。" % int(idle / 60))
    return st


def cancel(job_id: str) -> dict:
    """取消：把 state 置 cancelled 并尽力杀掉子进程

    真正的清理靠子进程自己退出后不再写 state —— 这里只保证「不再被当成在跑」。
    """
    st = _read(job_id)
    if not st:
        return {"error": "没有这个任务：%s" % job_id}
    if st.get("status") in ("done", "failed", "cancelled"):
        return st
    pid = st.get("pid")
    if pid:
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                               capture_output=True)
            else:
                os.kill(int(pid), 15)
        except Exception:
            pass
    st.update(status="cancelled", finished_at=time.strftime("%Y-%m-%d %H:%M:%S"))
    _write(job_id, st)
    return st


def list_jobs(limit: int = 10) -> list:
    d = jobs_dir()
    out = []
    for p in sorted(d.iterdir(), reverse=True)[:limit]:
        st = _read(p.name)
        if st:
            out.append(st)
    return out
