import asyncio
from unittest.mock import Mock

import httpx
import pytest
from langfuse import Langfuse
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.clients.langfuse_client import LangfuseChatTracer
from app.clients.llm_client import LlmClient
from app.core.errors import ApiError
from app.core.observability import observe_chat
from app.services import chat_observability


def test_trace_exports_allowlisted_metadata_with_actual_sdk(monkeypatch):
    exporter = InMemorySpanExporter()
    sdk = Langfuse(
        public_key="pk-lf-test-chatbot-ops",
        secret_key="sk-lf-test-chatbot-ops",
        tracer_provider=TracerProvider(),
        span_exporter=exporter,
    )
    tracer = LangfuseChatTracer(sdk)
    monkeypatch.setattr(chat_observability, "get_langfuse_chat_tracer", lambda: tracer)
    client_class = httpx.AsyncClient

    def respond(request):
        assert b"private-question" in request.content
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "private-answer"}}],
                "usage": {"prompt_tokens": 4, "completion_tokens": 2, "raw": "private-answer"},
            },
        )

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: client_class(transport=httpx.MockTransport(respond), **kw),
    )

    async def request():
        with chat_observability.trace_chat_request() as root:
            assert root is not None
            with observe_chat("test.g1", prompt_version="test-version"):
                llm = LlmClient("https://example.test", "private-key", "test-model", 1)
                answer = await llm.complete([{"role": "user", "content": "private-question"}])
                assert answer == "private-answer"
            with observe_chat("test.search", kind="retriever") as lookup:
                assert lookup is not None
                lookup.product_ids = ["catalog-1", "catalog-1", "private question text"]
            with pytest.raises(ValueError, match="private-error"), observe_chat("test.error"):
                raise ValueError("private-error")

    try:
        asyncio.run(request())
        sdk.flush()
        spans = {span.name: span for span in exporter.get_finished_spans()}
        assert set(spans) == {
            "chat.request",
            "test.g1",
            "llm.complete",
            "test.search",
            "test.error",
        }
        root, generation, g1 = (spans[name] for name in ("chat.request", "llm.complete", "test.g1"))
        assert generation.context.trace_id == root.context.trace_id
        assert generation.parent.span_id == g1.context.span_id
        generation_attributes = str(generation.attributes)
        assert "test-model" in generation_attributes
        assert "test-version" in generation_attributes
        assert '"input": 4' in generation_attributes
        assert '"output": 2' in generation_attributes
        assert "catalog-1" in str(spans["test.search"].attributes)
        assert "ERROR" in str(spans["test.error"].attributes)
        for span in spans.values():
            assert not span.events
            assert "private" not in str(span.attributes)
    finally:
        tracer.shutdown()


def test_sdk_errors_do_not_break_chat(monkeypatch):
    sdk = Mock()
    sdk.start_observation.side_effect = RuntimeError("sdk unavailable")
    tracer = LangfuseChatTracer(sdk)
    monkeypatch.setattr(chat_observability, "get_langfuse_chat_tracer", lambda: tracer)
    with chat_observability.trace_chat_request() as observation:
        assert observation is None
    assert sdk.start_observation.called


def test_unexpected_chat_error_logs_only_the_exception_type(monkeypatch, caplog):
    monkeypatch.setattr(chat_observability, "get_langfuse_chat_tracer", lambda: None)
    with pytest.raises(ApiError) as caught, chat_observability.trace_chat_request():
        raise ValueError("private-question")
    assert caught.value.status == 500
    assert caught.value.code == "internal"
    assert caplog.records[-1].error_type == "ValueError"
    assert "private-question" not in caplog.text
