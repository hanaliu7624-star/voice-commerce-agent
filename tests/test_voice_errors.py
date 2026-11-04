"""语音入口异常路径的回归测试：不联网、不调模型，只验行为契约。

覆盖：
- 空录音 → 400
- 静音/无人声（ASR 返回空串）→ 400「没听清」，且不会把脏字符串送进路由
- ASR 失败 → 502
- ASR 超时 → 504
- 上传超限 → 413
- 会话不存在 → 404
- 正常语音 → 200，transcript 回填
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from voice_commerce import web as web_module
from voice_commerce.speech import SpeechTimeoutError, SpeechTranscriptionError
from voice_commerce.synth import generate


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    db_path = tmp_path / "ecommerce.db"
    generate(seed=42, db_path=db_path)
    monkeypatch.setattr("voice_commerce.db.DB_PATH", db_path)
    web_module._sessions.clear()
    return TestClient(web_module.app)


def _new_session(client: TestClient) -> str:
    res = client.post("/api/session", json={})
    assert res.status_code == 200, res.text
    return res.json()["session_id"]


def _voice(client: TestClient, session_id: str, data: bytes, name: str = "rec.webm", speak: bool = False):
    return client.post(
        "/api/voice",
        data={"session_id": session_id, "speak": str(speak).lower()},
        files={"audio": (name, data, "audio/webm")},
    )


def test_empty_audio_rejected(client: TestClient) -> None:
    sid = _new_session(client)
    res = _voice(client, sid, b"")
    assert res.status_code == 400
    assert "没有收到录音" in res.json()["detail"]


def test_silence_returns_not_heard(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(web_module, "transcribe_audio", lambda *a, **k: "")
    sid = _new_session(client)
    res = _voice(client, sid, b"\x00" * 4000)
    assert res.status_code == 400
    assert "没听清" in res.json()["detail"]


def test_transcription_error_maps_to_502(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a, **k):
        raise SpeechTranscriptionError("语音识别失败：invalid wav file")

    monkeypatch.setattr(web_module, "transcribe_audio", boom)
    sid = _new_session(client)
    res = _voice(client, sid, b"not-audio" * 100)
    assert res.status_code == 502
    assert "语音识别失败" in res.json()["detail"]


def test_transcription_timeout_maps_to_504(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    def slow(*a, **k):
        raise SpeechTimeoutError("语音识别超时（>30s），请重试或改用文字。")

    monkeypatch.setattr(web_module, "transcribe_audio", slow)
    sid = _new_session(client)
    res = _voice(client, sid, b"audio-bytes" * 100)
    assert res.status_code == 504
    assert "超时" in res.json()["detail"]


def test_oversized_audio_rejected(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(web_module, "MAX_AUDIO_BYTES", 1024)
    sid = _new_session(client)
    res = _voice(client, sid, b"x" * 2048)
    assert res.status_code == 413
    assert "录音太大" in res.json()["detail"]


def test_unknown_session_returns_404(client: TestClient) -> None:
    res = _voice(client, "no-such-session", b"\x00" * 4000)
    assert res.status_code == 404


def test_happy_path_returns_transcript(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(web_module, "transcribe_audio", lambda *a, **k: "我的最新订单在哪里")

    fake = SimpleNamespace(
        final_answer="订单 ORD10002 当前状态是 PENDING。",
        intent="order_tracking",
        action="TOOL",
        entities={"order_id": "ORD10002"},
        trace_id="trace-test",
        confidence=0.95,
    )
    monkeypatch.setattr(web_module.CommerceAgent, "ask", lambda self, q: fake)

    sid = _new_session(client)
    res = _voice(client, sid, b"\x00" * 4000)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["transcript"] == "我的最新订单在哪里"
    assert body["intent"] == "order_tracking"
    # speak=false 时不应触发 TTS，也不该误标降级
    assert body["audio_base64"] is None
    assert body["tts_degraded"] is False
