import asyncio
import time
from hmac import compare_digest

import httpx
from redis.exceptions import RedisError
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.clients.langfuse_client import read_model_usage
from app.core.config import get_settings
from app.core.errors import ApiError
from app.core.observability import smoke_chat_request
from app.core.ratelimit import get_redis
from app.repositories.chat_ops_repository import read_chat_traffic, record_chat_request
from app.schemas.chat_ops import ChatTraffic, ModelUsage


def _token_matches(header: bytes) -> bool:
    token = get_settings().chatbot_ops_token
    return bool(token and compare_digest(header, token.get_secret_value().encode()))


async def chatbot_traffic(token: str) -> ChatTraffic:
    if not _token_matches(token.encode()):
        raise ApiError(404, "Not found", "not_found")
    try:
        if (redis := get_redis()) is not None:
            async with asyncio.timeout(1):
                return await read_chat_traffic(redis, minute=int(time.time() // 60))
    except (RedisError, TimeoutError, ValueError, KeyError, RuntimeError):
        pass
    raise ApiError(503, "Chatbot metrics unavailable", "chatbot_metrics_unavailable")


async def model_usage(token: str) -> ModelUsage | None:
    if not _token_matches(token.encode()):
        raise ApiError(404, "Not found", "not_found")
    try:
        async with asyncio.timeout(6):
            return await read_model_usage()
    except (httpx.HTTPError, TimeoutError, ValueError, KeyError, IndexError, TypeError):
        raise ApiError(503, "Langfuse metrics unavailable", "metrics_unavailable") from None


async def record_smoke(token: str) -> dict:
    """Record one smoke traffic sample without calling the LLM."""
    if not _token_matches(token.encode()):
        raise ApiError(404, "Not found", "not_found")
    try:
        if (redis := get_redis()) is not None:
            async with asyncio.timeout(1):
                await record_chat_request(
                    redis,
                    minute=int(time.time() // 60),
                    kind="smoke",
                    status=200,
                    latency_ms=1,
                )
            return {"ok": True}
    except (RedisError, TimeoutError, ValueError, KeyError, RuntimeError):
        pass
    raise ApiError(503, "Chatbot metrics unavailable", "chatbot_metrics_unavailable")


class ChatOpsMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope["method"] != "POST"
            or scope["path"] != "/api/chat"
            or not get_settings().chatbot_ops_token
        ):
            await self.app(scope, receive, send)
            return
        smoke = get_settings().env in {"local", "test"} and _token_matches(
            dict(scope["headers"]).get(b"x-vishue-ops-smoke", b"")
        )
        marker = smoke_chat_request.set(smoke)
        started = time.perf_counter()
        status = 500

        async def capture(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, capture)
        finally:
            smoke_chat_request.reset(marker)
            elapsed_ms = round((time.perf_counter() - started) * 1000)
            try:
                if (redis := get_redis()) is not None:
                    async with asyncio.timeout(0.25):
                        await record_chat_request(
                            redis,
                            minute=int(time.time() // 60),
                            kind="smoke" if smoke else "regular",
                            status=status,
                            latency_ms=elapsed_ms,
                        )
            except (RedisError, TimeoutError, ValueError, RuntimeError):
                # Metrics availability must not change the result of a chat request.
                pass
