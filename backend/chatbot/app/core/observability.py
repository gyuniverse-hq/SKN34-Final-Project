import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from typing import Literal, ParamSpec, Protocol, TypeVar

from starlette.types import ASGIApp, Message, Receive, Scope, Send

request_id_var: ContextVar[str] = ContextVar("request_id", default="-")
catalog_tool_call_id: ContextVar[str | None] = ContextVar("catalog_tool_call_id", default=None)
smoke_chat_request: ContextVar[bool] = ContextVar("smoke_chat_request", default=False)

ObservationKind = Literal["span", "generation", "retriever"]
P = ParamSpec("P")
T = TypeVar("T")


@dataclass
class ChatObservation:
    usage: dict[str, int] = field(default_factory=dict)
    product_ids: list[str] = field(default_factory=list)
    smoke: bool = False

    def set_usage(self, provider_usage: object) -> None:
        if not isinstance(provider_usage, dict):
            return
        for target, names in (
            ("input", ("input_tokens", "prompt_tokens")),
            ("output", ("output_tokens", "completion_tokens")),
            ("total", ("total_tokens",)),
        ):
            for name in names:
                value = provider_usage.get(name)
                if type(value) is int and 0 <= value <= 2**63 - 1:
                    self.usage[target] = value
                    break


class ChatTracer(Protocol):
    def observe(
        self, name: str, *, kind: ObservationKind, model: str | None, prompt_version: str | None
    ) -> AbstractContextManager[ChatObservation | None]: ...


chat_tracer: ContextVar[ChatTracer | None] = ContextVar("chat_tracer", default=None)


@contextmanager
def observe_chat(
    name: str,
    *,
    kind: ObservationKind = "span",
    model: str | None = None,
    prompt_version: str | None = None,
) -> Iterator[ChatObservation | None]:
    tracer = chat_tracer.get()
    if tracer is None:
        yield None
        return
    with tracer.observe(name, kind=kind, model=model, prompt_version=prompt_version) as obs:
        yield obs


def trace_chat_step(
    name: str, *, kind: ObservationKind = "span", prompt_version: str | None = None
):
    def decorate(function: Callable[P, Awaitable[T]]) -> Callable[P, Awaitable[T]]:
        @wraps(function)
        async def traced(*args: P.args, **kwargs: P.kwargs) -> T:
            with observe_chat(name, kind=kind, prompt_version=prompt_version):
                return await function(*args, **kwargs)

        return traced

    return decorate


_RESERVED = set(vars(logging.makeLogRecord({})))


class JsonFormatter(logging.Formatter):
    """One JSON object per line so cluster log collectors can index fields."""

    def __init__(self, service: str) -> None:
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "service": self.service,
            "logger": record.name,
            "msg": record.getMessage(),
            "request_id": request_id_var.get(),
        }
        payload.update({k: v for k, v in vars(record).items() if k not in _RESERVED})
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging(service: str, level: str) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter(service))
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)
    logging.getLogger("uvicorn.access").disabled = True
    # HTTPX's default INFO message includes arbitrary query strings.
    logging.getLogger("httpx").setLevel(logging.WARNING)


class RequestContextMiddleware:
    """Propagates X-Request-ID, logs one access line per request, and defaults Cache-Control."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.logger = logging.getLogger("access")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = dict(scope["headers"])
        request_id = headers.get(b"x-request-id", b"").decode()[:64] or uuid.uuid4().hex
        token = request_id_var.set(request_id)
        started = time.perf_counter()
        status = 500

        async def send_wrapper(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                out = list(message.get("headers", []))
                out.append((b"x-request-id", request_id.encode()))
                if not any(name.lower() == b"cache-control" for name, _ in out):
                    out.append((b"cache-control", b"no-store"))
                message["headers"] = out
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            path = scope["path"]
            if not path.startswith(("/healthz", "/readyz")):
                self.logger.info(
                    "request",
                    extra={
                        "method": scope["method"],
                        "path": path,
                        "status": status,
                        "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                    },
                )
            request_id_var.reset(token)
