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
            "promptVersions": {"g1": "g1-ko-v7", "knowledge": "terra-b-claim-scope-v6"},
        }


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
