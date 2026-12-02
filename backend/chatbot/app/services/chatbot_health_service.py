import asyncio

from app.clients.catalog_client import get_catalog_client
from app.clients.llm_client import get_llm_client
from app.core.config import get_settings
from app.core.ratelimit import ping_redis
from app.services.g1_model_service import PROMPT_VERSION as G1_PROMPT_VERSION
from app.services.knowledge_service import EMBEDDING_MODEL, MODEL
from app.services.knowledge_service import PROMPT_VERSION as KNOWLEDGE_PROMPT_VERSION
from app.services.unified_request_preparation import configured_accounting


async def _redis_health() -> bool | None:
    try:
        async with asyncio.timeout(1.5):
            return await ping_redis()
    except (TimeoutError, ValueError):
        return False


async def chatbot_readiness() -> dict:
    llm = get_llm_client()
    redis, catalog = await asyncio.gather(_redis_health(), get_catalog_client().ping())
    result = {
        "ok": redis is not False and catalog is not False,
        "redis": redis,
        "catalog": catalog,
        "llmConfigured": llm.configured,
        "llmModel": llm.model,
        "promptVersions": {"g1": G1_PROMPT_VERSION, "knowledge": KNOWLEDGE_PROMPT_VERSION},
    }
    settings = get_settings()
    if settings.unified_consultation_enabled:
        checks = {
            "modelConfigured": llm.configured,
            "modelPricing": configured_accounting(settings, llm.model) is not None,
        }
        if settings.g5_enabled:
            checks.update(
                {
                    "knowledgeCredentials": bool(
                        settings.g5_openai_api_key and settings.g5_internal_token
                    ),
                    "knowledgePricing": configured_accounting(
                        settings,
                        MODEL,
                        kind="knowledge",
                    )
                    is not None,
                    "embeddingPricing": configured_accounting(
                        settings,
                        EMBEDDING_MODEL,
                        kind="embedding",
                    )
                    is not None,
                }
            )
        result["unified"] = checks
        result["ok"] = result["ok"] and all(checks.values())
    return result
