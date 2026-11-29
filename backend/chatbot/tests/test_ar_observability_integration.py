"""Preserve AR transport and acknowledgement contracts alongside PR #310 tracing."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from langfuse import Langfuse
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.clients.langfuse_client import LangfuseChatTracer
from app.clients.llm_client import LlmClient
from app.core.config import get_settings
from app.core.ratelimit import MemoryRateLimiter, get_rate_limiter
from app.repositories.ar_command_repository import MemoryArRequestRepository
from app.services import chat_observability
from app.services.chat_service import ChatService, get_chat_service
from tests.test_ar_control import request
from tests.test_chat import GUEST


@pytest.fixture(params=["off", "on", "broken_start", "broken_finish"])
def observations(request, monkeypatch):
    exporter = InMemorySpanExporter()
    sdk = None
    if request.param == "off":
        tracer = None
    elif request.param == "on":
        sdk = Langfuse(
            public_key=f"pk-lf-test-ar-{uuid4()}",
            secret_key="sk-lf-test-ar-integration",
            tracer_provider=TracerProvider(),
            span_exporter=exporter,
        )
        tracer = LangfuseChatTracer(sdk)
    else:
        fake = Mock()
        if request.param == "broken_start":
            fake.start_observation.side_effect = RuntimeError("synthetic SDK failure")
        else:
            span = fake.start_observation.return_value
            span.trace_id, span.id = "1" * 32, "2" * 16
            span.update.side_effect = RuntimeError("synthetic export failure")
            span.end.side_effect = RuntimeError("synthetic end failure")
        tracer = LangfuseChatTracer(fake)
    monkeypatch.setattr(chat_observability, "get_langfuse_chat_tracer", lambda: tracer)
    try:
        yield request.param, exporter, sdk
    finally:
        if sdk:
            sdk.shutdown()


def test_ar_http_proposal_dedupe_and_async_ack_survive_tracing(client, monkeypatch, observations):
    monkeypatch.setattr(get_settings(), "env", "local")
    monkeypatch.setattr(get_settings(), "g8_enabled", True)
    payloads = []
    transport_client = httpx.AsyncClient

    def respond(req):
        payloads.append(json.loads(req.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "tool_calls": [
                                {
                                    "function": {
                                        "name": "ar_control",
                                        "arguments": json.dumps(
                                            {
                                                "choice": "adjust_intensity/lip/down",
                                                "intensityInstruction": "립 조금 연하게",
                                            }
                                        ),
                                    }
                                }
                            ]
                        }
                    }
                ],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2},
            },
        )

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: transport_client(transport=httpx.MockTransport(respond), **kw),
    )
    llm = LlmClient("https://example.test/v1", "synthetic-key", "gpt-6-luna", 1)
    service = ChatService(None, llm, requests=MemoryArRequestRepository())
    responses = []
    answer = service.answer

    async def capture(*args, **kwargs):
        response = await answer(*args, **kwargs)
        responses.append(response)
        return response

    service.answer = capture
    client.app.dependency_overrides[get_chat_service] = lambda: service
    client.app.dependency_overrides[get_rate_limiter] = lambda: MemoryRateLimiter(100)
    ar_request = request("립 조금 연하게", "lip")
    ar_request.ar_context.session_id = uuid4()
    body = ar_request.model_dump(mode="json", by_alias=True)
    first = client.post("/api/chat", headers=GUEST, json=body)
    assert first.status_code == 200
    assert client.post("/api/chat", headers=GUEST, json=body).json() == first.json()
    result = first.json()["arResult"]
    assert result["status"] == "proposed"
    # Supervisor diagnostics are internal and excluded from the HTTP response schema.
    assert responses[0].supervisor.result.application == "awaiting_app_ack"
    assert len(payloads) == 1
    assert payloads[0]["reasoning_effort"] == "none"
    assert payloads[0]["tools"][0]["function"]["name"] == "ar_control"
    ack = service.acknowledge_ar
    service.acknowledge_ar = AsyncMock(wraps=ack)
    confirmed = client.post(
        "/api/chat/acks",
        headers=GUEST,
        json={
            "requestId": body["requestId"],
            "commandId": result["actionProposal"]["commandId"],
            "sessionId": body["arContext"]["sessionId"],
            "status": "UNKNOWN",
            "actualStateVersion": body["arContext"]["stateVersion"],
        },
    )
    assert confirmed.status_code == 200 and confirmed.json() == {"received": True}
    service.acknowledge_ar.assert_awaited_once()
    mode, exporter, sdk = observations
    if mode == "on":
        sdk.flush()
        spans = exporter.get_finished_spans()
        # PR #310 wraps /chat; the AR chooser remains outside generation instrumentation.
        assert [span.name for span in spans] == ["chat.request", "chat.request"]
        assert all(not span.events for span in spans)
        assert all("synthetic-key" not in str(span.attributes) for span in spans)


def test_general_tools_and_feedback_preserve_usage_and_payloads(monkeypatch, observations):
    payloads = []
    transport_client = httpx.AsyncClient

    def respond(req):
        payloads.append(json.loads(req.content))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "private-answer"}}],
                "usage": {"prompt_tokens": 4, "completion_tokens": 2, "raw": "private-usage"},
            },
        )

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: transport_client(transport=httpx.MockTransport(respond), **kw),
    )
    llm = LlmClient("https://example.test/v1", "private-key", "gpt-6-luna", 1)
    messages = [{"role": "user", "content": "private-question"}]

    async def exercise():
        with chat_observability.trace_chat_request():
            assert await llm.complete(messages) == "private-answer"
            value, _ = await llm.complete_with_tools(messages, [{"type": "function"}])
            assert value["choices"][0]["message"]["content"] == "private-answer"
        # /ar-control/reply has no root trace; preserve the AR feedback option without adding one.
        assert await llm.complete(messages, ar_feedback=True) == "private-answer"

    asyncio.run(exercise())
    assert llm.model == "gpt-6-luna"
    assert "reasoning_effort" not in payloads[0]
    assert payloads[1]["store"] is False and payloads[1]["parallel_tool_calls"] is False
    assert payloads[2]["reasoning_effort"] == "none"
    assert all("observation" not in payload for payload in payloads)
    mode, exporter, sdk = observations
    if mode == "on":
        sdk.flush()
        spans = exporter.get_finished_spans()
        assert sorted(span.name for span in spans) == ["chat.request", "llm.complete", "llm.tools"]
        generations = [span for span in spans if span.name.startswith("llm.")]
        for span in generations:
            assert '"input": 4' in str(span.attributes)
            assert '"output": 2' in str(span.attributes)
            assert "gpt-6-luna" in str(span.attributes)
        assert all(not span.events and "private" not in str(span.attributes) for span in spans)


def test_ar_reply_and_voice_routes_remain_registered(client):
    paths = set(client.app.openapi()["paths"])
    assert {"/api/chat", "/api/chat/acks", "/api/chat/ar-control/reply"} <= paths
    assert any("voice" in path or "transcribe" in path for path in paths)
