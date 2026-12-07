"""Run the evidence-only medical lane within the admitted Guard request."""

import asyncio
import json
from functools import partial
from types import SimpleNamespace

from app.core.config import get_settings
from app.core.errors import ApiError
from app.core.model_instruction_context import current_model_policy
from app.core.request_budget import BudgetExceeded, BudgetLimits, RequestBudget
from app.schemas.chat import ChatResponse
from app.schemas.input_guard_caution import CautionEvidenceReceipt
from app.services.beauty_consultation_service import execute_beauty, interpret_beauty
from app.services.input_guard_caution_replay_service import check_caution_replay
from app.services.input_guard_caution_service import (
    CAUTION_CATALOG_NOTE,
    CAUTION_POLICY,
    caution_fingerprint,
    finalize_caution_response,
)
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


async def consult_guard_caution(
    request, request_id, deadline, check_active, *, product_model=None, catalog=None
):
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
    response = finalize_caution_response(
        ChatResponse(answer=result.answer, products=[], knowledge=result.reply)
    )
    fallback = response
    accounting = configured_accounting(settings, getattr(product_model, "model", None))
    if (
        product_model is None
        or not getattr(product_model, "configured", False)
        or not callable(getattr(product_model, "complete_with_usage", None))
        or catalog is None
        or accounting is None
    ):
        return response

    async def complete(messages):
        output = await call(
            product_model.complete_with_usage,
            (messages,),
            {"max_output_tokens": accounting.max_output_tokens},
            kind="model",
            accounting=accounting,
            output=accounting.max_output_tokens,
            usage=lambda value: value[1],
        )
        return output[0]

    async def search_options(query):
        return await call(catalog.search_options, (query,), {})

    clean = request.model_copy(deep=False)
    clean.chat_context = None
    clean.screen_context = None
    clean.style_context = None
    clean.recent_messages = []
    clean.structured_memory = False
    clean._consented_memories = []
    clean._consultation_memories = None
    clean._server_consultation_state = None
    clean._native_product_read = None
    clean._product_requirement = None
    clean._product_contract_required = True
    try:
        plan = await interpret_beauty(clean, SimpleNamespace(configured=True, complete=complete))
        if plan.intent != "search" or plan.scope != "catalog":
            return response
        plan = plan.model_copy(update={"option_search": True})
        products = await execute_beauty(
            clean, plan, SimpleNamespace(search_options=search_options), g1=True
        )
        if products is None or products.option_search is None or not products.products:
            return response
        search = products.option_search
        visible = {p.id for p in products.products}
        selected = [i for i in search.items if i.group == "ELIGIBLE" and i.product_id in visible]
        selected_ids = {item.product_id for item in selected}
        if not selected or search.effective_request is None:
            return response
        search = type(search).model_validate(
            {
                **search.model_dump(),
                "items": selected,
                "products": [p for p in search.products if p.id in selected_ids],
            }
        )
        cards = [p for p in products.products if p.id in selected_ids]
        response = response.model_copy(
            update={
                "answer": response.answer + CAUTION_CATALOG_NOTE,
                "products": cards,
                "option_search": search,
            }
        )
        material = {
            "products": [p.model_dump(mode="json") for p in cards],
            "optionSearch": search.model_dump(mode="json"),
        }
        receipt = response._caution_evidence.model_dump(mode="json", by_alias=False)
        receipt.update(
            version=3,
            answer_fingerprint=caution_fingerprint(response.answer),
            catalog_fingerprint=caution_fingerprint(
                json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            ),
        )
        response._caution_evidence = CautionEvidenceReceipt.model_validate(receipt)
        check_caution_replay(
            response,
            response._caution_evidence.binding,
            response._caution_evidence.input_text_fingerprint,
        )
    except (ApiError, BudgetExceeded, TimeoutError, ValueError):
        await check_active()
        return fallback
    await check_active()
    return response
