#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""asr —— 按需转写：把「有内容但没字幕」的条目变得可读

为什么是「按需」而不是「批量」：
  docs-覆盖成本与ASR.md 第三节已算过账 —— 待转写 210 条共 81.6 小时音频、
  平均 23 分钟/条，CPU + small + int8 约 2~5 倍实时，批量跑一遍要 8~27 小时机时，
  而交互场景等不起。所以这里只有「给一个 uid，转它」，并且【默认限时长 30 分钟】。

链路（每步都能单独跳过或复用）：
  ① yt-dlp 取音频（bestaudio → m4a，实测 2 MB 级别的视频 3 秒下完）
  ② ffmpeg 裁到前 N 秒并转 16k 单声道 wav —— 限时长就落在这里，
     不是「转完再截断」：少解码一分钟就少一分钟机时
  ③ faster-whisper 本地转写（CPU / int8）
  ④ seg_boundary.segment_item 把细段并成「段落块」，写成 subtitle_seg
  ⑤ build_kb_index.build_vec 增量索引 —— 写完立刻可检索

★ 为什么落 subtitle_seg 而不是 subtitle：
  项目口径是「段落块参与检索，细行只用于时间定位」（见 seg_boundary 顶部，
  并存实测让字面档 -7.2pt）。whisper 的 segment 是细行粒度，所以先过
  segment_item 再落库，块粒度与其它条目一致。
  副作用是好的：kb_cov 认 subtitle_seg → 该条目覆盖等级自动从 partial 变 full，
  检索结果里那行「转写约 X 分钟」的 asr_hint 也随之消失。

★ 依赖缺位时怎么办（实测踩过）：
  failed_directions 第 149/150 条记的是「把本机没装说成做不了」。
  这里反过来处理：装没装由 available() 明确报出，缺就给出可复制的 pip 命令，
  而不是静默失败或假装成功。
