# -*- coding: utf-8 -*-
"""visual_desc —— 给「文本信息量少的视频」补画面描述（可选功能，默认不启用）

为什么存在（2026-11-24 PoC 实测）：
    库里 92 条视频【零字幕、零提炼、零评论】，在检索里彻底不存在。
    其中教程/工具/展示类（改注册表、Firefox 扩展、扩展屏）的信息全在画面上，
    字幕路线对它们无能为力。WeMM-Video-2B 能"看画面"生成结构化描述：
    实测从一个字幕为空的视频里读出注册表路径、4 步操作、主题——等于补了一份字幕。

硬约束（决定了这个模块的形态）：
    1. 项目【不保存视频】。要补画面必须临时抓视频，转完即删。
       （原来这里括号里写「音频转完即删」—— 不准确：asr.py:95 的
        paths.ASR_AUDIO_DIR / f"{item_id}.m4a" 是【缓存】路径，
        实测 .cache/asr 下留着 21 个文件 / 196 MB，且对应条目都还在库里。
        那是有意的：重跑 ASR 不必重下。所以视频与音频的处置口径不同，
        别用一句话把两者混在一起。）
    2. WeMM-Video 是 2B 生成模型，纯 CPU 可跑但慢（实测 8 帧 400 token ≈ 128s/条）。
       模型一次加载常驻，批量只加载一次。
    3. 全为可选依赖：torch / transformers / 6GB 权重缺一不可，
       但没装不影响任何既有功能（本模块函数内延迟导入）。

不做的事：
    - 不碰主依赖（pyproject 里只有 [visual] extra）。
    - 不改字幕/提炼口径，只写 kind=visual_desc 的新块，可独立删除。
    - 不批量自动跑——显式 CLI 触发，先 --queue 看候选。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from bili_digest import paths

# 生成配置：PoC 实测口径（8 帧 / 400 token / 约 128s 每条）
DEFAULT_MODEL = "WeMM-Video-2B"
DEFAULT_N_FRAMES = 8
DEFAULT_MAX_TOKENS = 400
EST_SEC_PER_ITEM = 130          # 单条估算（模型常驻后），用于队列预估
PROMPT = (
    "这是一个知识库视频的画面帧。请只提取对检索有用的信息："
    "①画面中出现的软件名、工具名、专有名词和界面文字；"
    "②正在进行的操作步骤（按顺序）；③视频主题。"
    "忽略人物穿着、颜色、背景等装饰性细节。用简洁的中文分条列出。"
)

# 画面补充价值低的标题特征（音乐/歌词/影视/纯氛围）——保守过滤，宁可漏补不瞎补
_LOW_VALUE_RE = re.compile(
    r"歌单|歌词|翻唱|音乐|MV|完整版|催眠|睡觉听|白噪音|"
    r"电影版|解说|影视|短剧|先导|预告|混剪|"
    r"晚安|助眠|氛围|纯音乐|钢琴|吉他|Lo-fi|lofi"
)


def model_dir() -> Path:
    """模型权重目录：优先用环境变量，否则 MODELS_DIR/WeMM-Video-2B"""
    custom = os.environ.get("KB_WEMM_MODEL_DIR")
    if custom:
        return Path(custom).expanduser()
    return paths.MODELS_DIR / DEFAULT_MODEL


def available() -> dict:
    """检测可选依赖与权重是否就位。纯 Read，不导入 torch（避免拖慢调用方）。"""
    import importlib.util
    md = model_dir()
    shards = list(md.glob("model-*.safetensors")) if md.exists() else []
    return {
        "torch": bool(importlib.util.find_spec("torch")),
        "transformers": bool(importlib.util.find_spec("transformers")),
        "soundfile": bool(importlib.util.find_spec("soundfile")),
        "scipy": bool(importlib.util.find_spec("scipy")),
        "pillow": bool(importlib.util.find_spec("PIL")),
        "torchvision": bool(importlib.util.find_spec("torchvision")),
        "ffmpeg": bool(shutil.which("ffmpeg")),
        "yt_dlp": bool(importlib.util.find_spec("yt_dlp")),
        "weights": len(shards) >= 1,
        "weight_bytes": sum(p.stat().st_size for p in shards),
        "model_dir": str(md),
    }


def install_hint(av: dict | None = None) -> str:
    """缺依赖时的安装提示（不自动装）——公开项目要让别人看得懂。"""
    av = av or available()
    missing = []
    for k, tip in (
        ("torch", "torch>=2.4（CPU 版：pip install torch --index-url https://download.pytorch.org/whl/cpu）"),
        ("transformers", "transformers>=5.2"),
        ("soundfile", "soundfile"),
        ("scipy", "scipy"),
        ("pillow", "pillow"),
        ("torchvision", "torchvision"),
    ):
        if not av.get(k):
            missing.append("  - " + tip)
    notes = []
    if missing:
        notes.append("  安装 Python 依赖：pip install \"bili-digest[visual]\"\n" + "\n".join(missing))
    if not av.get("weights"):
        notes.append(
            "  下载模型权重（约 6.5GB）：把 tencent/WeMM-Video-2B 的\n"
            "  两个 safetensors 分片与全部配置/自定义 .py 放到 %s\n"
            "  （HF: https://huggingface.co/tencent/WeMM-Video-2B，可设 KB_WEMM_MODEL_DIR 改路径）"
            % av.get("model_dir"))
    if not av.get("yt_dlp"):
        notes.append("  抓视频需要 yt-dlp：pip install yt-dlp（或本地已有视频用 --video 指定）")
    if not av.get("ffmpeg"):
        notes.append("  抽帧需要 ffmpeg（需在 PATH）")
    return "\n".join(notes)


def low_value_title(title: str | None) -> bool:
    """标题看起来是音乐/影视/氛围类 → 画面补充价值低，跳过。"""
    return bool(_LOW_VALUE_RE.search(title or ""))


# 什么算「可读内容」—— 有它就不必补画面。
#
# ★ 2026-11-25 修：原判据是「【完全没有】任何块」，实测漏了 11 条
#   只有 meta 块的条目（BV143411J7pH / BV1Ckd8BhEkW / BV1KLLz68E4z …）。
#   meta 是「标题+简介合成块」，覆盖率本该 100%，但它不含任何正文 ——
#   有 meta 恰恰说明「抓到了条目、没抓到内容」，那正是最该补画面的情形。
#
#   这与 quality/task_event.py 的空壳口径（无 subtitle/comment/danmaku 可读块，
#   104 条）是同一件事 —— 两处口径必须一致，否则「空壳 104」和「视觉候选 87」
#   两个数字永远说不清为什么对不上。visual_desc 自己产出的块不算可读内容
#   （那是补的结果，不是源材料）。
_READABLE_KINDS = ("subtitle", "subtitle_seg", "comment", "danmaku", "body")
# ★ 刻意不在此列的三种，各有理由（写下来，免得下次被当成漏登记）：
#   meta         标题+简介合成块。有它说明「抓到了条目、没抓到内容」——
#                那恰恰是【该补画面】的情形，所以它不算可读内容。
#   annotation   人的批注，不是视频的内容。一条只有批注的视频，
#                画面里仍然什么都没有 —— 补画面依然有意义。
#   visual_desc  本模块自己的产出。算进去就会形成「补过就不再是空壳」的自证循环
#                （现在 data 里确实有 1 条只有 visual_desc 的条目，它就是因为
#                补过才留在这里，不该再被当成有待补的空壳）。
# 例外只有 derived 那批（summary/key_points/…）—— 它们不在此列也不该在此列：
# 有 derived 说明抓到了内容（哪怕只是标题+评论推的），那是另一类问题
# （质量而非缺失），由 kb_gap / rotation 管，不是画面的靶子。


def candidates(con, limit: int = 20, include_low_value: bool = False) -> list[dict]:
    """候选：没有可读内容的视频（零字幕零评论零正文），无论有没有 meta 块。

    按"最可能是教程/工具"排序：标题命中操作类词优先，其次按时长升序（便宜的先补）。
    """
    _ph = ",".join("?" * len(_READABLE_KINDS))
    rows = con.execute(
        "SELECT i.uid, i.title, i.duration_sec, i.url "
        "FROM item i "
        "WHERE NOT EXISTS ("
        "  SELECT 1 FROM content_block cb WHERE cb.item_uid = i.uid "
        "  AND cb.kind IN (%s))" % _ph, _READABLE_KINDS).fetchall()
    # 操作/工具类标题的正向信号
    howto = re.compile(r"教程|怎么|如何|方法|技巧|设置|修改|安装|解锁|配置|指南|实测|对比|解决|打造|制作")
    out = []
    for uid, title, dur, url in rows:
        # 只处理视频：cv 是专栏图文（无画面可抽），时长 0 的多半也不是视频
        bare = uid.split(":")[-1]
        if not (bare.startswith("BV") or bare.startswith("av")):
            continue
        if not (dur or 0) > 0:
            continue
        if not include_low_value and low_value_title(title):
            continue
        score = (2 if howto.search(title or "") else 0) - (dur or 0) / 600.0
        out.append({"uid": uid, "title": title or "", "duration_sec": dur or 0,
                    "url": url or "", "score": score})
    out.sort(key=lambda x: -x["score"])
    return out[:limit]


def _download_video(uid: str, url: str | None, dest: Path) -> Path:
    """临时抓视频。失败给清晰错误（B 站风控/412 时不要静默）。"""
    if not url:
        bid = uid.split(":")[-1]
        url = f"https://www.bilibili.com/video/{bid}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    # 只要画面，不要音频：B 站大量视频只给 video-only 格式（无合成流），
    # 用 `worst[ext=mp4]` 会报 "Requested format is not available"——
    # 实测 BV1JnN6eJER4 只有 30016/30011 等纯视频流，正是这个坑。
    # worstvideo 优先 mp4，回退任意纯视频，最后才回退 worst。
    cmd = ["yt-dlp", "-f", "worstvideo[ext=mp4]/worstvideo/worst", "--no-playlist",
           "-o", str(dest), url]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0 or not dest.exists() or dest.stat().st_size < 4096:
        raise RuntimeError("yt-dlp 抓视频失败：%s" % (r.stderr or r.stdout or "")[-300:])
    return dest


def extract_frames(video: Path, out_dir: Path, n: int = DEFAULT_N_FRAMES) -> list[Path]:
    """用 ffmpeg 均匀抽 n 帧为 jpg（避开 AV1/torchcodec 兼容问题）。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    for f in out_dir.glob("frame_*.jpg"):
        f.unlink()
    dur = float(subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=nw=1:nk=1", str(video),
    ], text=True).strip())
    fps = max(n / dur, 0.05)
    subprocess.run([
        "ffmpeg", "-y", "-v", "error", "-i", str(video),
        "-vf", f"fps={fps:.4f},scale=512:-2", str(out_dir / "frame_%03d.jpg"),
    ], check=True)
    frames = sorted(out_dir.glob("frame_*.jpg"))
    if len(frames) > n:
        idx = [round(i * (len(frames) - 1) / (n - 1)) for i in range(n)]
        frames = [frames[i] for i in idx]
    if not frames:
        raise RuntimeError("抽帧为空：%s" % video)
    return frames


