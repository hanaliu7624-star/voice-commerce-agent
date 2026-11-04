"""云端 ASR / TTS 辅助：不依赖 LiveKit，供网页与其它入口复用。

异常约定：
- 转写失败 → 抛 SpeechTranscriptionError / SpeechTimeoutError，由 web 层转成 502/504
- 静音或无人声 → 返回 ""（不是异常），由上层走「没听清」分支
- 合成失败 → 抛 SpeechSynthesisError，由 web 层降级为纯文字（前端再用浏览器本地语音播报）
"""

from __future__ import annotations

import base64
import io
import os
import time
from typing import BinaryIO

import openai
from openai import OpenAI

from voice_commerce.config import (
    LLM_BASE_URL,
    STT_TIMEOUT_S,
    TTS_FALLBACK_MODELS,
    TTS_TIMEOUT_S,
    require_api_key,
)

STT_MODEL = os.getenv("STT_MODEL", "whisper-1")
TTS_MODEL = os.getenv("TTS_MODEL", "tts-1")
TTS_VOICE = os.getenv("TTS_VOICE", "alloy")
# 播报文本上限：过长会拖慢首字出声，也容易被网关判超时
TTS_MAX_CHARS = int(os.getenv("TTS_MAX_CHARS", "800"))
# TTS 整体不可用后的冷却时间：期间直接降级，避免每轮都白等三次失败
TTS_RETRY_COOLDOWN_S = float(os.getenv("TTS_RETRY_COOLDOWN_S", "60"))
_tts_disabled_until = 0.0


class SpeechError(RuntimeError):
    """语音链路异常基类。"""


class SpeechTranscriptionError(SpeechError):
    """ASR 调用失败（模型报错、音频格式不受支持等）。"""


class SpeechTimeoutError(SpeechError):
    """ASR / TTS 调用超时。"""


class SpeechSynthesisError(SpeechError):
    """全部 TTS 模型都不可用。"""


def _client(timeout: float) -> OpenAI:
    # max_retries=0：重试交给上层显式策略，避免 SDK 内部重试把等待时间叠成几十秒
    return OpenAI(
        api_key=require_api_key(),
        base_url=LLM_BASE_URL,
        timeout=timeout,
        max_retries=0,
    )


def transcribe_audio(
    data: bytes | BinaryIO,
    *,
    filename: str = "audio.webm",
    language: str = "zh",
) -> str:
    """把录音字节转成中文文字（OpenAI 兼容 audio/transcriptions）。

    静音或无人声时返回空串，**不要**用 str(result) 兜底——那会把空识别
    变成 "Transcription(text=''...)" 这样的脏 query 送进意图路由。
    """
    require_api_key()
    if isinstance(data, (bytes, bytearray)):
        file_obj: BinaryIO = io.BytesIO(bytes(data))
    else:
        file_obj = data
    try:
        result = _client(STT_TIMEOUT_S).audio.transcriptions.create(
            model=STT_MODEL,
            file=(filename, file_obj),
            language=language,
        )
    except openai.APITimeoutError as exc:
        raise SpeechTimeoutError(
            f"语音识别超时（>{STT_TIMEOUT_S:.0f}s），请重试或改用文字。"
        ) from exc
    except openai.APIError as exc:
        raise SpeechTranscriptionError(f"语音识别失败：{exc}") from exc

    text = getattr(result, "text", "") or ""
    return str(text).strip()


def _synthesize_once(model: str, text: str) -> bytes:
    response = _client(TTS_TIMEOUT_S).audio.speech.create(
        model=model,
        voice=TTS_VOICE,
        input=text,
        response_format="mp3",
    )
    return response.content


def synthesize_speech(text: str) -> tuple[bytes, str]:
    """把文字合成 mp3 字节。

    返回 (音频字节, 实际使用的模型)。主模型不可用时按 TTS_FALLBACK_MODELS
    依次重试；全部失败抛 SpeechSynthesisError，由调用方降级为文字 + 浏览器播报。
    全部失败后会进入冷却期（TTS_RETRY_COOLDOWN_S），期间直接降级不再重试。
    """
    global _tts_disabled_until

    require_api_key()
    remaining = _tts_disabled_until - time.monotonic()
    if remaining > 0:
        raise SpeechSynthesisError(
            f"语音合成近期不可用，已降级为文字（{int(remaining)}s 后重新尝试）"
        )

    cleaned = (text or "").strip()
    if not cleaned:
        cleaned = "暂无内容。"
    if len(cleaned) > TTS_MAX_CHARS:
        cleaned = cleaned[:TTS_MAX_CHARS] + "……"

    candidates = [TTS_MODEL, *[m for m in TTS_FALLBACK_MODELS if m != TTS_MODEL]]
    last_error: Exception | None = None
    for model in candidates:
        try:
            audio = _synthesize_once(model, cleaned)
            _tts_disabled_until = 0.0
            return audio, model
        except openai.APITimeoutError as exc:
            last_error = SpeechTimeoutError(f"语音合成超时（>{TTS_TIMEOUT_S:.0f}s）")
            last_error.__cause__ = exc
        except Exception as exc:  # noqa: BLE001 — 逐个模型回退，最后统一报错
            last_error = exc
    _tts_disabled_until = time.monotonic() + TTS_RETRY_COOLDOWN_S
    raise SpeechSynthesisError(
        f"语音合成不可用（已尝试 {', '.join(candidates)}）：{last_error}"
    )


def probe_tts_available(budget_s: float = 6.0) -> bool:
    """启动时探测 TTS 是否可用。

    网关不支持 audio/speech 时，单次请求可能要卡十几秒才返回 429。
    提前探测一次并置冷却，可以让第一轮对话就走降级路径，而不是让用户干等。
    """
    global _tts_disabled_until

    try:
        _client(budget_s).audio.speech.create(
            model=TTS_MODEL, voice=TTS_VOICE, input="你好", response_format="mp3"
        )
    except Exception:  # noqa: BLE001 — 探测失败即视为不可用
        _tts_disabled_until = time.monotonic() + TTS_RETRY_COOLDOWN_S
        return False
    _tts_disabled_until = 0.0
    return True


def audio_to_base64(audio: bytes) -> str:
    return base64.b64encode(audio).decode("ascii")


def synthesize_speech_base64(text: str) -> tuple[str, str]:
    """返回 (base64 音频, 实际使用的 TTS 模型)。"""
    audio, model = synthesize_speech(text)
    return audio_to_base64(audio), model