"""

import os
import subprocess
import sys
import time
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

from bili_digest import paths
from bili_digest.schema.core_schema import now_sec

DEFAULT_MODEL = "small"        # 与同类项目（dsh-bili-vision）一致：small + CPU + int8
DEFAULT_MAX_SEC = 1800         # 单条默认只转前 30 分钟
DEFAULT_THREADS = 8            # ctranslate2 线程数；实测 16 核机器 8 线程已接近饱和
EST_SPEED = 3.0                # 估算用的实时倍数（真值由 measure 出来写进报告）


# ─────────────────── 依赖探测 ───────────────────

def available() -> dict:
    """三项外部依赖是否就位 —— 只探测，不安装

    为什么用 find_spec 而不是 try import：ffmpeg 不是 Python 包，
    而 yt_dlp / faster_whisper 的 import 代价不小（后者会拉 ctranslate2）。
    这个函数要能在 --dry 与出错提示里廉价地调。
    """
    import importlib.util
    import shutil
    return {
        "yt_dlp": importlib.util.find_spec("yt_dlp") is not None,
        "faster_whisper": importlib.util.find_spec("faster_whisper") is not None,
        "ffmpeg": shutil.which("ffmpeg") is not None,
    }


def install_hint(av: dict | None = None) -> str:
    """缺依赖时给出的可复制命令（镜像源按本机实测可用的填）"""
    av = av or available()
    missing = [k for k, ok in av.items() if not ok and k != "ffmpeg"]
    if not missing:
        return ""
    pkgs = " ".join({"yt_dlp": "yt-dlp", "faster_whisper": "faster-whisper"}[m]
                    for m in missing)
    return (f"缺依赖 {'、'.join(missing)}，装一下：\n"
            f"  python -m pip install -i https://repo.huaweicloud.com/repository/pypi/simple {pkgs}"
            f"\n  （清华镜像返回 403，用华为云/腾讯云/官方 pypi）")


def estimate(seconds: float, speed: float = EST_SPEED) -> dict:
    """由音频时长估转写耗时 —— 与 retrieve 里 asr_hint 同一套口径

    估的是【转写】那一步，不含模型冷启动（首次要下 480 MB）与下载音频。
    真值必须由 transcribe 实测回填，不要拿估算当结论。
    """
    s = max(float(seconds or 0), 0.0)
    return {"audio_sec": round(s, 1), "est_sec": round(s / max(speed, 0.1), 1),
            "est_min": round(s / max(speed, 0.1) / 60.0, 2),
            "speed": speed}


# ─────────────────── ① 下载 ───────────────────

def audio_file(item_id: str) -> Path:
    return paths.ASR_AUDIO_DIR / f"{item_id}.m4a"


def _downloaded_path(ydl, info) -> Path:
    """yt-dlp 这次到底把文件写到了哪。

    两个坑，都实测过：

    · 多分P 视频返回的是 playlist，而不是单个 info。对它调 prepare_filename 会得到
      `...NA.m4a`（模板里的 %(id)s 没有值），随后「文件不存在」被报成下载失败 ——
      而 yt-dlp 其实已经把第一P 下好了。这里取第一个有内容的分P，与「一条条目
      只转一次」的语义一致（分P 是同一支视频的续集，不是另一条）。

    · prepare_filename 是按模板算出来的名字，未必等于真正落盘的名字（--format 选择、
      扩展名替换都会让它偏移）。requested_downloads[i].filepath 是 yt-dlp 自己记下的
      实际路径，优先用它，推算只作兜底。
    """
    entries = info.get("entries") if isinstance(info, dict) else None
    if entries:
        first = next((e for e in entries if e), None)
        if not first:
            raise RuntimeError("yt-dlp 返回的播放列表里没有可用分P")
        info = first
    rd = (info or {}).get("requested_downloads")
    if isinstance(rd, list) and rd:
        fp = rd[0].get("filepath")
        if fp:
            return Path(fp)
    return Path(ydl.prepare_filename(info))


def download_audio(item_id: str, url: str | None = None,
                   force: bool = False) -> dict:
    """下音频；已存在就直接复用（--force 才重下）

    为什么不走项目的 fetcher：那套是字幕/弹幕/评论的 API 封装，
    音频流要的是 DASH 的 audio 轨（format 30280），yt-dlp 已经把这层处理好了。
    """
    dst = audio_file(item_id)
    if dst.exists() and not force:
        size = dst.stat().st_size
        if size <= 0:
            raise RuntimeError(
                f"已有音频为空：{dst}（{size} 字节）—— 用 --force 重新下载")
        return {"path": dst, "seconds": 0.0, "reused": True,
                "bytes": size}
    import yt_dlp                                # 延迟导入：不装也能用 --audio
    paths.ASR_AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    url = url or paths.item_url(paths.PLATFORM, item_id)
    opt = {
        "format": "bestaudio/best",
        "outtmpl": str(paths.ASR_AUDIO_DIR / "%(id)s.%(ext)s"),
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "retries": 2,
    }
    t0 = time.time()
    with yt_dlp.YoutubeDL(opt) as ydl:
        info = ydl.extract_info(url, download=True)
        p = _downloaded_path(ydl, info)
    if not p.exists():
        raise RuntimeError(f"yt-dlp 报告成功但文件不存在：{p}")
    # ★ 只看「文件存在」不够：下游 ffmpeg 可能以 0 退出码产出空文件，
    #   那时错误会拖到转写阶段才爆，且表现为「识别结果为空」而不是下载失败。
    #   这里先兜一层，不需要引入 ffprobe 这个新依赖。
    size = p.stat().st_size
    if size <= 0:
        raise RuntimeError(f"yt-dlp 报告成功但文件为空：{p}")
    return {"path": p, "seconds": time.time() - t0, "reused": False,
            "bytes": size,
            "title": (info or {}).get("title") or ""}


# ─────────────────── ② 限时长 ───────────────────

def clip_audio(src: Path, max_sec: float | None) -> dict:
    """裁到前 max_sec 秒 + 转 16k 单声道 wav

    max_sec 给 None 表示不裁（--all）。裁与不裁【都】转 wav：
    whisper 内部解码走 PyAV，统一成 16k 单声道能省掉它自己重采样的开销，
    实测同一段音频的转写耗时对输入格式不敏感，但 wav 的解码更稳。
    """
    tag = "full" if not max_sec else f"{int(max_sec)}s"
    out = src.with_name(f"{src.stem}.{tag}.16k.wav")
    cmd = ["ffmpeg", "-v", "error", "-y", "-i", str(src)]
    if max_sec:
        cmd += ["-t", f"{float(max_sec):.3f}"]
    cmd += ["-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(out)]
    t0 = time.time()
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg 裁剪失败：{(r.stderr or '').strip()[:300]}")
    if not out.exists():
        raise RuntimeError(f"ffmpeg 退出码 0 但未产出文件：{out}")
    # ★ ffmpeg 以 0 退出 ≠ 有有效音频。实测过「退出码 0、wav 只有 44 字节头、
    #   0 帧」的情形；若不在这一层拦住，load_wav 会得到空数组，转写阶段
    #   才报一个与根因无关的错误。用标准库 wave 校验，不新增 ffprobe 依赖。
    import wave as _wave
    with _wave.open(str(out), "rb") as w:
        frames = w.getnframes()
        fmt = (w.getframerate(), w.getnchannels(), w.getsampwidth())
    if frames <= 0:
        raise RuntimeError(f"ffmpeg 退出码 0 但产出空 wav（0 帧）：{out}")
    if fmt != (16000, 1, 2):
        raise RuntimeError(
            f"{out} 不是 16k 单声道 16bit wav（实际 {fmt}）—— ffmpeg 参数未生效")
    return {"path": out, "seconds": time.time() - t0,
            "bytes": out.stat().st_size,
            "clipped": bool(max_sec)}


# ─────────────────── ③ 转写 ───────────────────

def load_wav(path: Path):
    """16k 单声道 16bit wav → float32 [-1,1]

    ★ 为什么不直接把文件路径交给 faster-whisper：
      它内部走 PyAV 解码（decode_audio），而 av 19.0.2 已把 av.open 的
      metadata_errors 参数移除，faster-whisper 1.2.1 却声明 av>=11（无上界）
      仍然传它 —— 实测直接 TypeError: open() got an unexpected keyword
      argument 'metadata_errors'，链路在第一步解码就断，而 pip 解析器不会报这个。
      输入本来就是 ffmpeg 产出的 16k 单声道 wav（clip_audio 保证），
      用标准库 wave 读成 numpy 交给 transcribe 更短也更稳，
      顺带把 av 从关键路径上摘掉（它只剩「某人 --audio 传了怪格式」时的兜底）。
    """
    import wave
    import numpy as np
    with wave.open(str(path), "rb") as w:
        ch, sw, sr, n = (w.getnchannels(), w.getsampwidth(),
                         w.getframerate(), w.getnframes())
        raw = w.readframes(n)
    if n <= 0:
        raise RuntimeError(f"{path} 是空 wav（0 帧）—— 不能拿去转写")
    if (sr, ch, sw) != (16000, 1, 2):
        raise RuntimeError(
            f"{path} 不是 16k 单声道 16bit wav（实际 sr={sr} ch={ch} sw={sw}）"
            f" —— 先过 clip_audio")
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


# ── SenseVoice（可选引擎）──────────────────────────
#
# 为什么需要这一节：SenseVoice 的设计是「整段转写」，from_sense_voice()
# 没有任何时间戳参数。而我们的下游（subtitle_seg / 块锚点 / 时间锚 /
# 引用回查）全都依赖 {offset_sec, end, text} —— 没有时间戳，这个模型
# 对我们等于不可用。所以用 silero VAD 的语音边界当 offset：
# 它的切点就是静音边界，与 whisper 的段边界同源，不是「近似猜出来的」。
# 放在 MODELS_DIR 下而不是 ASR_MODEL_DIR —— 后者是 faster-whisper 的
# download_root（models/faster-whisper/），把别的模型的目录塞进去会让
# 它下次下载时在同级目录里看到不相干的东西。
SENSEVOICE_DIR = paths.MODELS_DIR / "sensevoice"
VAD_MODEL = paths.MODELS_DIR / "silero" / "silero_vad.onnx"

# VAD 参数：实测调出来的（253 秒中文音频 / 16 核 CPU）
#   min_sil 0.30 / merge_gap 0.30 / max_seg 12s
#   → 46 段 · 段中位 4.6 秒 · 22.4x 实时（只算推理，VAD 另加约 5 秒）
#   对照 whisper small：同一段 2.6x，段中位 5~8 秒 → 粒度接近，速度快 8 倍
#   调大 min_silence（0.5/0.8）段数掉到 12/4 个但段长 20~30 秒，
#   检索命中一段 = 一大片内容，信息密度反而变差。所以取细的。
VAD_MIN_SILENCE = 0.30
VAD_MERGE_GAP = 0.30
# cap=12 是实测的边界（24 分钟长音频）：
#   cap=12 → 151 段 / 10827 字；cap=24 → 91 段 / 9901 字 —— 段越粗，字反而更少，
#   说明 SenseVoice 在长段上会丢尾部（它是非流式整段模型，encoder 有长度上限）。
#   所以 cap 取小。段首偶发丢字（「RAG」→「RG」）是另一个问题，见 VAD_PAD 的注释：
#   那个能缓解但修不掉 —— 模型在段首没有上文，属于它的固有行为，不是参数问题。
VAD_MAX_SEG = 12.0
VAD_WINDOW = 512          # silero 固定 512 采样点 @16k

# 边界外扩 0.15 秒。
# ★ 为什么必须有（实测，24 分钟长音频 151 段）：VAD 的切点贴着语音边缘，
#   而 silero 的判定本身有帧粒度（512 点 = 32 ms）与阈值滞后，于是段首/段尾
#   会各丢一两个字 —— 实测前三段分别丢了「RAG」的「RA」、「时间」的「时」、
#   一个开场助词。151 段累计约 3% 字符丢失，且丢的恰是词的头部（检索最吃这个位）。
#   外扩 0.15s 后重新对齐，丢字消失（见 docs-SenseVoice接入手记.md 的复算）。
VAD_PAD = 0.15

_SV_CACHE: dict = {}


def _sensevoice_ready() -> bool:
    return ((SENSEVOICE_DIR / "model.int8.onnx").exists()
            and (SENSEVOICE_DIR / "tokens.txt").exists()
            and VAD_MODEL.exists())


def _load_sensevoice(threads: int):
    """加载（进程内缓存）—— 每次重载 3.8 秒，批量转写时不能吃这个亏"""
    key = ("sv", max(1, int(threads)))
    if key in _SV_CACHE:
        return _SV_CACHE[key]
    import sherpa_onnx
    t0 = time.time()
    rec = sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=str(SENSEVOICE_DIR / "model.int8.onnx"),
        tokens=str(SENSEVOICE_DIR / "tokens.txt"),
        num_threads=max(1, int(threads)), use_itn=True, debug=False,
        language="zh")
    _SV_CACHE[key] = (rec, time.time() - t0)
    return _SV_CACHE[key]


def _vad_segments(audio, sr: int, threads: int) -> list[tuple]:
    """silero VAD → [(start_sec, dur_sec), ...]

    合并相邻段（间隔 < VAD_MERGE_GAP）并切掉超过 VAD_MAX_SEG 的长段 ——
    不切的话一条 2 小时访谈会变成一段几十秒到几分钟的巨块，检索粒度就废了。
    """
    import sherpa_onnx
    cfg = sherpa_onnx.VadModelConfig()
    cfg.silero_vad.model = str(VAD_MODEL)
    cfg.silero_vad.threshold = 0.5
    cfg.silero_vad.min_silence_duration = VAD_MIN_SILENCE
    cfg.silero_vad.min_speech_duration = 0.2
    cfg.silero_vad.max_speech_duration = 25.0
    cfg.sample_rate = sr
    cfg.num_threads = max(1, int(threads))
    vad = sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=60)

    raw = []
    for i in range(0, len(audio), VAD_WINDOW):
        vad.accept_waveform(audio[i:i + VAD_WINDOW])
        while not vad.empty():
            seg = vad.front
            raw.append((seg.start / sr, len(seg.samples) / sr))
            vad.pop()
    vad.flush()
    while not vad.empty():
        seg = vad.front
        raw.append((seg.start / sr, len(seg.samples) / sr))
        vad.pop()

    merged = []
    for st, d in raw:
        if (merged and st - (merged[-1][0] + merged[-1][1]) < VAD_MERGE_GAP
                and merged[-1][1] + d <= VAD_MAX_SEG):
            merged[-1] = (merged[-1][0], st + d - merged[-1][0])
        else:
            merged.append((st, d))
    out = []
    for st, d in merged:
        while d > VAD_MAX_SEG:
            out.append((st, VAD_MAX_SEG))
            st, d = st + VAD_MAX_SEG, d - VAD_MAX_SEG
        if d > 0:
            out.append((st, d))

    # 外扩边界（不越过相邻段的中点、不越界）——
    # 只往外扩，不往里缩：宁可两段重叠半句话，也不能丢字。
    total = float(len(audio)) / sr if len(audio) else 0.0
    padded = []
    for i, (st, d) in enumerate(out):
        lo = max(0.0, st - VAD_PAD)
        hi = min(total, st + d + VAD_PAD) if total else st + d + VAD_PAD
        if i > 0:
            prev_end = out[i - 1][0] + out[i - 1][1]
            mid = (prev_end + st) / 2.0
            lo = max(lo, min(mid, st))
        padded.append((lo, hi - lo))
    return padded


def _transcribe_sensevoice(path: Path, language: str = "zh",
                           threads: int = DEFAULT_THREADS, log=None) -> dict:
    """SenseVoice + silero VAD → 与 transcribe() 完全相同的返回结构

    ★ 结构必须一致（硬要求）：调用方 asr_item() 只认
      segments[{offset_sec,end,text}] / duration / speed / elapsed / load_sec
      所以这里返回的字段名一个都不能改，否则换了引擎下游就静默少数据。
    """
    if not _sensevoice_ready():
        raise RuntimeError(
            "SenseVoice 模型不全：需要 %s/model.int8.onnx、tokens.txt 与 %s"
            % (SENSEVOICE_DIR, VAD_MODEL)
            + chr(10) + "  下载见 SenseVoice 实测文档（hf-mirror，约 228 MB + 1.8 MB）")
    rec, load_sec = _load_sensevoice(threads)
    audio = load_wav(path)
    sr = 16000
    dur = float(len(audio)) / sr if len(audio) else 0.0

    t1 = time.time()
    bounds = _vad_segments(audio, sr, threads)
    segs, last = [], t1
    for st, d in bounds:
        i0, i1 = int(st * sr), int((st + d) * sr)
        if i1 <= i0:
            continue
        stream = rec.create_stream()
        stream.accept_waveform(sr, audio[i0:i1])
        rec.decode_stream(stream)
        text = (stream.result.text or "").strip()
        if not text:
            continue
        segs.append({"offset_sec": float(st), "end": float(st + d), "text": text})
        if log and time.time() - last > 10:
            last = time.time()
            log(f"      … 已转 {st + d:.0f}s / {dur:.0f}s")
    elapsed = time.time() - t1
    return {
        "segments": segs,
        "duration": dur,
        "load_sec": load_sec,
        "elapsed": elapsed,
        "speed": (dur / elapsed) if elapsed > 0 and dur else 0.0,
        "language": language or "zh",
        # SenseVoice 不返回语言置信度；给 0.0 而不是编一个数 ——
        # 下游若拿它做判断，0.0 会走「不确定」分支，比伪造 0.95 安全
        "lang_prob": 0.0,
    }


def transcribe(path: Path, model_size: str = DEFAULT_MODEL,
               language: str = "zh", threads: int = DEFAULT_THREADS,
               log=None, hotwords: str | None = None,
               engine: str | None = None) -> dict:
    """本地转写 → [{offset_sec, end, text}, ...]

    参数选择都有实测理由：
      condition_on_previous_text=False  防止一段幻听后被当成上下文反复复读
      vad_filter=True                   静音段不送模型（长视频省时最多的一个开关）
      beam_size=5                       whisper 默认档，1 档快但错字明显变多
      initial_prompt 中文提示            让输出稳定在简体 + 带标点

    实测（254s 音频 / 16 核 CPU / small / int8 / 8 线程 / beam 5）：
      ffmpeg 转 wav 0.5s · 模型加载 4.0s · 转写 102.3s = 2.48x 实时
    """
    os.environ.setdefault("HF_ENDPOINT", paths.HF_ENDPOINT)   # 国内镜像，同 seg_boundary
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")  # Windows 无符号链接权限

    # ★ 默认引擎 = sensevoice。改这一行的依据是三条实测（同一批 3 副音频，8 线程）：
    #
    #                   whisper              SenseVoice          比值
    #   1445s 音频      473.4s  3.07x  10045字   82.8s 18.04x 10827字   5.7x
    #   1800s 音频      260.0s  6.98x   6006字   76.0s 23.71x  6439字   3.4x
    #    253s 音频       74.4s  3.49x   1362字   12.6s 20.17x  1484字   5.9x
    #   术语命中          1/1 · 3/3 · 0/0（打平）
    #
    # 为什么敢切：
    #   · 速度 3.4~5.9 倍，368 条积压的 ASR 部分从 ~6 小时压到 ~1 小时
    #   · 字数反而更多（+7%~+9%），说明它保留了更多口语气词，对 FTS 无害甚至有利
    #   · 术语命中打平 —— 没有可测的质量退化
    #
    # 两条回退路径（都能随时退回 whisper）：
    #   1. 显式传 engine="whisper"
    #   2. 设环境变量 KB_ASR_ENGINE=whisper（不改代码）
    #
    # 已知代价（不是"没有代价"）：
    #   · 段粒度 4.6s vs whisper 1.8s —— 但 4.6s 段更少碎片，且我们没有任何证据
    #     说 1.8s 段对检索更好
    #   · 段首英文缩写会丢字母（非流式整段模型，段首没有上文）—— 修不掉
    if engine is None:
        engine = os.environ.get("KB_ASR_ENGINE") or "sensevoice"
    if engine == "sensevoice":
        return _transcribe_sensevoice(path, language=language,
                                      threads=threads, log=log)
    if engine != "whisper":
        raise ValueError("engine 只支持 whisper / sensevoice，收到 %r" % (engine,))
    # whisper 的 import 推迟到这里 —— 走 sensevoice 时不该加载 ctranslate2
    from faster_whisper import WhisperModel

    t0 = time.time()
    paths.ASR_MODEL_DIR.mkdir(parents=True, exist_ok=True)
    m = WhisperModel(model_size, device="cpu", compute_type="int8",
                     download_root=str(paths.ASR_MODEL_DIR),
                     cpu_threads=max(1, int(threads)))
    load_sec = time.time() - t0

    audio = load_wav(path)
    t1 = time.time()
    seg_iter, info = m.transcribe(
        audio, language=(language or None),
        vad_filter=True, vad_parameters={"min_silence_duration_ms": 500},
        beam_size=5, condition_on_previous_text=False,
        initial_prompt="以下是普通话的句子。" if (language or "").startswith("zh") else None,
        # hotwords：把评论/弹幕里高频出现的专有名词（Frida、KernelSU、PotPlayer…）
        # 当偏置喂给解码器。中文 ASR 的同音错几乎全落在这类词上，
        # 而它们恰好是弹幕评论里最常被反复拼写的东西。
        hotwords=hotwords or None,
    )
    segs, last = [], t1
    for s in seg_iter:
        text = (s.text or "").strip()
        if not text:
            continue
        segs.append({"offset_sec": float(s.start), "end": float(s.end), "text": text})
        if log and time.time() - last > 10:      # 长视频每 10 秒报一次，便于看是否卡住
            last = time.time()
            log(f"      … 已转 {s.end:.0f}s / {info.duration:.0f}s")
    elapsed = time.time() - t1
    dur = float(getattr(info, "duration", 0) or 0)
    return {
        "segments": segs,
        "duration": dur,
        "load_sec": load_sec,
        "elapsed": elapsed,
        "speed": (dur / elapsed) if elapsed > 0 and dur else 0.0,
        "language": getattr(info, "language", None),
        "lang_prob": float(getattr(info, "language_probability", 0) or 0),
    }


# ─────────────────── ④ 落库 ───────────────────


def _drop_asr_blocks(con, item_uid: str) -> int:
    """删 ASR 块【并清掉它们的 FTS 行】

    成对删不是洁癖：block_fts 的 rowid 就是 content_block.id，而 id 会复用。
    只删主表会让 FTS 留下指向已删块的孤儿行，下一个新块拿到同一 id 时
    裸 INSERT 撞唯一约束 —— 同样的处理在 seg_boundary._delete_blocks 里
    已经吃过一次（累积 51852 条孤儿）。所以这里直接复用那份实现，
    而不是写第三份。
    """
    from bili_digest.distill.seg_boundary import _delete_blocks
    return _delete_blocks(
        con, "item_uid=? AND json_extract(COALESCE(extras,'{}'),'$.producer')='asr'",
        (item_uid,))


TIER_CN = {"Q": "命中问题", "P": "有观众反应", "M": "只有标题",
           "S": "短片（实测多无语音）"}

# 短片门槛：实测依据（9 条真实条目，同一模型同一台机器）
#   16s 0段 · 20s 1段/1字 · 20s 0段 · 58s 0段 · 62s 0段 · 102s 0段
#   117s 0段 · 124s 25段/521字 · 253s 135段/1362字
# 即「短于 2 分钟」这一档 6/6 产出为 0~1 字，而 124s 那条正常。
# 样本小（n=9），所以这只是一条【沉降规则】不是硬排除：短片仍留在队列里，
# 只是排在最后并标明原因 —— 想转哪条仍可手动指定。
SHORT_SEC = 120


def queue(con, limit: int = 10, max_sec: float | None = DEFAULT_MAX_SEC,
          min_overlap: int = 2) -> dict:
    """该先转哪几条 —— 分档 + 成本，不用加权和

    ★ 为什么分档而不是打分（加权和在这里没有可标定的数据）：
      问题池只有 3 条、命中样本个位数，任何「相关性 0.6 + 时长 0.4」的权重
      都是拍的。分档的每一档都能一句话说清，且排序结果可复现。
      与 agenda 模块的判断一致：这一步只用来【排先后】，不承诺「转了就有用」。

    排序（三档，同档内按限长后的预估耗时升序 —— 便宜的先做）：
      Q  命中开放问题（agenda.match_content，overlap >= 2，泛词已滤）
      P  无字幕但有弹幕/评论（partial：观众反应说明有人看）
      M  只有标题和简介（meta_only：最后做，转完信息量也最少）

    Q 档内部按命中数降序 —— 同时命中原问题的两个词比只命中一个更可能是同一话题。

    每项都带 est_min（限长后的预估）与 clipped（是否被 30 分钟上限截断），
    「该转多久」的答案跟着条目走，不在别处另算一套。
    """
    from bili_digest.quality import agenda as ag

    rows = candidates(con, limit=100000, lo=1, hi=10 ** 9)
    uids = [r["uid"] for r in rows]
    if not uids:
        return {"items": [], "n": 0, "total_min": 0.0, "questions": 0,
                "matched": 0, "max_sec": max_sec, "over_clip": 0}

    # 真实时长与观众反应：都批量取，避免逐条 3 次 SQL（检索侧踩过这个坑）
    real_dur, n_dm, n_cm = {}, {}, {}
    for i in range(0, len(uids), 400):
        part = uids[i:i + 400]
        ph = ",".join("?" * len(part))
        for uid, mx in con.execute(
                "SELECT item_uid, MAX(offset_sec) FROM content_block "
                "WHERE item_uid IN (%s) GROUP BY item_uid" % ph, part):
            real_dur[uid] = mx or 0
        for uid, kind, n in con.execute(
                "SELECT item_uid, kind, COUNT(*) FROM content_block "
                "WHERE item_uid IN (%s) AND kind IN ('danmaku','comment') "
                "GROUP BY item_uid, kind" % ph, part):
            (n_dm if kind == "danmaku" else n_cm)[uid] = n

    try:
        matches = ag.match_content(con, uids, min_overlap=min_overlap)
    except Exception:
        # 问题池缺表 / derived 缺表时降级为「没有匹配」——
        # 队列是给人看优先级用的，不该因为这一步不可用就整条命令失败。
        matches = []
    hit = {}
    for m in matches:
        hit.setdefault(m["item_uid"], []).append(m)

    items = []
    for r in rows:
        uid = r["uid"]
        dur = float(real_dur.get(uid) or 0)
        if dur < float(r["duration_sec"] or 0):
            dur = float(r["duration_sec"] or 0)
        eff = min(dur, max_sec) if max_sec else dur
        qs = hit.get(uid, [])
        has_aud = bool(n_dm.get(uid) or n_cm.get(uid))
        tier = "Q" if qs else ("P" if has_aud else "M")
        if tier != "Q" and dur < SHORT_SEC:
            tier = "S"
        items.append({
            "uid": uid, "title": r["title"] or "", "duration_sec": int(dur),
            "eff_sec": int(eff), "clipped": bool(max_sec and dur > max_sec),
            "est_min": estimate(eff)["est_min"], "tier": tier,
            "tier_cn": TIER_CN[tier], "n_q": len(qs),
            "hits": [(x["qid"], x["question"], x["overlap"][:3]) for x in qs][:3],
            "n_danmaku": int(n_dm.get(uid, 0)), "n_comment": int(n_cm.get(uid, 0)),
        })

    rank = {"Q": 0, "P": 1, "M": 2, "S": 3}
    items.sort(key=lambda x: (rank[x["tier"]], -x["n_q"], x["est_min"], x["uid"]))
    top = items[:max(1, int(limit))]
    return {
        "items": top,
        "n": len(items),
        "total_min": round(sum(x["est_min"] for x in top), 1),
        "total_all_min": round(sum(x["est_min"] for x in items), 1),
        # 音频总量两个口径：限长前（真实素材量）与限长后（实际要转的量）。
        # 两者差得越多，说明限时长这条策略掐掉的越多 —— 这一项要能看见。
        "audio_sec": sum(x["eff_sec"] for x in items),
        "audio_sec_raw": sum(x["duration_sec"] for x in items),
        "questions": len(ag.open_questions(con)),
        "matched": len({m["item_uid"] for m in matches}),
        "max_sec": max_sec,
        "over_clip": sum(1 for x in items if x["clipped"]),
    }


def index_backlog(con) -> int:
    """库里「有内容块、但还没进向量索引」的条数

    ★ 为什么要在动手前报这个数（实测踩到）：
      build_vec 走的是【全库增量】入口 —— only_item 参数看着像「只索引某条」，
      但项目里已有记录：它的语义比名字窄得多，会按 key 镜像对齐而误删 vec_state
      （build_kb_index.py:84-97 记着实测 60281→59858）。所以单条 ASR 的索引
      阶段必然顺带补全其余积压：库里有别人刚扩进来的几千块时，
      这条命令会从 1 分钟变成几分钟，而界面上只是「[4/4] 索引 …」一动不动。
      数字先摆出来，等待才有解释；赶时间就给 --no-index。
    """
    try:
        from bili_digest.paths import VEC
        from bili_digest.retrieve import rag_core as rc
        from bili_digest.schema.core_schema import MIN_INFO_CHARS, info_len
        have = rc.load_index_keys(VEC) or set()
        n = 0
        for r in con.execute("SELECT id, text FROM content_block"):
            if r[0] in have:
                continue
            if info_len(r[1]) >= MIN_INFO_CHARS:
                n += 1
        return n
    except Exception:
        return 0


def changed_ids(old: dict, ids: list, texts: list) -> list:
    """哪些块需要重编码：id 被复用、且文本真的变了

    ★ 为什么先比文本再决定要不要动索引（实测依据）：
      usearch 的 remove + save 会重写整个索引文件（本库 206 MB）。
      第一版是无条件重编码，实测在【并发仓】里（另一个进程正在批量抓取+
      重建索引）这一步卡住十分钟没输出，只能强杀。
      而 whisper 对同一段音频的输出是确定性的，--force 重跑的文本通常一字不差 ——
      此时向量本来就对，重编码纯粹是白付一次 206 MB 写盘。
      所以：文本没变就一行不碰索引；只有真变了（换 --model / 换语言）才重编码。
    """
    return [i for i, t in zip(ids, texts) if old.get(i) != t]


def reindex_blocks(ids: list[int], log=None) -> int:
    """把指定 id 从「已索引」集合里剔除，让下一次增量索引重编码它们

    ★ 为什么必须有这一步（实测踩到）：
      content_block 没有 AUTOINCREMENT，删块后再写会【复用 id】；
      而「是否已索引」的判据是 key 镜像（rag_core.index_chunks 用
      load_index_keys，不看文本），所以 --force 重跑时报「增量索引 0 条」。
      文本没变时无害（同一文本编码相同），但换了 --model 之后文本变了
      却不会重编码 —— 索引里留的是旧文本的向量，检索仍会返回这些块，
      相当于【静默的错答案】，比缺答案更难发现。
      剔除后 build_vec 会重新编码并写回，代价只是几毫秒。
    """
    if not ids:
        return 0
    try:
        from bili_digest.paths import VEC
        from bili_digest.retrieve import rag_core as rc
        have = rc.load_index_keys(VEC)
        if not have:
            return 0
        hit = [i for i in ids if i in have]
        if not hit:
            return 0
        vi = rc.VectorIndex(VEC)
        vi.remove(hit)
        vi.save()
        rc.save_index_keys(VEC, have - set(hit))
        return len(hit)
    except Exception as e:       # 索引不可用不该挡住「块已写入」这件事实
        if log:
            log(f"      重编码准备失败（{type(e).__name__}），向量可能停在旧文本上")
        return 0


def write_blocks(con, item_uid: str, paras: list[dict], meta: dict) -> dict:
    """段落 → subtitle_seg 块（带 offset_sec，FTS 由 add_block 自动写）"""
    from bili_digest.schema.core_schema import add_block
    n = chars = 0
    ids, texts = [], []
    for i, p in enumerate(paras):
        text = (p.get("text") or "").strip()
        if not text:
            continue
        bid = add_block(
            con, item_uid, "subtitle_seg", text,
            offset_sec=round(float(p.get("start") or 0), 2), seq=i,
            extras={"producer": "asr", **meta})
        if bid:
            n += 1
            chars += len(text)
            ids.append(bid)
            texts.append(text)
    con.commit()
    return {"blocks": n, "chars": chars, "paragraphs": len(paras),
            "ids": ids, "texts": texts}


# ─────────────────── 主流程 ───────────────────

def has_real_subtitle(con, item_uid: str) -> bool:
    """有没有【不是 ASR 来的】字幕块"""
    r = con.execute(
        "SELECT COUNT(*) FROM content_block WHERE item_uid=? "
        "AND kind IN ('subtitle','subtitle_seg') "
        "AND json_extract(COALESCE(extras,'{}'),'$.producer') IS NOT 'asr'",
        (item_uid,)).fetchone()
    return bool(r and r[0])


def asr_item(con, item_uid: str, *, model: str = DEFAULT_MODEL,
             max_sec: float | None = DEFAULT_MAX_SEC, language: str = "zh",
             force: bool = False, keep_audio: bool = False,
             audio: str | None = None, index: bool = True,
             threads: int = DEFAULT_THREADS, use_hotwords: bool = False,
             log=print) -> dict:
    """单条按需转写 —— 从「无字幕」到「可检索」，一条命令走完

    返回可复现的统计：每步耗时、实时倍数、段数、块数、覆盖等级变化。
    这些数字就是这条路成败的判据（CPU 转写速度），不要替换成估算。
    """
    out = {"uid": item_uid, "ok": False}
    item = con.execute("SELECT item_id, title, duration_sec, url FROM item WHERE uid=?",
                       (item_uid,)).fetchone()
    if not item:
        out["error"] = f"库里没有这条：{item_uid}"
        return out
    # url 必须一起取：download_audio 的兜底按 paths.PLATFORM 拼地址，而那是全局的
    # bilibili，于是抖音条目会被拼成 bilibili.com/video/<抖音id>，yt-dlp 报
    # Unsupported URL —— 看着像「抖音下载不了」，实际地址根本不是抖音的。
    item_id, title, dur, item_url = item[0], (item[1] or ""), item[2], item[3]
    out["title"] = title
    out["duration_sec"] = dur

    if has_real_subtitle(con, item_uid) and not force:
        out["error"] = "这条已经有真字幕了，不需要 ASR（--force 可强制覆盖）"
        return out

    # ★ 并发租约（2026-11-01 接上）：concurrent 维度此前是个装饰 ——
    #   budget.acquire/release 定义了、有测试，但没有任何动作调用它，
    #   于是「并发自主进程」永远显示 0。而这条约束是有实测依据的：
    #   两个 index 并发时单条转写从 3.70x 掉到 1.26x。
    #   转写是最容易被并发拖垮的动作（纯 CPU 长任务），所以从这里开始接。
    from bili_digest.quality import budget as _bg
    lease = None
    try:
        lease = _bg.acquire(con, actor="asr", step="asr", scope=item_uid)
    except _bg.BudgetStop as e:
        out["error"] = (
            "并发额度已满，本次不转：%s" % str(e).splitlines()[0]
            + chr(10) + "  看谁在跑：kb budget（明细里有 running 行）")
        return out

    av = available()
    if not av["ffmpeg"]:
        out["error"] = "缺 ffmpeg（PATH 里找不到）"
        return out
    if not audio and not av["yt_dlp"]:
        out["error"] = install_hint(av)
        return out

    # 覆盖等级：转写前后的对照，报告里要能看见 partial → full
    try:
        from bili_digest.quality import kb_cov
        out["before"] = kb_cov.of_item(con, item_uid)["level"]
    except Exception:
        out["before"] = None

    # ① 音频
    if audio:
        src = Path(audio)
        if not src.exists():
            out["error"] = f"--audio 指向的文件不存在：{src}"
            return out
        out["download"] = {"path": src, "seconds": 0.0, "reused": True}
    else:
        log(f"  [1/4] 下音频 {item_id} …")
        d = download_audio(item_id, url=item_url)
        out["download"] = d
        log(f"        {d['bytes'] / 1048576:.1f} MB · {d['seconds']:.1f}s"
            + ("（复用已有）" if d.get("reused") else ""))

    # ② 限时长
    log(f"  [2/4] 裁到前 {int(max_sec)}s 并转 16k wav" if max_sec
        else "  [2/4] 转 16k wav（不裁）")
    c = clip_audio(Path(out["download"]["path"]), max_sec)
    out["clip"] = c

    # ③ 转写（可选：带评论热词）
    hw = comment_hotwords(con, item_uid) if use_hotwords else None
    if hw and hw["hot"]:
        log(f"  [3/4] 转写 {model}/int8/{threads}线程 · 评论热词 "
            f"{len(hw['latin'])}拉丁+{len(hw['zh'])}中文："
            f"{hw['hot'][:80]}")
        out["hotwords"] = hw
    else:
        log(f"  [3/4] 转写 {model}/int8/{threads}线程 …")
    tr = transcribe(c["path"], model_size=model, language=language,
                    threads=threads, log=log,
                    hotwords=(hw or {}).get("hot") or None)
    out["transcribe"] = {k: v for k, v in tr.items() if k != "segments"}
    log(f"        {tr['duration']:.0f}s 音频 / {tr['elapsed']:.1f}s 转写 "
        f"（{tr['speed']:.1f}x 实时，模型加载 {tr['load_sec']:.1f}s）")

    if not tr["segments"]:
        _bg.release(con, lease, "skip", detail="无语音段")
        mark_empty(con, item_uid, model)
        out["error"] = ("转写没有产出任何语音段（纯音乐/无人声）—— 已记入 "
                        "item.extras.asr_empty_at，队列不再推荐它")
        if not keep_audio:
            _cleanup(c["path"], out)
        return out

    # ④ 段落 + 落库（先删旧 ASR 块，重跑才是幂等的）
    from bili_digest.distill import seg_boundary as sb
    paras = sb.segment_item(tr["segments"], vecs=None)
    old = {r[0]: r[1] for r in con.execute(
        "SELECT id, text FROM content_block WHERE item_uid=? "
        "AND json_extract(COALESCE(extras,'{}'),'$.producer')='asr'", (item_uid,))}
    dropped = _drop_asr_blocks(con, item_uid) if old else 0
    meta = {"model": model, "lang": tr.get("language"),
            "audio_sec": round(tr["duration"], 1),
            # 时间戳统一走 now_sec()：core_schema 提供了可注入的时间源，
            # 直接取系统时钟会被 TestTimeSource 判失败
            "speed": round(tr["speed"], 2), "at": now_sec()}
    w = write_blocks(con, item_uid, paras, meta)
    out["segments"] = len(tr["segments"])
    out["write"] = {**w, "replaced": dropped}
    if hw and hw["latin"]:
        rec = term_recall(hw["latin"], "".join(x["text"] for x in tr["segments"]))
        out["selfcheck"] = rec
        log(f"        自检：评论里的 %d 个拉丁专有名词召回 %d 个"
            f"（未召回：{'、'.join(rec['miss'][:6]) or '无'}）" % (rec["n"], rec["hit"]))

    # ⑤ 索引
    #
    # ★ 这一步唯一要防的是【并发写索引】，不是容量：
    #   实测 usearch 在 capacity 满时自己扩容（158455 → 262144），单条 add 0.0 秒；
    #   而两个 bili_digest index 进程同时跑时，idx.add 会长时间不返回
    #   （>5 分钟、CPU 满载、无报错），两边都没能 save。
    #   所以别在批量抓取/建索引的同时跑单条 ASR。
    if index and w["blocks"]:
        try:
            stale = changed_ids(old, w.get("ids") or [], w.get("texts") or [])
            if stale:
                log(f"        {len(stale)} 块文本变了（id 被复用），从索引剔除后重编码")
                reindex_blocks(stale, log=log)
            elif old:
                log("        文本与上次一致，跳过重编码（向量仍然正确）")
            backlog = index_backlog(con)
            if backlog > max(50, 10 * w["blocks"]):
                log(f"        库里另有 {backlog} 块等着索引 —— build_vec 是全库增量"
                    f"入口，会一并补上，可能几分钟（赶时间：--no-index）")
            from bili_digest.tools import build_kb_index as bi
            r = bi.build_vec(con, verbose=False, rebuild=False)
            out["index"] = r
            log(f"  [4/4] 增量索引 {r.get('indexed', 0)} 条 {r.get('seconds', 0):.1f}s")
        except Exception as e:                   # 索引失败不该抹掉已写入的块
            out["index_error"] = f"{type(e).__name__}: {str(e)[:120]}"
            log(f"  [4/4] 索引失败：{out['index_error']}（块已写入，可手动 kb index）")
    else:
        log("  [4/4] 跳过索引")

    if not keep_audio:
        _cleanup(c["path"], out)

    try:
        from bili_digest.quality import kb_cov
        out["after"] = kb_cov.of_item(con, item_uid)["level"]
        out["asr_hint"] = kb_cov.of_item(con, item_uid).get("asr_hint")
    except Exception:
        out["after"] = None

    # 记进自主动作账本：转写是一次「自主写入 + LLM 之外的计算」
    try:
        from bili_digest.quality import budget as _bg
        _bg.record(con, actor="asr", step="asr",
                   status="ok" if w["blocks"] else "skip",
                   rows=w["blocks"], seconds=round(tr["elapsed"], 1),
                   reversible=True, scope=item_uid,
                   detail=f"segments={len(tr['segments'])} blocks={w['blocks']}")
    except Exception:
        pass
    out["ok"] = bool(w["blocks"])
    _bg.release(con, lease, "ok" if out["ok"] else "skip",
                detail="blocks=%d" % w["blocks"],
                rows=w["blocks"], seconds=round(tr["elapsed"], 1))
    return out


STOP_LATIN = {
    "the", "a", "an", "of", "to", "is", "are", "and", "or", "in", "on", "for",
    "ok", "okay", "yes", "no", "lol", "gg", "wc", "up", "id", "app", "www",
    "com", "http", "https", "bilibili", "bv",
}


def comment_hotwords(con, item_uid: str, max_latin: int = 20,
                     max_zh: int = 8) -> dict:
    """从评论/弹幕抽热词 —— 观众怎么拼，就怎么教模型

    ★ 为什么这条路成立（实测依据）：中文 ASR 的同音错几乎全落在专有名词上
      （PotPlayer → "PodPlay"、mpc-be → "NPC、BE"），而这些词恰好是评论区里
      被反复写对的东西。观众是免费的标注员。

    三道闸（每一道都有实测理由）：
      ① 拉丁词出现 >= 2 次 —— 只出现一次的多是一次性拼写错误，
         而热词是【偏置】，喂错的词会把本来对的替换成错的，代价不对称。
      ② 中文词 df >= 3（在 keyword 表里存在）—— keyword 只收内容语料里的词，
         df=0 等价于「只在评论里出现过」，那是虚词或一次性词。
         实测只卡 df<100 时，「回复/就是/现在/没有」全部混进热词。
      ③ 中文词再叠 agenda._STOP 的泛词表 —— 超高频词不在 keyword 表里，
         单靠 df 拦不住。
    """
    import re
    from collections import Counter
    from bili_digest.quality import agenda as ag
    from bili_digest.schema.core_schema import _tokenizer

    texts = [r[0] for r in con.execute(
        "SELECT text FROM content_block WHERE item_uid=? "
        "AND kind IN ('comment','danmaku')", (item_uid,))]
    if not texts:
        return {"hot": "", "latin": [], "zh": [], "n_texts": 0}

    lat = Counter()
    for t in texts:
        for m in re.findall(r"[A-Za-z][A-Za-z0-9+#.-]{0,19}", t or ""):
            m = m.rstrip(".-").lower()
            if len(m) >= 2 and m not in STOP_LATIN:
                lat[m] += 1
    latin = [w for w, n in lat.most_common() if n >= 2][:max_latin]

    df = {r[0]: r[1] for r in con.execute("SELECT term, df FROM keyword")}
    generic = set(ag._STOP) | {w for w, n in df.items() if n > 100}
    zhc = Counter()
    for t in texts:
        for w in _tokenizer().lcut(t or ""):
            if 2 <= len(w) <= 6 and w not in generic:
                zhc[w] += 1
    zh = [w for w, n in zhc.most_common()
          if n >= 2 and 3 <= df.get(w, 0) <= 100][:max_zh]

    return {"hot": " ".join(latin + zh), "latin": latin, "zh": zh,
            "n_texts": len(texts)}


def term_recall(latin: list, text: str) -> dict:
    """评论里的拉丁专有名词在转写文本中的召回 —— 转写自检

    这不是「准确率」：召不回可能是模型听错，也可能是视频里根本没提这个词
    （评论在聊别的事）。所以它是【可疑提示】不是判决 —— 用来决定要不要人工看一眼。
    """
    low = (text or "").lower()
    hit = [w for w in latin if w in low]
    return {"hit": len(hit), "n": len(latin), "terms": hit,
            "miss": [w for w in latin if w not in low]}


def mark_empty(con, item_uid: str, model: str) -> None:
    """记下「这条转过、但没有语音」—— 否则下次队列还把它排在前面

    实测：9 条真实条目里 6 条（16~117 秒）转写产出 0~1 字。
    不记这一笔，队列每一轮都会把同一批空条目推上来，重复付下载 + 转写成本，
    而界面上只看到「转写没有产出任何语音段」这一行。
    记在 item.extras（不改表结构）：asr_empty_at / asr_empty_model。
    真想再试就 --force（--force 不查这个标记，skeleton 里也没把它当字幕）。
    """
    try:
        con.execute(
            "UPDATE item SET extras = json_set(COALESCE(extras,'{}'), "
            "'$.asr_empty_at', ?, '$.asr_empty_model', ?) WHERE uid=?",
            (now_sec(), model, item_uid))
        con.commit()
    except Exception:
        pass


def _cleanup(wav: Path, out: dict) -> None:
    """删中间产物 —— 音频只是中转，留着白占空间"""
    try:
        if wav.exists():
            wav.unlink()
            out["audio_removed"] = str(wav)
    except OSError:
        pass


def candidates(con, limit: int = 30, lo: int = 1, hi: int = 1800) -> list[dict]:
    """「有内容但没字幕」的条目，按时长升序 —— 也就是「转起来最便宜的先来」

    为什么按时长升序而不是价值排序：ASR 的成本与时长线性，
    而这条路的成败判据就是「单条要等多久」。先把便宜跑完，才知道要不要继续。
    """
    rows = con.execute("""
        SELECT i.uid, i.item_id, i.title, i.duration_sec, COUNT(b.id) n
        FROM item i JOIN content_block b ON b.item_uid = i.uid
        WHERE NOT EXISTS (SELECT 1 FROM content_block s WHERE s.item_uid = i.uid
                          AND s.kind IN ('subtitle','subtitle_seg')
                          AND json_extract(COALESCE(s.extras,'{}'),'$.producer') IS NOT 'asr')
          -- 试过但无语音的条目直接排除：实测 9 条里 6 条是这样，
          -- 不排除的话队列每轮都会把同一批空条目重新推上来。
          AND json_extract(COALESCE(i.extras,'{}'),'$.asr_empty_at') IS NULL
        GROUP BY i.uid
        HAVING n > 0 AND i.duration_sec BETWEEN ? AND ?
        ORDER BY i.duration_sec
        LIMIT ?""", (lo, hi, limit)).fetchall()
    return [{"uid": r[0], "item_id": r[1], "title": r[2],
             "duration_sec": r[3], "n_blocks": r[4]} for r in rows]
