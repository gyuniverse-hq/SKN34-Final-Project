"""Send allowlisted operational metadata to Langfuse Cloud."""

import asyncio
import json
import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache

import httpx
from langfuse import Langfuse
from langfuse.types import SpanLevel, TraceContext
from opentelemetry.sdk.trace import TracerProvider

from app.core.config import get_settings
from app.core.observability import ChatObservation, ObservationKind
from app.schemas.chat_ops import ModelUsage

logger = logging.getLogger(__name__)
_CLOUD_ORIGINS = {
    "https://cloud.langfuse.com",
    "https://us.cloud.langfuse.com",
    "https://jp.cloud.langfuse.com",
    "https://hipaa.cloud.langfuse.com",
}
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}\Z")
_PRODUCT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")


@dataclass(frozen=True)
class ParentObservation:
    context: TraceContext
    prompt_version: str | None


class LangfuseChatTracer:
    def __init__(self, client: Langfuse) -> None:
        self._client = client
        self._parent: ContextVar[ParentObservation | None] = ContextVar(
            "langfuse_chat_parent", default=None
        )

    @contextmanager
    def observe(
        self, name: str, *, kind: ObservationKind, model: str | None, prompt_version: str | None
    ) -> Iterator[ChatObservation | None]:
        parent = self._parent.get()
        if prompt_version is None and parent is not None:
            prompt_version = parent.prompt_version
        try:
            # Manual spans leave prompts, responses, OTel exception events and request IDs unset.
            span = self._client.start_observation(
                trace_context=parent.context if parent else None,
                name=name,
                as_type=kind,
                model=model if model and _MODEL.fullmatch(model) else None,
                version=prompt_version,
            )
            token = self._parent.set(
                ParentObservation(
                    {"trace_id": span.trace_id, "parent_span_id": span.id}, prompt_version
                )
            )
        except Exception:
            logger.warning("Langfuse observation unavailable")
            yield None
            return

        data = ChatObservation()
        level: SpanLevel = "DEFAULT"
        try:
            yield data
        except asyncio.CancelledError:
            level = "WARNING"
            raise
        except Exception:
            level = "ERROR"
            raise
        finally:
            self._parent.reset(token)
            products = list(dict.fromkeys(p for p in data.product_ids if _PRODUCT_ID.fullmatch(p)))
            metadata = {"productIds": products[:20]} if products else {}
            if data.smoke:
                metadata["traffic"] = "smoke"
            try:
                try:
                    if kind == "generation":
                        span.update(
                            level=level, metadata=metadata, usage_details=data.usage or None
                        )
                    else:
                        span.update(level=level, metadata=metadata)
                finally:
                    span.end()
            except Exception:
                logger.warning("Langfuse observation could not be finished")

    def shutdown(self) -> None:
        try:
            self._client.shutdown()
        except Exception:
            logger.warning("Langfuse shutdown failed")


@lru_cache
def get_langfuse_chat_tracer() -> LangfuseChatTracer | None:
    settings = get_settings()
    public_key = (settings.langfuse_public_key or "").strip()
    secret = settings.langfuse_secret_key
    secret_key = secret.get_secret_value().strip() if secret else ""
    if not public_key or not secret_key:
        return None
    base_url = settings.langfuse_base_url.strip().rstrip("/")
    if base_url not in _CLOUD_ORIGINS:
        logger.warning("Langfuse Cloud base URL is invalid")
        return None
    try:
        # A private provider keeps unrelated HTTP/database instrumentation out of the exporter.
        client = Langfuse(
            public_key=public_key,
            secret_key=secret_key,
            base_url=base_url,
            environment=settings.env,
            tracer_provider=TracerProvider(),
            debug=False,
            timeout=5,
        )
    except Exception:
        logger.warning("Langfuse initialization failed")
        return None
    return LangfuseChatTracer(client)


async def read_model_usage() -> ModelUsage | None:
    settings = get_settings()
    origin = settings.langfuse_base_url.strip().rstrip("/")
    if not settings.langfuse_public_key or not settings.langfuse_secret_key:
        return None
    if origin not in _CLOUD_ORIGINS:
        raise ValueError("Invalid Langfuse origin")
    end = datetime.now(UTC)
    query = {
        "view": "observations",
        "dimensions": [],
        "metrics": [
            {"measure": "count", "aggregation": "count"},
            {"measure": "totalTokens", "aggregation": "sum"},
            {"measure": "totalCost", "aggregation": "sum"},
        ],
        "filters": [
            {"column": "environment", "type": "string", "operator": "=", "value": settings.env},
            {"column": "type", "type": "string", "operator": "=", "value": "GENERATION"},
            {
                "column": "name",
                "type": "stringOptions",
                "operator": "any of",
                "value": [
                    "llm.complete",
                    "llm.tools",
                    "knowledge.select",
                    "knowledge.answer",
                    "knowledge.detect",
                ],
            },
        ],
        "fromTimestamp": (end - timedelta(hours=24)).isoformat(),
        "toTimestamp": end.isoformat(),
    }
    async with httpx.AsyncClient(timeout=5) as client:
        response = await client.get(
            f"{origin}/api/public/v2/metrics",
            auth=(settings.langfuse_public_key, settings.langfuse_secret_key.get_secret_value()),
            params={"query": json.dumps(query)},
        )
        response.raise_for_status()
        rows = response.json()["data"]
    if rows == []:
        return ModelUsage(calls=0)
    row = rows[0]
    return ModelUsage(
        calls=row["count_count"], tokens=row["sum_totalTokens"], cost_usd=row["sum_totalCost"]
    )