class WemmEngine:
    """模型常驻封装：一次加载，多次生成。用 with 管理，确保释放内存。"""

    def __init__(self, model_path: Path, max_tokens: int = DEFAULT_MAX_TOKENS):
        # 本地权重、不要联网；进度条刷 1162 行张量加载（实测单次要 300KB 输出）。
        # 用 setdefault，用户仍可用环境变量覆盖。
        os.environ.setdefault("HF_HUB_OFFLINE", "1")
        os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
        os.environ.setdefault("TRANSFORMERS_VERBOSITY", "error")
        import torch
        from transformers import AutoModelForImageTextToText, AutoProcessor
        self.torch = torch
        md = str(model_path)
        t0 = time.time()
        self.processor = AutoProcessor.from_pretrained(md, trust_remote_code=True)
        self.model = AutoModelForImageTextToText.from_pretrained(
            md, trust_remote_code=True, dtype=torch.float32,
        ).to("cpu").eval()
        self.load_sec = time.time() - t0
        self.max_tokens = max_tokens

    def describe(self, frames: list[Path], prompt: str = PROMPT) -> dict:
        """从帧生成结构化描述，返回 {text, elapsed}。"""
        content = [{"type": "image", "image": str(f)} for f in frames]
        content.append({"type": "text", "text": prompt})
        messages = [{"role": "user", "content": content}]
        inputs = self.processor.apply_chat_template(
            messages, tokenize=True, return_dict=True, return_tensors="pt",
            add_generation_prompt=True, enable_thinking=False,
        )
        inputs = inputs.to(device="cpu", dtype=self.torch.float32)
        t0 = time.time()
        with self.torch.inference_mode():
            out = self.model.generate(**inputs, max_new_tokens=self.max_tokens, do_sample=False)
        elapsed = time.time() - t0
        text = self.processor.tokenizer.decode(
            out[0, inputs.input_ids.shape[1]:], skip_special_tokens=True)
        return {"text": text.strip(), "elapsed": elapsed}


