import asyncio
import logging
from collections.abc import Iterator
from contextlib import contextmanager

from starlette.exceptions import HTTPException

from app.clients.langfuse_client import get_langfuse_chat_tracer
from app.core.errors import ApiError
from app.core.observability import ChatObservation, chat_tracer, observe_chat, smoke_chat_request

logger = logging.getLogger(__name__)


@contextmanager
def trace_chat_request() -> Iterator[ChatObservation | None]:
    token = chat_tracer.set(get_langfuse_chat_tracer())
    try:
        with observe_chat("chat.request") as observation:
            if observation is not None:
                observation.smoke = smoke_chat_request.get()
            yield observation
    except (ApiError, HTTPException):
        raise
    except Exception as exc:
        # Exception text and chained causes from model or tool responses may contain raw input.
        logger.error("Chat request failed", extra={"error_type": type(exc).__name__})
        raise ApiError(500, "Internal server error", "internal") from None
    finally:
        chat_tracer.reset(token)


async def shutdown_chat_observability() -> None:
    if get_langfuse_chat_tracer.cache_info().currsize and (tracer := get_langfuse_chat_tracer()):
        await asyncio.to_thread(tracer.shutdown)
    get_langfuse_chat_tracer.cache_clear()
