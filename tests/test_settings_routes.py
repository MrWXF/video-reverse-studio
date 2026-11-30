"""/api/settings/model：配置状态查询与接入指引（不泄露密钥）。"""

import pytest
from fastapi.testclient import TestClient

from app import security
from app.api import routes as routes_module
from app.config import Settings, get_settings
from app.main import app


@pytest.fixture
def settings_client(tmp_path, monkeypatch):
    monkeypatch.delenv("APP_PASSWORD", raising=False)
    get_settings.cache_clear()
    settings = Settings(
        data_dir=tmp_path,
        app_password="",
        llm_provider="mock",
        llm_api_key="",
    )
    # 路由模块内通过 `from ..config import get_settings` 引用，需打在模块属性上
    monkeypatch.setattr(routes_module, "get_settings", lambda: settings)
    monkeypatch.setattr(security, "get_settings", lambda: settings)
    yield TestClient(app), settings
    get_settings.cache_clear()


def test_settings_report_mock_mode(settings_client):
    client, _ = settings_client

    response = client.get("/api/settings/model")

    assert response.status_code == 200
    data = response.json()
    assert data["analysis_mode"] == "mock"
    assert data["llm"]["enabled"] is False
    assert data["llm"]["api_key_set"] is False
    assert data["llm"]["provider"] == "mock"
    assert data["asr"]["enabled"] is False
    assert data["video_generation"]["mode"] == "mock"


def test_settings_expose_setup_guidance(settings_client):
    client, _ = settings_client

    data = client.get("/api/settings/model").json()

    steps = data["setup"]["steps"]
    assert steps, "应至少提供一组接入指引"
    goals = [step["goal"] for step in steps]
    assert any("文本" in goal or "真实" in goal for goal in goals)
    var_names = [var["name"] for step in steps for var in step["vars"]]
    for expected in ("LLM_PROVIDER", "LLM_API_KEY", "LLM_MODEL", "VISION_MODEL"):
        assert expected in var_names
    assert ".env" in data["setup"]["env_file"]


def test_settings_reflect_live_configuration(settings_client, monkeypatch, tmp_path):
    client, _ = settings_client
    live = Settings(
        data_dir=tmp_path,
        app_password="",
        llm_provider="openai",
        llm_api_key="sk-test-secret-value",
        llm_base_url="https://api.example.com/v1",
        llm_model="gpt-4o-mini",
        vision_model="gpt-4o",
        asr_provider="openai",
        asr_api_key="sk-asr-secret",
    )
    monkeypatch.setattr(routes_module, "get_settings", lambda: live)

    data = client.get("/api/settings/model").json()

    assert data["analysis_mode"] == "live"
    assert data["llm"]["enabled"] is True
    assert data["llm"]["base_url_set"] is True
    assert data["llm"]["vision_model"] == "gpt-4o"
    assert data["asr"]["enabled"] is True


def test_settings_never_leak_secret_values(settings_client, monkeypatch, tmp_path):
    client, _ = settings_client
    secret = "sk-super-secret-never-leak"
    live = Settings(
        data_dir=tmp_path,
        app_password="",
        llm_provider="openai",
        llm_api_key=secret,
        asr_api_key=secret,
        video_api_key=secret,
    )
    monkeypatch.setattr(routes_module, "get_settings", lambda: live)

    text = client.get("/api/settings/model").text

    assert secret not in text
