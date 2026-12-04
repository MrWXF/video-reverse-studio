"""ASR provider dispatch, audio token registry, public callback route, and adapters."""

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.main import app
from app.services import asr


@pytest.fixture(autouse=True)
def reset_settings():
    """Isolate cached settings per test (env monkeypatches take effect cleanly)."""
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _mock_http(monkeypatch, handler) -> list[httpx.Request]:
    """Route all asr-module httpx traffic through a MockTransport, recording requests."""
    seen: list[httpx.Request] = []
    real_client = httpx.Client

    def recording_handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(recording_handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(asr.httpx, "Client", factory)
    return seen


def _configure(monkeypatch, **overrides):
    """Override settings attributes on the cached instance for the current test."""
    settings = get_settings()
    for key, value in overrides.items():
        monkeypatch.setattr(settings, key, value)
    return settings


# ---------------------------------------------------------------- dispatch ----


def test_disabled_provider_returns_empty(tmp_path, monkeypatch):
    settings = _configure(monkeypatch, asr_provider="none")
    assert asr.transcribe(tmp_path / "audio.wav", settings) == []


def test_unknown_provider_returns_empty(tmp_path, monkeypatch):
    settings = _configure(monkeypatch, asr_provider="who-is-this")
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"RIFF")
    assert asr.transcribe(audio, settings) == []


# ------------------------------------------------------- OpenAI-compatible ----


def test_openai_segments_mapping_skips_empty_text(tmp_path, monkeypatch):
    settings = _configure(
        monkeypatch,
        asr_provider="openai-compatible",
        asr_api_key="sk-test",
        asr_base_url="http://api.test/v1",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/audio/transcriptions"
        return httpx.Response(
            200,
            json={
                "segments": [
                    {"start": 0.5, "end": 1.5, "text": "你好"},
                    {"start": 2.0, "end": 3.0, "text": "   "},
                ],
                "text": "不应使用整段回退",
            },
        )

    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"RIFF")
    seen = _mock_http(monkeypatch, handler)
    assert asr.transcribe(audio, settings) == [{"start": 0.5, "end": 1.5, "text": "你好"}]
    # multipart 上传里必须带模型名与 verbose_json
    body = seen[0].read()
    assert b"whisper-1" in body
    assert b"verbose_json" in body


def test_openai_whole_text_fallback(tmp_path, monkeypatch):
    settings = _configure(
        monkeypatch,
        asr_provider="openai-compatible",
        asr_api_key="sk-test",
        asr_base_url="http://api.test/v1",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"text": " 整段台词 "})

    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"RIFF")
    _mock_http(monkeypatch, handler)
    assert asr.transcribe(audio, settings) == [
        {"start": 0.0, "end": 0.0, "text": "整段台词"}
    ]


def test_openai_request_failure_degrades_to_empty(tmp_path, monkeypatch):
    settings = _configure(
        monkeypatch,
        asr_provider="openai-compatible",
        asr_api_key="sk-test",
        asr_base_url="http://api.test/v1",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"RIFF")
    _mock_http(monkeypatch, handler)
    assert asr.transcribe(audio, settings) == []


# ---------------------------------------------------------------- dashscope ----


def _dashscope_settings(monkeypatch, **overrides):
    settings = _configure(
        monkeypatch,
        asr_provider="dashscope",
        asr_api_key="sk-dash",
        asr_public_base_url="http://svc.test:9004",
    )
    for key, value in overrides.items():
        monkeypatch.setattr(settings, key, value)
    return settings


_RESULT_JSON = {
    "transcripts": [
        {
            "text": "你好世界",
            "sentences": [
                {"text": "你好", "begin_time": 0, "end_time": 1440},
                {"text": "", "begin_time": 1500, "end_time": 2000},
                {"text": "世界", "begin_time": 2000, "end_time": 3000},
            ],
        }
    ]
}


