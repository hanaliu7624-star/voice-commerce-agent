"""音频容器兜底的单测：确认 webm 不会再原样送到 ASR。"""

from __future__ import annotations

import io
import subprocess
import tempfile
import wave
from pathlib import Path

import pytest

from voice_commerce.audio import ensure_wav, ffmpeg_exe, sniff_container


def _wav_bytes(frames: int = 1600) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * frames)
    return buf.getvalue()


def test_sniff_containers() -> None:
    assert sniff_container(_wav_bytes()) == "wav"
    assert sniff_container(b"\x1a\x45\xdf\xa3" + b"\x00" * 20) == "webm"
    assert sniff_container(b"\x00\x00\x00\x20ftypM4A " + b"\x00" * 8) == "mp4"
    assert sniff_container(b"ID3\x03\x00" + b"\x00" * 8) == "mp3"
    assert sniff_container(b"just garbage bytes") == "unknown"


def test_wav_passes_through_untouched() -> None:
    data = _wav_bytes()
    out, name, note = ensure_wav(data, "recording.wav")
    assert out is data
    assert name == "recording.wav"
    assert "无需转换" in note


def test_unknown_container_without_ffmpeg_is_forwarded(monkeypatch: pytest.MonkeyPatch) -> None:
    """没有 ffmpeg 时不能抛错，否则整条语音链路会被一个转码问题堵死。"""
    monkeypatch.setattr("voice_commerce.audio.ffmpeg_exe", lambda: None)
    data = b"\x1a\x45\xdf\xa3" + b"\x00" * 20
    out, name, note = ensure_wav(data, "recording.webm")
    assert out is data
    assert "没有可用的 ffmpeg" in note


def test_webm_is_converted_to_wav() -> None:
    exe = ffmpeg_exe()
    if not exe:
        pytest.skip("本机没有 ffmpeg，跳过转码用例")

    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "in.webm"
        subprocess.run(
            [
                exe, "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "sine=frequency=300:duration=1",
                "-c:a", "libopus", "-b:a", "24k", str(src),
            ],
            check=True,
            capture_output=True,
        )
        webm = src.read_bytes()

    assert sniff_container(webm) == "webm"
    out, name, note = ensure_wav(webm, "recording.webm")
    assert name == "recording.wav"
    assert sniff_container(out) == "wav"
    assert "webm → wav" in note
    assert len(out) > 1000