def write_desc(con, item_uid: str, text: str, *, elapsed: float = 0.0,
               n_frames: int = 0, model: str = DEFAULT_MODEL) -> int | None:
    """把生成描述写成 content_block(kind=visual_desc)，用权威 add_block 入口。

    provenance 标注生产者，便于将来整体回退/删除这一类块。
    返回 block id；重复（同 item+kind+hash 已存在）返回 None。
    """
    from bili_digest.schema.core_schema import add_block
    extras = {"producer": "wemm-video", "model": model,
              "n_frames": n_frames, "elapsed_sec": round(elapsed, 1)}
    return add_block(con, item_uid, "visual_desc", text,
                     author="wemm-video", extras=extras, index_fts=True)


def visual_item(con, item_uid: str, *, engine: WemmEngine | None = None,
                video: Path | None = None, n_frames: int = DEFAULT_N_FRAMES,
                force: bool = False, index: bool = True) -> dict:
    """单条完整流程：取视频 → 抽帧 → 生成 → 写块 → 增量索引。

    模型常驻：传 engine 复用；不传则本次加载（单条场景）。
    """
    from bili_digest.schema.core_schema import connect  # noqa: F401 （沿用统一连接口径）
    row = con.execute(
        "SELECT title, url FROM item WHERE uid=?", (item_uid,)).fetchone()
    if not row:
        return {"ok": False, "error": "库里没有这条：%s" % item_uid}
    title, url = row[0] or "", row[1] or ""

    # 已有 visual_desc 就跳过（除非 force）
    exists = con.execute(
        "SELECT COUNT(*) FROM content_block WHERE item_uid=? AND kind='visual_desc'",
        (item_uid,)).fetchone()[0]
    if exists and not force:
        return {"ok": False, "skipped": True, "error": "已有画面描述（--force 覆盖）"}

    tmp_dir = paths.DATA_DIR / ".cache" / "visual"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    video_path = Path(video) if video else None
    own_engine = engine is None
    eng = engine
    try:
        if video_path is None:
            video_path = _download_video(item_uid, url, tmp_dir / (item_uid.split(":")[-1] + ".mp4"))
        frames = extract_frames(video_path, tmp_dir / "frames", n_frames)
        if own_engine:
            eng = WemmEngine(model_dir())
        gen = eng.describe(frames)
        if not gen["text"]:
            return {"ok": False, "error": "模型返回空描述"}
        bid = write_desc(con, item_uid, gen["text"], elapsed=gen["elapsed"],
                         n_frames=len(frames))
        con.commit()
        indexed = 0
        if index and bid:
            from bili_digest.retrieve import rag_core as rc
            vi = rc.VectorIndex(paths.VEC, dtype="f16")
            r = rc.index_chunks(con, vi)
            indexed = r.get("new", 0)
        return {"ok": True, "block_id": bid, "chars": len(gen["text"]),
                "elapsed": gen["elapsed"], "n_frames": len(frames),
                "indexed": indexed, "text": gen["text"]}
    finally:
        # 视频只是中转：转完即删（与 ASR 同口径）
        if video is None and video_path and video_path.exists():
            video_path.unlink()
