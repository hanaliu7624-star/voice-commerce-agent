"""云端 ASR / TTS 辅助：不依赖 LiveKit，供网页与其它入口复用。

异常约定：
- 转写失败 → 抛 SpeechTranscriptionError / SpeechTimeoutError，由 web 层转成 502/504
- 静音或无人声 → 返回 ""（不是异常），由上层走「没听清」分支
- 合成失败 → 抛 SpeechSynthesisError，由 web 层降级为纯文字（前端再用浏览器本地语音播报）
"""

from __future__ import annotations

import asyncio
import base64
import io
import os
import time
from concurrent.futures import ThreadPoolExecutor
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
_cloud_disabled_until = 0.0

# 播报供应方顺序：
#   cloud = OpenAI 兼容 /audio/speech（需要网关有可用渠道）
#   edge  = 微软 Edge 在线语音，免费、无需 Key，作为云端无渠道时的第二层兜底
TTS_PROVIDER_ORDER = [
    p.strip().lower()
    for p in os.getenv("TTS_PROVIDER_ORDER", "cloud,edge").split(",")
    if p.strip()
]
TTS_EDGE_VOICE = os.getenv("TTS_EDGE_VOICE", "zh-CN-XiaoxiaoNeural")
TTS_EDGE_TIMEOUT_S = float(os.getenv("TTS_EDGE_TIMEOUT_S", "15"))
# 云端回退链的总预算：网关无渠道时每个模型可能卡满超时，
# 不设总预算的话「3 个模型 × 8s」会让首轮播报等二十多秒，不如早点落到免费方案
TTS_CLOUD_BUDGET_S = float(os.getenv("TTS_CLOUD_BUDGET_S", "8"))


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


def _synthesize_once(model: str, text: str, timeout: float | None = None) -> bytes:
    response = _client(timeout if timeout is not None else TTS_TIMEOUT_S).audio.speech.create(
        model=model,
        voice=TTS_VOICE,
        input=text,
        response_format="mp3",
    )
    return response.content


def _run_coroutine(coro, timeout_s: float):
    """在同步上下文里跑协程并带超时。

    FastAPI 的 async 端点里已经有事件循环，不能再用 asyncio.run；
    这种情况丢到独立线程里跑，保证同步/异步两种调用点都能用。
    """
    def _runner():
        return asyncio.run(asyncio.wait_for(coro, timeout=timeout_s))

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return _runner()
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(_runner).result()


def _synthesize_edge(text: str) -> bytes:
    """用 edge-tts（微软 Edge 在线语音）合成 mp3 字节。

    免费、不需要 API Key，音色由 TTS_EDGE_VOICE 指定（默认晓晓）。
    edge-tts 是可选依赖，按需导入：未安装时不影响云端 TTS 路径。
    """
    try:
        import edge_tts  # noqa: PLC0415 — 可选依赖，延迟导入
    except ImportError as exc:
        raise SpeechSynthesisError("未安装 edge-tts，无法使用免费语音兜底") from exc

    async def _collect() -> bytes:
        communicate = edge_tts.Communicate(text, TTS_EDGE_VOICE)
        chunks: list[bytes] = []
        async for chunk in communicate.stream():
            if chunk.get("type") == "audio":
                chunks.append(chunk["data"])
        return b"".join(chunks)

    try:
        audio = _run_coroutine(_collect(), TTS_EDGE_TIMEOUT_S)
    except TimeoutError as exc:  # asyncio.TimeoutError 在 3.11+ 就是内建 TimeoutError
        raise SpeechTimeoutError(f"免费语音合成超时（>{TTS_EDGE_TIMEOUT_S:.0f}s）") from exc
    except Exception as exc:  # noqa: BLE001 — 网络/服务端错误统一暴露给上层
        raise SpeechSynthesisError(f"免费语音合成失败：{exc}") from exc
    if not audio:
        raise SpeechSynthesisError("免费语音合成为空")
    return audio


