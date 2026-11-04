"""音频容器兜底：把浏览器可能产生的各种格式统一成 ASR 能吃的 WAV。

背景：Chrome/Edge 的 MediaRecorder 默认录 webm/opus，而部分 whisper 实现
（尤其是走中转网关的）没有 EBML 解析器，解不出时长字段就直接 500：
    "error getting audio duration: webm duration parsing requires full EBML parser"

前端已经会先转 WAV 再上传，但浏览器版本、缓存、解码能力都可能让这一步失效。
这里是第二道防线：服务端能转就转，转不了就原样转发（不让整条链路断掉）。
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile

logger = logging.getLogger("voice_commerce.audio")

# ASR 能直接处理的容器
_ASR_READY = {"wav", "mp3"}

# 转换目标：16kHz 单声道 PCM，whisper 最省事且体积可控
TARGET_RATE = 16000


def sniff_container(data: bytes) -> str:
    """按魔数判断容器类型，不信任文件名后缀。"""
    head = data[:12]
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    if head[:3] == b"ID3":
        return "mp3"
    if len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
        return "mp3"
    if head[:4] == b"\x1a\x45\xdf\xa3":  # EBML
        return "webm"
    if head[4:8] == b"ftyp":
        return "mp4"
    if head[:4] == b"OggS":
        return "ogg"
    if head[:4] == b"fLaC":
        return "flac"
    return "unknown"


def ffmpeg_exe() -> str | None:
    """优先用 imageio-ffmpeg 自带的静态 ffmpeg（无需系统安装），其次找 PATH。"""
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001 — 没装就退到系统 ffmpeg
        return shutil.which("ffmpeg")


def ensure_wav(data: bytes, filename: str = "audio.bin") -> tuple[bytes, str, str]:
    """返回 (音频字节, 文件名, 处理说明)。

    已经是 wav/mp3 就原样返回；其它容器尝试用 ffmpeg 转 16k 单声道 WAV。
    ffmpeg 不可用或转换失败时原样返回，由调用方继续走原有错误处理。
    """
    kind = sniff_container(data)
    if kind in _ASR_READY:
        return data, filename, f"无需转换（{kind}）"

    exe = ffmpeg_exe()
    if not exe:
        return data, filename, f"没有可用的 ffmpeg，{kind} 原样转发"

    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "in.bin")
        dst = os.path.join(tmp, "out.wav")
        with open(src, "wb") as fh:
            fh.write(data)
        cmd = [
            exe,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            src,
            "-ac",
            "1",
            "-ar",
            str(TARGET_RATE),
            "-f",
            "wav",
            dst,
        ]
        proc = subprocess.run(cmd, capture_output=True, timeout=60)
        if proc.returncode != 0 or not os.path.exists(dst):
            detail = proc.stderr.decode("utf-8", "ignore").strip()[:200]
            raise RuntimeError(f"ffmpeg 转码失败：{detail or proc.returncode}")
        with open(dst, "rb") as fh:
            out = fh.read()

    return out, "recording.wav", f"{kind} → wav（{len(data)} → {len(out)} 字节）"
