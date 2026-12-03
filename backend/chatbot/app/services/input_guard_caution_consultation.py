"""Run the evidence-only medical lane within the admitted Guard request."""

import asyncio
from functools import partial

from app.core.config import get_settings
from app.core.errors import ApiError
from app.core.model_instruction_context import current_model_policy
from app.core.request_budget import BudgetLimits, RequestBudget
from app.schemas.chat import ChatResponse
from app.services.input_guard_caution_service import CAUTION_POLICY, finalize_caution_response
from app.services.knowledge_service import (
    EMBEDDING_MODEL,
    MODEL,
    KnowledgeService,
    configured_knowledge,
)
from app.services.specialist_read_runtime import (
    KnowledgeModel,
    KnowledgeReads,
    metered_request_call,
)
from app.services.unified_request_preparation import configured_accounting


def supports_caution_retrieval(settings):
    return bool(
        settings.g5_enabled
        and settings.g5_openai_api_key
        and settings.g5_internal_token
        and configured_accounting(settings, MODEL, kind="knowledge")
        and configured_accounting(settings, EMBEDDING_MODEL, kind="embedding")
    )


async def consult_guard_caution(request, request_id, deadline, check_active):
    if current_model_policy() != CAUTION_POLICY:
        raise ApiError(503, "Caution binding unavailable", "guard_context_unavailable")
    await check_active()
    settings = get_settings()
    runtime = configured_knowledge(settings)
    knowledge_price = configured_accounting(settings, MODEL, kind="knowledge")
    embedding_price = configured_accounting(settings, EMBEDDING_MODEL, kind="embedding")
    if runtime is None or knowledge_price is None or embedding_price is None:
        raise ApiError(503, "Caution sources unavailable", "guard_context_unavailable")
    remaining = min(settings.g8_deadline_seconds, deadline - asyncio.get_running_loop().time())
    if remaining <= 0:
        raise TimeoutError("Caution execution expired")
    budget = RequestBudget(
        request_id,
        BudgetLimits(
            remaining,
            80,
            settings.unified_max_model_calls,
            settings.unified_request_token_limit,
            settings.unified_request_cost_limit_usd,
            0,
            0,
        ),
    )
    call = partial(metered_request_call, budget, check_active, "guard_caution")
    # Construct through the default registry so withdrawal also invalidates in-flight proof.
    knowledge = KnowledgeService(
        KnowledgeReads(runtime.retrieval, call, embedding_price),
        KnowledgeModel(runtime.model, call, knowledge_price),
    )
    result = await knowledge.consult(request.message)
    await check_active()
    return finalize_caution_response(
        ChatResponse(answer=result.answer, products=[], knowledge=result.reply)
    )
