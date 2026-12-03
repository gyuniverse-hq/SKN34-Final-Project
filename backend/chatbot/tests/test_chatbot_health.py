from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from app.clients.llm_client import LlmClient
from app.core.config import Settings
from app.main import create_app
from app.services import chat_observability, chatbot_health_service


@pytest.mark.parametrize(
    "redis,catalog,status", [(True, True, 200), (None, True, 200), (True, False, 503)]
)
def test_health_and_readiness_without_langfuse(monkeypatch, redis, catalog, status):
    monkeypatch.setattr(chatbot_health_service, "get_settings", lambda: Settings(_env_file=None))
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)
    monkeypatch.setattr(chatbot_health_service, "ping_redis", AsyncMock(return_value=redis))
    monkeypatch.setattr(
        chatbot_health_service,
        "get_catalog_client",
        lambda: Mock(ping=AsyncMock(return_value=catalog)),
    )
    monkeypatch.setattr(
        chatbot_health_service,
        "get_llm_client",
        lambda: LlmClient("https://example.test", None, "test-model", 1),
    )
    with TestClient(create_app()) as client:
        assert client.get("/healthz").json() == {"ok": True}
        ready = client.get("/readyz")
        assert ready.status_code == status
        assert ready.json() == {
            "ok": status == 200,
            "redis": redis,
            "catalog": catalog,
            "llmConfigured": False,
            "llmModel": "test-model",
            "promptVersions": {"g1": "g1-ko-v7", "knowledge": "terra-b-claim-scope-v7"},
        }


@pytest.mark.parametrize(
    "missing", [None, "model", "pricing", "knowledge-key", "knowledge-pricing", "embedding-pricing"]
)
def test_unified_readiness_rejects_missing_settings_without_provider_calls(monkeypatch, missing):
    rates = {"input": "1", "cached_input": "0.1", "cache_write": "1.25", "output": "5"}
    cfg = Settings(
        _env_file=None,
        unified_consultation_enabled=True,
        unified_pricing_model="fixture",
        unified_model_rates_usd_per_million=rates,
        g5_enabled=True,
        g5_openai_api_key="fixture-key",
        g5_internal_token="fixture-token",
        unified_knowledge_pricing_model="gpt-6.1-terra",
        unified_knowledge_rates_usd_per_million=rates,
        unified_embedding_pricing_model="text-embedding-3-large",
        unified_embedding_rates_usd_per_million=rates,
    )
    if missing == "pricing":
        cfg.unified_pricing_model = "other"
    elif missing == "knowledge-key":
        cfg.g5_openai_api_key = None
    elif missing == "knowledge-pricing":
        cfg.unified_knowledge_rates_usd_per_million = {}
    elif missing == "embedding-pricing":
        cfg.unified_embedding_pricing_model = "wrong"
    monkeypatch.setattr(chatbot_health_service, "get_settings", lambda: cfg)
    monkeypatch.setattr(
        chatbot_health_service,
        "get_llm_client",
        lambda: LlmClient(
            "https://provider.test",
            None if missing == "model" else "fixture",
            "fixture",
            1,
        ),
    )
    monkeypatch.setattr(chatbot_health_service, "ping_redis", AsyncMock(return_value=True))
    monkeypatch.setattr(
        chatbot_health_service,
        "get_catalog_client",
        lambda: Mock(ping=AsyncMock(return_value=True)),
    )
    with TestClient(create_app()) as client:
        assert client.get("/healthz").status_code == 200
        result = client.get("/readyz")
    assert result.status_code == (200 if missing is None else 503)
    assert result.json()["ok"] == (missing is None)
    assert "fixture-key" not in result.text and "fixture-token" not in result.text


def test_unconfigured_tracing_does_not_initialize_an_exporter(monkeypatch):
    from app.clients import langfuse_client

    settings = Settings(_env_file=None, langfuse_public_key=None, langfuse_secret_key=None)
    monkeypatch.setattr(langfuse_client, "get_settings", lambda: settings)
    sdk = Mock(side_effect=AssertionError("SDK must not be initialized"))
    monkeypatch.setattr(langfuse_client, "Langfuse", sdk)
    langfuse_client.get_langfuse_chat_tracer.cache_clear()
    try:
        with chat_observability.trace_chat_request() as span:
            assert span is None
        sdk.assert_not_called()
    finally:
        langfuse_client.get_langfuse_chat_tracer.cache_clear()