def _synthesize_cloud(text: str) -> tuple[bytes, str]:
    """云端 TTS：主模型 → TTS_FALLBACK_MODELS，整条链共享总预算，全挂后进入冷却期。"""
    global _cloud_disabled_until

    require_api_key()
    candidates = [TTS_MODEL, *[m for m in TTS_FALLBACK_MODELS if m != TTS_MODEL]]
    deadline = time.monotonic() + TTS_CLOUD_BUDGET_S
    last_error: Exception | None = None
    for model in candidates:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            last_error = SpeechTimeoutError(
                f"云端播报总预算 {TTS_CLOUD_BUDGET_S:.0f}s 已用尽"
            )
            break
        try:
            audio = _synthesize_once(model, text, timeout=min(TTS_TIMEOUT_S, remaining))
            return audio, model
        except openai.APITimeoutError as exc:
            last_error = SpeechTimeoutError(f"语音合成超时（>{TTS_TIMEOUT_S:.0f}s）")
            last_error.__cause__ = exc
        except Exception as exc:  # noqa: BLE001 — 逐个模型回退，最后统一报错
            last_error = exc
    _cloud_disabled_until = time.monotonic() + TTS_RETRY_COOLDOWN_S
    raise SpeechSynthesisError(f"已尝试 {', '.join(candidates)}：{last_error}")


def synthesize_speech(text: str) -> tuple[bytes, str]:
    """把文字合成 mp3 字节，返回 (音频字节, 实际使用的方案)。

    方案标识形如 `tts-1`（云端）或 `edge-tts:zh-CN-XiaoxiaoNeural`（免费）。
    按 TTS_PROVIDER_ORDER 依次尝试，云端失败会进入冷却期，冷却期内直接走下一层；
    只有全部方案都失败才抛 SpeechSynthesisError，由调用方降级为文字 + 浏览器播报。
    """
    global _cloud_disabled_until

    cleaned = (text or "").strip() or "暂无内容。"
    if len(cleaned) > TTS_MAX_CHARS:
        cleaned = cleaned[:TTS_MAX_CHARS] + "……"

    providers = TTS_PROVIDER_ORDER or ["cloud", "edge"]
    errors: list[str] = []
    for provider in providers:
        if provider == "cloud":
            remaining = _cloud_disabled_until - time.monotonic()
            if remaining > 0:
                errors.append(f"cloud 冷却中（{int(remaining)}s）")
                continue
            try:
                audio, model = _synthesize_cloud(cleaned)
                _cloud_disabled_until = 0.0
                return audio, model
            except Exception as exc:  # noqa: BLE001 — 交给下一层方案
                errors.append(f"cloud: {exc}")
        elif provider == "edge":
            try:
                return _synthesize_edge(cleaned), f"edge-tts:{TTS_EDGE_VOICE}"
            except Exception as exc:  # noqa: BLE001 — 交给下一层方案
                errors.append(f"edge: {exc}")

    raise SpeechSynthesisError("语音合成不可用（" + "；".join(errors) + "）")


def probe_tts_available(budget_s: float = 6.0) -> str:
    """启动时探测播报方案，返回可用标识（如 `tts-1` / `edge-tts:zh-CN-XiaoxiaoNeural`）。

    网关不支持 audio/speech 时，单次请求可能要卡十几秒才返回 429。
    提前探测一次并置冷却，可以让第一轮对话直接走免费方案，而不是让用户干等。
    全都不可用返回空串。
    """
    global _cloud_disabled_until

    # 先悲观锁住云端：探测本身要花几秒，这段时间进来的请求应直接走免费方案，
    # 而不是排在一个还不知道能不能用的路径后面干等。探测成功立刻解锁。
    _cloud_disabled_until = time.monotonic() + 3600

    try:
        _client(budget_s).audio.speech.create(
            model=TTS_MODEL, voice=TTS_VOICE, input="你好", response_format="mp3"
        )
        _cloud_disabled_until = 0.0
        return TTS_MODEL
    except Exception:  # noqa: BLE001 — 探测失败即视为云端不可用
        _cloud_disabled_until = time.monotonic() + TTS_RETRY_COOLDOWN_S

    try:
        _synthesize_edge("你好")
        return f"edge-tts:{TTS_EDGE_VOICE}"
    except Exception:  # noqa: BLE001 — 免费方案也不可用，交给浏览器
        return ""


def audio_to_base64(audio: bytes) -> str:
    return base64.b64encode(audio).decode("ascii")


def synthesize_speech_base64(text: str) -> tuple[str, str]:
    """返回 (base64 音频, 实际使用的 TTS 模型)。"""
    audio, model = synthesize_speech(text)
    return audio_to_base64(audio), model
