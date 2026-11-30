"""Admin Ops summary service unit checks (no live chatbot)."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.core.config import Settings
from app.services.admin_ops_service import AdminOpsService


@pytest.mark.anyio
async def test_chatbot_reports_unconfigured_without_base_url(tmp_path: Path):
    settings = Settings(
        admin_enabled=True,
        admin_lip_eval_dir=tmp_path,
        chatbot_base_url=None,
    )
    service = AdminOpsService(MagicMock(), settings)
    result = await service.chatbot()
    assert result.configured is False
    assert result.error


@pytest.mark.anyio
async def test_chatbot_exposes_only_allowed_probe_metadata(monkeypatch):
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"ok": True})
        assert request.url.path == "/readyz"
        return httpx.Response(
            503,
            json={
                "ok": False,
                "graph": False,
                "redis": True,
                "catalog": False,
                "llmConfigured": False,
                "llmModel": "gpt-model",
                "promptVersions": {"g1": "g1-ko-v7", "knowledge": "contains a question"},
                "question": "private content",
            },
        )

    client_class = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: client_class(transport=httpx.MockTransport(respond), **kw),
    )
    service = AdminOpsService(
        MagicMock(),
        Settings(
            chatbot_base_url="http://chatbot:8000",
            chatbot_ops_token=None,
            admin_langfuse_project_url="https://cloud.langfuse.com/project/example",
        ),
    )
    result = (await service.chatbot()).model_dump(by_alias=True)
    assert result["healthz"] == {"ok": True, "status": 200}
    assert result["readyz"] == {"ok": False, "status": 503}
    assert result["dependencies"] == {"redis": True, "catalog": False, "llmConfigured": False}
    assert result["runtime"] == {"llmModel": "gpt-model", "promptVersions": {"g1": "g1-ko-v7"}}
    assert result["langfuseProjectUrl"] == "https://cloud.langfuse.com/project/example"
    assert "graph" not in str(result)
    assert "private content" not in str(result)


@pytest.mark.anyio
async def test_chatbot_rejects_urls_containing_credentials_or_query():
    service = AdminOpsService(
        MagicMock(),
        Settings(
            chatbot_base_url="http://secret@chatbot:8000",
            admin_langfuse_project_url="https://cloud.langfuse.com/project/example?token=private",
        ),
    )
    result = await service.chatbot()
    assert not result.configured
    assert result.base_url is None
    assert result.langfuse_project_url is None


@pytest.mark.anyio
async def test_chatbot_probes_reject_non_json_gateway_responses(monkeypatch):
    client_class = httpx.AsyncClient
    transport = httpx.MockTransport(lambda _: httpx.Response(200, text="private proxy body"))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client_class(transport=transport, **kw))
    service = AdminOpsService(
        MagicMock(), Settings(chatbot_base_url="http://chatbot:8000", chatbot_ops_token=None)
    )
    result = await service.chatbot()
    assert result.healthz and not result.healthz.ok
    assert result.readyz and not result.readyz.ok
    assert result.runtime is None


@pytest.mark.anyio
@pytest.mark.parametrize("available", [True, False])
async def test_chatbot_traffic_uses_the_private_server_endpoint(monkeypatch, available):
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/internal/chat-ops/traffic":
            assert "X-Chatbot-Ops-Token" not in request.headers
            return httpx.Response(200, json={"ok": True})
        assert request.headers["X-Chatbot-Ops-Token"] == "test-ops-token"
        if not available:
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={
                "windowHours": 24,
                "regular": {"requests": 5, "serverErrors": 0, "averageLatencyMs": 10.0},
                "smoke": {"requests": 3, "serverErrors": 1, "averageLatencyMs": 20.0},
            },
        )

    client_class = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: client_class(transport=httpx.MockTransport(respond), **kw),
    )
    service = AdminOpsService(
        MagicMock(),
        Settings(chatbot_base_url="http://chatbot:8000", chatbot_ops_token="test-ops-token"),
    )
    result = await service.chatbot()
    assert result.readyz and result.readyz.ok
    assert result.traffic_status == ("ready" if available else "unavailable")
    if available:
        assert result.traffic and result.traffic.smoke.server_errors == 1
    else:
        assert result.traffic is None
    assert "test-ops-token" not in result.model_dump_json()


@pytest.mark.anyio
async def test_system_reports_lip_dir_and_admin_flag(tmp_path: Path):
    settings = Settings(
        env="local",
        admin_enabled=True,
        admin_lip_eval_dir=tmp_path,
        cors_origins=["http://127.0.0.1:5173"],
    )
    session = AsyncMock()
    session.execute = AsyncMock(return_value=MagicMock(scalar=MagicMock(return_value="0036")))
    service = AdminOpsService(session, settings)
    result = await service.system()
    assert result["adminEnabled"] is True
    assert result["alembicHead"] == "0036"
    assert result["lipEvalDirExists"] is True
    assert result["corsOriginCount"] == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("code", "payload", "state"),
    [
        (200, None, "unconfigured"),
        (503, {}, "unavailable"),
        (200, {"calls": 3, "costUsd": None, "tokens": 10}, "ready"),
        (200, {"calls": -1}, "unavailable"),
    ],
)
async def test_model_usage_preserves_availability(monkeypatch, code, payload, state):
    def respond(request):
        assert request.url.path == "/internal/chat-ops/model-usage"
        assert request.headers["X-Chatbot-Ops-Token"] == "test-ops-token"
        if payload is None:
            return httpx.Response(code, content="null")
        return httpx.Response(code, json=payload)

    client_class = httpx.AsyncClient
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client_class(transport=transport, **kw))
    settings = Settings(chatbot_base_url="http://chatbot", chatbot_ops_token="test-ops-token")
    result = await AdminOpsService(MagicMock(), settings).model_usage()
    assert result.status == state
    assert bool(result.usage) == (state == "ready")
