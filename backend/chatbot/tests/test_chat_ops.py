from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient
from redis.exceptions import RedisError

from app.core.config import Settings
from app.core.observability import smoke_chat_request
from app.main import create_app
from app.repositories.chat_ops_repository import read_chat_traffic
from app.schemas.chat import ChatResponse
from app.schemas.chat_ops import ChatTraffic, TrafficTotals
from app.services import chat_ops_service
from app.services.chat_service import get_chat_service


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_traffic_window_excludes_older_and_future_minutes():
    minute = 1505
    parts = [{} for _ in range(25)]
    parts[0] = {"regular:5:requests": "99", "regular:6:requests": "2", "regular:6:latency_ms": "40"}
    parts[-1] = {
        "regular:5:requests": "1",
        "regular:5:latency_ms": "50",
        "regular:6:requests": "99",
        "smoke:3:requests": "1",
        "smoke:3:server_errors": "1",
        "smoke:3:latency_ms": "40",
    }
    pipe = Mock(execute=AsyncMock(return_value=parts))
    redis = Mock()
    redis.pipeline.return_value.__aenter__ = AsyncMock(return_value=pipe)
    redis.pipeline.return_value.__aexit__ = AsyncMock(return_value=False)
    result = await read_chat_traffic(redis, minute=minute)
    assert pipe.hgetall.call_count == 25
    assert result.regular == TrafficTotals(requests=3, server_errors=0, average_latency_ms=30)
    assert result.smoke == TrafficTotals(requests=1, server_errors=1, average_latency_ms=40)


@pytest.mark.parametrize("redis_failure", [False, True])
def test_chat_status_is_recorded_without_exposing_the_request(monkeypatch, redis_failure):
    settings = Settings(_env_file=None, env="local", chatbot_ops_token="local-test-token")
    monkeypatch.setattr(chat_ops_service, "get_settings", lambda: settings)
    monkeypatch.setattr(chat_ops_service, "get_redis", lambda: object())
    record = AsyncMock(side_effect=RedisError() if redis_failure else None)
    monkeypatch.setattr(chat_ops_service, "record_chat_request", record)
    empty = TrafficTotals(requests=0, server_errors=0)
    monkeypatch.setattr(
        chat_ops_service,
        "read_chat_traffic",
        AsyncMock(return_value=ChatTraffic(regular=empty, smoke=empty)),
    )
    app = create_app()

    async def answer(*_args):
        assert smoke_chat_request.get()
        return ChatResponse(answer="synthetic private response", products=[])

    app.dependency_overrides[get_chat_service] = lambda: SimpleNamespace(answer=answer)
    client = TestClient(app)
    response = client.post(
        "/api/chat",
        headers={
            "X-Vishue-Anonymous-Id": "smoke-test-guest-id-1234567890123",
            "X-Vishue-Ops-Smoke": "local-test-token",
        },
        json={"message": "synthetic private prompt"},
    )
    assert response.status_code == 200
    record.assert_awaited_once()
    assert record.call_args.kwargs["kind"] == "smoke"
    assert record.call_args.kwargs["status"] == 200
    assert "private" not in str(record.call_args)
    assert client.get("/internal/chat-ops/traffic").status_code == 404
    stats = client.get(
        "/internal/chat-ops/traffic", headers={"X-Chatbot-Ops-Token": "local-test-token"}
    )
    assert stats.status_code == 200
    assert stats.json()["regular"]["requests"] == 0
