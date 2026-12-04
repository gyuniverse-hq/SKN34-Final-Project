from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import get_settings
from app.core.db import dispose_chat_engine
from app.core.errors import install_error_handlers
from app.core.graph import close_driver
from app.core.observability import RequestContextMiddleware, configure_logging
from app.core.ratelimit import close_redis
from app.routers import (
    chat,
    chat_ops,
    conversations,
    health,
    internal_account_deletion,
    memories,
    voice,
)
from app.services.chat_observability import shutdown_chat_observability
from app.services.chat_ops_service import ChatOpsMiddleware
from app.services.input_guard_runtime_service import build_input_guard_gateway, runtime_signature


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    app.state.input_guard_initialized = True
    app.state.input_guard_signature = runtime_signature(get_settings())
    app.state.input_guard_gateway = None
    async with AsyncExitStack() as stack:
        stack.push_async_callback(dispose_chat_engine)
        stack.push_async_callback(close_redis)
        stack.push_async_callback(close_driver)
        stack.push_async_callback(shutdown_chat_observability)
        gateway = await build_input_guard_gateway()
        if gateway is not None:
            stack.push_async_callback(gateway.engine.client.aclose)
        app.state.input_guard_gateway = gateway
        try:
            yield
        finally:
            app.state.input_guard_gateway = None


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging("chatbot", settings.log_level)
    docs = not settings.is_production
    app = FastAPI(
        title="VISHUE Chatbot",
        version="0.1.0",
        lifespan=lifespan,
        openapi_url="/api/chat/openapi.json" if docs else None,
        docs_url="/api/chat/docs" if docs else None,
        redoc_url=None,
    )
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_methods=["GET", "POST", "PATCH", "DELETE"],
            allow_headers=[
                "Authorization",
                "Content-Type",
                "Idempotency-Key",
                "X-Request-ID",
                "X-Vishue-Anonymous-Id",
                "X-Vishue-Transcription-Context",
            ],
        )
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(ChatOpsMiddleware)
    install_error_handlers(app)
    app.include_router(health.router)
    app.include_router(chat_ops.router)
    app.include_router(chat.router)
    app.include_router(voice.router)
    app.include_router(conversations.router)
    app.include_router(memories.router)
    if settings.env in {"local", "test"} and settings.g7_internal_deletion_enabled:
        app.include_router(internal_account_deletion.router)
    return app


app = create_app()