def test_dashscope_happy_path_maps_ms_timestamps(tmp_path, monkeypatch):
    monkeypatch.setattr(asr, "_DASHSCOPE_POLL_INTERVAL_S", 0.0)
    settings = _dashscope_settings(monkeypatch)
    polls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/services/audio/asr/transcription":
            # 提交体：默认模型应被替换为 filetrans 模型，音频走公网回调令牌
            body = request.read()
            assert b"qwen3-asr-flash-filetrans" in body
            assert b"http://svc.test:9004/asr-audio/" in body
            assert request.headers["X-DashScope-Async"] == "enable"
            return httpx.Response(
                200, json={"output": {"task_id": "t-1", "task_status": "PENDING"}}
            )
        if path == "/api/v1/tasks/t-1":
            polls["count"] += 1
            if polls["count"] == 1:
                return httpx.Response(200, json={"output": {"task_status": "RUNNING"}})
            return httpx.Response(
                200,
                json={
                    "output": {
                        "task_status": "SUCCEEDED",
                        "result": {"transcription_url": "http://result.test/r.json"},
                    }
                },
            )
        if path == "/r.json":
            return httpx.Response(200, json=_RESULT_JSON)
        raise AssertionError(f"unexpected request: {path}")

    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"RIFF-dashscope")
    _mock_http(monkeypatch, handler)
    # 毫秒换算成秒；空文本句被跳过
    assert asr.transcribe(audio, settings) == [
        {"start": 0.0, "end": 1.44, "text": "你好"},
        {"start": 2.0, "end": 3.0, "text": "世界"},
    ]


def test_dashscope_whole_text_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(asr, "_DASHSCOPE_POLL_INTERVAL_S", 0.0)
    settings = _dashscope_settings(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/services/audio/asr/transcription":
            return httpx.Response(
                200, json={"output": {"task_id": "t-2", "task_status": "PENDING"}}
            )
        if path == "/api/v1/tasks/t-2":
            return httpx.Response(
                200,
                json={
                    "output": {
                        "task_status": "SUCCEEDED",
                        "result": {"transcription_url": "http://result.test/e.json"},
                    }
                },
            )
        if path == "/e.json":
            return httpx.Response(
                200, json={"transcripts": [{"text": "整段台词", "sentences": []}]}
            )
        raise AssertionError(f"unexpected request: {path}")

    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"RIFF")
    _mock_http(monkeypatch, handler)
    assert asr.transcribe(audio, settings) == [
        {"start": 0.0, "end": 0.0, "text": "整段台词"}
    ]


def test_dashscope_task_failure_degrades_to_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(asr, "_DASHSCOPE_POLL_INTERVAL_S", 0.0)
    settings = _dashscope_settings(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/services/audio/asr/transcription":
            return httpx.Response(
                200, json={"output": {"task_id": "t-3", "task_status": "PENDING"}}
            )
        if path == "/api/v1/tasks/t-3":
            return httpx.Response(
                200,
                json={"output": {"task_status": "FAILED", "message": "bad audio"}},
            )
        raise AssertionError(f"unexpected request: {path}")

    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"RIFF")
    _mock_http(monkeypatch, handler)
    assert asr.transcribe(audio, settings) == []


def test_dashscope_requires_public_base_url(tmp_path, monkeypatch):
    settings = _dashscope_settings(monkeypatch, asr_public_base_url="")

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no http call expected")

    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"RIFF")
    _mock_http(monkeypatch, handler)
    assert asr.transcribe(audio, settings) == []


def test_dashscope_missing_api_key_skips(tmp_path, monkeypatch):
    settings = _dashscope_settings(monkeypatch, asr_api_key="", llm_api_key="")
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"RIFF")
    assert asr.transcribe(audio, settings) == []


# ------------------------------------------------- audio token registry ----


def test_audio_token_roundtrip_and_expiry(tmp_path):
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"RIFF")
    token = asr.register_audio_token(audio)
    assert asr.resolve_audio_token(token) == audio.resolve()
    # 已过期的令牌解析为 None
    stale = asr.register_audio_token(audio, ttl_s=-1.0)
    assert asr.resolve_audio_token(stale) is None
    # 未知令牌
    assert asr.resolve_audio_token("no-such-token") is None


# ------------------------------------------------- public callback route ----


def test_asr_audio_route_serves_registered_token(tmp_path):
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"RIFF-route")
    token = asr.register_audio_token(audio)
    client = TestClient(app)
    response = client.get(f"/asr-audio/{token}")
    assert response.status_code == 200
    assert response.content == b"RIFF-route"
    assert response.headers["content-type"].startswith("audio/")
    # 无效令牌 404，不泄露任何信息
    assert client.get("/asr-audio/bogus").status_code == 404


def test_asr_audio_route_bypasses_basic_auth(tmp_path, monkeypatch):
    """回调地址必须免 Basic 认证：阿里云拉取器不会带我们的应用凭据。"""
    monkeypatch.setenv("APP_PASSWORD", "secret")
    get_settings.cache_clear()
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"RIFF-auth")
    token = asr.register_audio_token(audio)
    client = TestClient(app)
    response = client.get(f"/asr-audio/{token}")  # 无 Authorization 头
    assert response.status_code == 200
    assert response.content == b"RIFF-auth"
