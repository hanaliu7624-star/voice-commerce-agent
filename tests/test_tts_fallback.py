"""播报回退链：云端 TTS → 免费 edge-tts → 浏览器本地语音。

这些用例全部离线：把两条合成路径都替换成桩，只验证选择逻辑与报错聚合。
"""

from __future__ import annotations

import time

import pytest

from voice_commerce import speech


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch):
    monkeypatch.setattr(speech, "_cloud_disabled_until", 0.0)
    monkeypatch.setattr(speech, "TTS_PROVIDER_ORDER", ["cloud", "edge"])
    yield


def test_cloud_first_when_available(monkeypatch):
    monkeypatch.setattr(speech, "_synthesize_cloud", lambda text: (b"cloud-mp3", "tts-1"))
    monkeypatch.setattr(
        speech, "_synthesize_edge", lambda text: pytest.fail("云端可用时不应调用免费方案")
    )

    audio, label = speech.synthesize_speech("订单已发货")

    assert audio == b"cloud-mp3"
    assert label == "tts-1"


def test_falls_back_to_edge_when_cloud_fails(monkeypatch):
    def boom(text):
        raise speech.SpeechSynthesisError("no available channel")

    monkeypatch.setattr(speech, "_synthesize_cloud", boom)
    monkeypatch.setattr(speech, "_synthesize_edge", lambda text: b"edge-mp3")

    audio, label = speech.synthesize_speech("订单已发货")

    assert audio == b"edge-mp3"
    assert label.startswith("edge-tts:")


def test_cooldown_skips_cloud(monkeypatch):
    monkeypatch.setattr(speech, "_cloud_disabled_until", time.monotonic() + 300)
    monkeypatch.setattr(
        speech, "_synthesize_cloud", lambda text: pytest.fail("冷却期内不应再试云端")
    )
    monkeypatch.setattr(speech, "_synthesize_edge", lambda text: b"edge-mp3")

    audio, label = speech.synthesize_speech("订单已发货")

    assert audio == b"edge-mp3"
    assert "+" not in label


def test_raises_with_both_reasons_when_everything_fails(monkeypatch):
    def cloud_boom(text):
        raise speech.SpeechSynthesisError("429 无可用渠道")

    def edge_boom(text):
        raise speech.SpeechSynthesisError("网络不可达")

    monkeypatch.setattr(speech, "_synthesize_cloud", cloud_boom)
    monkeypatch.setattr(speech, "_synthesize_edge", edge_boom)

    with pytest.raises(speech.SpeechSynthesisError) as excinfo:
        speech.synthesize_speech("订单已发货")

    message = str(excinfo.value)
    assert "cloud" in message and "edge" in message
    assert "429" in message and "网络不可达" in message


def test_edge_only_mode_never_touches_cloud(monkeypatch):
    monkeypatch.setattr(speech, "TTS_PROVIDER_ORDER", ["edge"])
    monkeypatch.setattr(
        speech, "_synthesize_cloud", lambda text: pytest.fail("配置为 edge 时不应调用云端")
    )
    monkeypatch.setattr(speech, "_synthesize_edge", lambda text: b"edge-mp3")

    audio, label = speech.synthesize_speech("订单已发货")

    assert audio == b"edge-mp3"
    assert label.startswith("edge-tts:")


def test_text_is_truncated_before_synthesis(monkeypatch):
    seen: list[str] = []

    def capture(text):
        seen.append(text)
        return b"mp3"

    monkeypatch.setattr(speech, "_synthesize_cloud", lambda text: (capture(text), "tts-1"))
    monkeypatch.setattr(speech, "TTS_MAX_CHARS", 10)

    speech.synthesize_speech("一" * 50)

    assert len(seen[0]) == 12  # 10 个正文 + 省略号 2 字
    assert seen[0].endswith("……")
