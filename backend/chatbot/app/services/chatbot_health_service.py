import asyncio

from app.clients.catalog_client import get_catalog_client
from app.clients.llm_client import get_llm_client
from app.core.ratelimit import ping_redis
from app.services.g1_model_service import PROMPT_VERSION as G1_PROMPT_VERSION
from app.services.knowledge_service import PROMPT_VERSION as KNOWLEDGE_PROMPT_VERSION


async def _redis_health() -> bool | None:
    try:
        async with asyncio.timeout(1.5):
            return await ping_redis()
    except (TimeoutError, ValueError):
        return False


async def chatbot_readiness() -> dict:
    llm = get_llm_client()
    redis, catalog = await asyncio.gather(_redis_health(), get_catalog_client().ping())
    return {
        "ok": redis is not False and catalog is not False,
        "redis": redis,
        "catalog": catalog,
        "llmConfigured": llm.configured,
        "llmModel": llm.model,
        "promptVersions": {"g1": G1_PROMPT_VERSION, "knowledge": KNOWLEDGE_PROMPT_VERSION},
    }
