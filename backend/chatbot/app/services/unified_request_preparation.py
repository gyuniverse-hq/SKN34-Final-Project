"""Prepare real requests for the opt-in controller; no model routing or state writes."""

import asyncio
import json
from dataclasses import replace
from decimal import Decimal
from uuid import uuid4

from app.core.config import Settings
from app.core.errors import ApiError, UpstreamError
from app.core.request_budget import BudgetExceeded, BudgetLimits, CallUsage, RequestBudget
from app.schemas.catalog import OptionSearchResponse
from app.schemas.consultation_execution import ExecutionAuthority, ExecutionScope
from app.schemas.consultation_request import CanonicalRequestState, RequestEnvelope, SelectionChange
from app.schemas.style_recipe import StyleContext
from app.schemas.supervisor import ScreenContext
from app.services.beauty_consultation_service import (
    _match_comparison_shade,
    _shade_label,
    validated_skincare_reason_rows,
)
from app.services.consultation_execution_contract import bound_product_references
from app.services.consultation_read_boundary import bind_request_scope
from app.services.consultation_request_contract import ContractViolation
from app.services.consultation_state_contract import (
    StateContractViolation,
    state_writing_enabled,
    validate_server_context,
)
from app.services.specialist_read_runtime import (
    ModelAccounting,
    SpecialistRuntime,
    metered_request_call,
)
from app.services.unified_consultation_service import UnifiedRequest


def configured_accounting(
    settings: Settings,
    model: str | None,
    *,
    kind: str = "model",
) -> ModelAccounting | None:
    """No implicit prices. Unknown provider usage retains the reservation."""
    fields = {
        "model": (
            settings.unified_pricing_model,
            settings.unified_model_rates_usd_per_million,
            settings.unified_max_output_tokens,
        ),
        "knowledge": (
            settings.unified_knowledge_pricing_model,
            settings.unified_knowledge_rates_usd_per_million,
            2500,
        ),
        "embedding": (
            settings.unified_embedding_pricing_model,
            settings.unified_embedding_rates_usd_per_million,
            1,
        ),
    }
    pricing_model, configured_rates, max_output_tokens = fields[kind]
    rates = dict(configured_rates)
    keys = {"input", "cached_input", "cache_write", "output"}
    if (
        not model
        or pricing_model != model
        or set(rates) != keys
        or any(not value.is_finite() or value < 0 for value in rates.values())
    ):
        return None
    million = Decimal(1000000)

    def quote(payload, output):
        # UTF-8 bytes plus framing reserve an upper bound without a tokenizer dependency.
        tokens = len(json.dumps(payload, ensure_ascii=False).encode()) * 2 + 2048
        cost = (
            tokens * max(rates[key] for key in keys - {"output"}) + output * rates["output"]
        ) / million
        return CallUsage(tokens, output, cost)

    def measure(usage):
        if not isinstance(usage, dict):
            raise BudgetExceeded("usage_unknown")
        inp = usage.get("input_tokens", usage.get("prompt_tokens"))
        out = usage.get("output_tokens", usage.get("completion_tokens"))
        detail = usage.get("input_tokens_details", usage.get("prompt_tokens_details")) or {}
        if not isinstance(detail, dict):
            raise BudgetExceeded("usage_unknown")
        cached = detail.get("cached_tokens", 0)
        writes = detail.get("cache_write_tokens", detail.get("cache_creation_tokens", 0))
        ttl = detail.get("cache_write_tokens_details") or {}
        known = {
            "cached_tokens",
            "cache_write_tokens",
            "cache_creation_tokens",
            "cache_write_tokens_details",
        }
        if (
            any(type(value) is not int or value < 0 for value in (inp, out, cached, writes))
            or cached + writes > inp
            or any("cache" in key and key not in known and value for key, value in detail.items())
            or not isinstance(ttl, dict)
            or any(key not in {"ttl_30m_tokens", "ttl_12h_tokens"} for key in ttl)
            or any(type(value) is not int or value < 0 for value in ttl.values())
            or ttl.get("ttl_12h_tokens", 0) != 0
            or bool(ttl)
            and sum(ttl.values()) != writes
        ):
            raise BudgetExceeded("usage_unknown")
        cost = (
            (inp - cached - writes) * rates["input"]
            + cached * rates["cached_input"]
            + writes * rates["cache_write"]
            + out * rates["output"]
        ) / million
        return CallUsage(inp, out, cost, cached)

    return ModelAccounting(quote, measure, max_output_tokens)


def requires_legacy_context(request) -> bool:
    """Select a contract before execution, never recover from a failed unified plan."""
    if request._server_consultation_state is not None:
        return False
    beauty = request.chat_context
    return bool(
        any(
            value is not None
            for value in (
                request._consultation_parent,
                request._compound_context,
                request._owned_look_context,
                request._product_style_context,
            )
        )
        or beauty is not None
        and (beauty.compound is not None or bool(beauty.filters.model_dump(exclude_defaults=True)))
        or request.style_conditions
        or request.previous_style_candidates
        or request.previous_style_selection is not None
        or request.excluded_style is not None
    )


async def validate_catalog_product_selection(read, product_id, option_id, shade_id):
    product = await read("get_product", product_id)
    if product is None or product.id != product_id:
        raise ApiError(409, "Selected product changed", "conversation_needs_revalidation")
    if shade_id and not any(shade.id == shade_id for shade in product.shades):
        raise ApiError(409, "Selected shade changed", "conversation_needs_revalidation")
    if option_id:
        option = await read("get_product_option", product_id, option_id)
        if (
            option is None
            or (option.product_id, option.option_id) != (product_id, option_id)
            or shade_id is not None
            and option.ar_shade_id != shade_id
        ):
            raise ApiError(409, "Selected option changed", "conversation_needs_revalidation")


async def revalidate_recommendation_evidence(search, read, *, parallelism=2):
    """Retain historical checks only for product/option identities still in the catalog."""
    if type(parallelism) is not int or not 1 <= parallelism <= 3:
        raise ValueError("Invalid catalog read parallelism")
    semaphore, stopped = asyncio.Semaphore(parallelism), asyncio.Event()

    async def batch(method, arguments):
        async def call(args):
            async with semaphore:
                if stopped.is_set():
                    return None
                try:
                    return await read(method, *args)
                except Exception as exc:
                    stopped.set()
                    return exc

        values = await asyncio.gather(*(call(args) for args in arguments))
        errors = [value for value in values if isinstance(value, Exception)]
        if errors:
            raise errors[0]
        return values

    items = [item for item in search.items if not item.synthetic and item.group != "EXCLUDED"]
    product_ids = list(dict.fromkeys(item.product_id for item in items))
    values = await batch("get_product", [(pid,) for pid in product_ids])
    products = {
        pid: product if product and product.id == pid else None
        for pid, product in zip(product_ids, values, strict=True)
    }
    eligible = []
    for item in items:
        product = products[item.product_id]
        if product is None or (
            item.shade_id and not any(shade.id == item.shade_id for shade in product.shades)
        ):
            continue
        eligible.append(item)
    options = await batch(
        "get_product_option", [(item.product_id, item.option_id) for item in eligible]
    )
    verified = []
    for item, option in zip(eligible, options, strict=True):
        if (
            option is None
            or (option.product_id, option.option_id) != (item.product_id, item.option_id)
            or item.shade_id is not None
            and option.ar_shade_id != item.shade_id
        ):
            continue
        verified.append(item)
    if not verified:
        return None
    ids = list(dict.fromkeys(item.product_id for item in verified))
    updated = search.model_copy(
        update={
            "items": verified,
            "products": [products[pid] for pid in ids],
        },
        deep=True,
    )
    refs = [
        {"id": p.id, "brand": p.brand, "name": p.name, "category": p.category}
        for p in (products[pid] for pid in ids)
    ]
    return updated, refs


async def validate_catalog_look_selection(read, kind, look_id):
    look = await read("get_style_look", kind, look_id)
    if look is None or look.id != look_id:
        raise ApiError(409, "Selected look changed", "conversation_needs_revalidation")


class UnifiedRequestPreparation:
    def __init__(self, runtime: SpecialistRuntime, settings: Settings):
        self._runtime, self._settings = runtime, settings

    async def __call__(self, request, principal_key):
        if not principal_key or not principal_key.startswith(("user:", "guest:")):
            raise ApiError(401, "Chat principal required", "consultation_principal_required")
        settings = self._settings
        server = request._server_consultation_state
        canonical = CanonicalRequestState()
        if server is not None:
            try:
                if not state_writing_enabled(settings):
                    raise StateContractViolation("stored_contract_disabled")
                validate_server_context(server, request, principal_key)
                canonical = server.request_state.model_copy(deep=True)
            except StateContractViolation as exc:
                raise ApiError(
                    409,
                    "Stored context requires revalidation",
                    "consultation_state_transition_required",
                ) from exc
        scope = ExecutionScope(
            request.request_id or uuid4(),
            canonical.plan_id or uuid4(),
            canonical.version,
            principal_key,
            request.conversation_id,
            request.expected_conversation_version,
        )
        budget = RequestBudget(
            scope.request_id,
            BudgetLimits(
                settings.g8_deadline_seconds,
                80,
                settings.unified_max_model_calls,
                settings.unified_request_token_limit,
                settings.unified_request_cost_limit_usd,
                1,
                settings.g8_read_retries,
            ),
        )
        runtime = replace(
            self._runtime,
            memories=request._consultation_memories,
            g7_execution=request._g7_execution,
        )
        validated = set()

        async def active():
            budget.check_time()
            if request._g7_execution is not None:
                await request._g7_execution.check_active()

        async def catalog_read(method, *args, **kwargs):
            if runtime.catalog is None:
                raise ApiError(503, "Catalog is unavailable", "catalog_unavailable")
            try:
                return await metered_request_call(
                    budget,
                    active,
                    "prepare_selection",
                    getattr(runtime.catalog, method),
                    args,
                    kwargs,
                )
            except UpstreamError as exc:
                raise ApiError(503, "Catalog is unavailable", "catalog_unavailable") from exc

        async def validate_product(product_id, option_id, shade_id):
            identity = ("product", product_id, option_id, shade_id)
            if identity in validated:
                return
            await validate_catalog_product_selection(catalog_read, product_id, option_id, shade_id)
            validated.add(identity)

        async def resolve_skincare_reason():
            # Only the authenticated, TTL-bound native session may supply this evidence.
            if server is not None or request._g7_execution is not None:
                return []
            return await validated_skincare_reason_rows(
                request._native_product_read, request.chat_context, catalog_read
            )

        async def resolve_recommendation_evidence():
            legacy = request._legacy_recommendation_evidence
            if server is not None and server.recommendation_evidence_json is not None:
                validate_server_context(server, request, principal_key)
                search_json = server.recommendation_evidence_json
            elif legacy is not None:
                from app.services.persistent_input_guard_service import LegacyRecommendationEvidence

                receipt = request._g7_execution
                if (
                    not isinstance(legacy, LegacyRecommendationEvidence)
                    or receipt is None
                    or principal_key != f"user:{legacy.owner_id}"
                    or (receipt.owner_id, receipt.conversation_id, receipt.request_id)
                    != (legacy.owner_id, legacy.conversation_id, legacy.request_id)
                    or (request.conversation_id, request.request_id)
                    != (legacy.conversation_id, legacy.request_id)
                ):
                    raise ApiError(
                        409, "Conversation scope changed", "conversation_needs_revalidation"
                    )
                search_json = legacy.search_json
            else:
                return None
            await active()
            search = OptionSearchResponse.model_validate_json(search_json)
            result = await revalidate_recommendation_evidence(
                search, catalog_read, parallelism=settings.g8_parallelism
            )
            await active()
            if server is not None:
                validate_server_context(server, request, principal_key)
            return result

        async def resolve_named_product(name):
            rows = await catalog_read("search_products", q=name)
            target = " ".join(_shade_label(name).split())
            matches = set()
            for row in rows:
                brand = _shade_label(row.brand)
                if not brand or brand not in target:
                    continue
                labels = (row.name, row.name_ko, f"{row.brand} {row.name_ko}")
                if any(target in " ".join(_shade_label(label).split()) for label in labels):
                    matches.add(row.id)
            if len(matches) != 1:
                return None
            product_id = next(iter(matches))
            await validate_product(product_id, None, None)
            return ScreenContext(product_id=product_id)

        async def validate_read(read, shared_budget):
            if shared_budget is not budget:
                raise ContractViolation("request_budget_mismatch")
            for entity in bound_product_references(read):
                await validate_product(entity.product_id, entity.option_id, entity.shade_id)
            for reference in read.task.references:
                if reference.entity.kind == "look":
                    entity = reference.entity
                    await validate_look(
                        "video" if entity.look_type == "style" else "catalog", entity.look_id
                    )
            if read.native_context.style is not None and read.native_context.style != style_context:
                raise ContractViolation("native_style_selection_mismatch")

        async def resolve_selection(answer, task):
            references = [r.entity for r in task.references if r.entity.kind == "product"]
            changing = isinstance(answer, SelectionChange)
            if (
                (not changing and (answer.input_key != "selection" or answer.need_id is not None))
                or task.capability != "product"
                or task.operation not in {"ingredient_check", "detail", "price"}
                or len(references) != 1
                or selected is None
                or selected.product_id != references[0].product_id
            ):
                raise ContractViolation("question_selection_scope_mismatch", task.task_id)
            if changing and answer.selection_revision != (canonical.selection_revision or 1):
                raise ContractViolation("selection_missing_or_stale", task.task_id)
            reference = references[0]
            await active()
            product = await catalog_read("get_product", reference.product_id)
            if product is None or product.id != reference.product_id:
                raise ContractViolation("question_product_changed", task.task_id)
            candidates = product.shades
            if changing and answer.mode == "other":
                if not selected.shade_id or not any(s.id == selected.shade_id for s in candidates):
                    raise ContractViolation("selection_missing_or_stale", task.task_id)
                candidates = [s for s in candidates if s.id != selected.shade_id]
                shade = candidates[0].id if len(candidates) == 1 else None
            else:
                shade = _match_comparison_shade(product, answer.quote)
            choices = tuple(s.name for s in candidates[:10])
            if shade is None:
                return None, choices
            # A different shade must never retain the previous selling-option identity.
            option = reference.option_id if shade == reference.shade_id else None
            await validate_product(reference.product_id, option, shade)
            await active()
            return ScreenContext(
                product_id=reference.product_id,
                option_id=option,
                shade_id=shade,
            ), choices

        async def validate_look(kind, look_id):
            identity = ("look", kind, look_id)
            if identity in validated:
                return
            await validate_catalog_look_selection(catalog_read, kind, look_id)
            validated.add(identity)

        # Legacy state without explicit conditions/order still requires a supported transition.
        reads = {("general", "explain")}
        if (
            settings.g5_enabled
            and runtime.knowledge is not None
            and runtime.knowledge_accounting is not None
            and runtime.embedding_accounting is not None
        ):
            reads.add(("knowledge", "consult"))
        if runtime.catalog is not None:
            if (
                settings.g8_enabled
                and server is not None
                and request._g7_execution is not None
                and principal_key.startswith("user:")
                and request.locale == "ko"
            ):
                reads.update(
                    ("owned_look", op)
                    for op in (
                        "recommend_missing",
                        "refine_missing",
                    )
                )
            if runtime.skincare is not None and settings.g8_enabled:
                reads.add(("product", "recommend_profile"))
            reads.update(
                ("style", operation)
                for operation in ("search", "guide", "registered_products", "step", "advice")
            )
            reads.update(
                ("product", operation)
                for operation in (
                    "search",
                    "detail",
                    "price",
                    "compare",
                    "ingredient_check",
                    "ingredient_compare",
                )
            )
        packet = UnifiedRequest(
            RequestEnvelope(request, canonical),
            ExecutionAuthority(scope, frozenset(reads), active, validate_read),
            budget,
            runtime,
        )
        bind_request_scope(request, principal_key, packet, prefix="unified_")
        beauty = request.chat_context
        if requires_legacy_context(request):
            raise ApiError(
                409,
                "Stored conditions need a compatible transition",
                "consultation_state_transition_required",
            )
        screen = request.screen_context
        style_context = (
            request.style_context.model_copy(deep=True) if request.style_context else None
        )
        if screen and screen.look_id and screen.style_id:
            raise ApiError(409, "Look selections disagree", "conversation_needs_revalidation")
        if screen and (screen.look_id or screen.style_id):
            kind = "video" if screen.style_id else "catalog"
            look_id = screen.style_id or screen.look_id
            if style_context and (style_context.kind, style_context.look_id) != (kind, look_id):
                raise ApiError(409, "Look selections disagree", "conversation_needs_revalidation")
            style_context = style_context or StyleContext(kind=kind, look_id=look_id)
        product_id = screen.product_id if screen else None
        option_id = screen.option_id if screen else None
        shade_id = screen.shade_id if screen else None
        if beauty is not None and beauty.selected_product_id:
            selected = beauty.selected_product_id
            if product_id is not None and product_id != selected:
                raise ApiError(409, "Selections disagree", "conversation_needs_revalidation")
            product_id = selected
            stored_option = beauty.selected_option_id
            stored_shade = beauty.shade_selections.get(selected)
            if any(
                a is not None and b is not None and a != b
                for a, b in (
                    (option_id, stored_option),
                    (shade_id, stored_shade),
                )
            ):
                raise ApiError(409, "Selections disagree", "conversation_needs_revalidation")
            option_id = stored_option or option_id
            shade_id = stored_shade or shade_id
        if screen and screen.ingredient_comparison:
            raise ApiError(
                409, "Reference preparation is pending", "consultation_state_transition_required"
            )
        if not product_id and (option_id or shade_id):
            raise ApiError(409, "Product selection required", "conversation_needs_revalidation")
        try:
            await active()
            if product_id:
                await validate_product(product_id, option_id, shade_id)
            if style_context is not None:
                await validate_look(style_context.kind, style_context.look_id)
            await active()
        except (BudgetExceeded, TimeoutError) as exc:
            raise ApiError(
                503, "Consultation preparation limit reached", "consultation_budget_exceeded"
            ) from exc
        selected = (
            ScreenContext(
                screen_id=screen.screen_id if screen else None,
                product_id=product_id,
                option_id=option_id,
                shade_id=shade_id,
                look_id=style_context.look_id
                if style_context and style_context.kind == "catalog"
                else None,
                style_id=style_context.look_id
                if style_context and style_context.kind == "video"
                else None,
            )
            if product_id or style_context is not None
            else None
        )
        if server is not None and canonical.selected is not None:
            expected = canonical.selected.model_dump(exclude={"screen_id"})
            if selected is None or selected.model_dump(exclude={"screen_id"}) != expected:
                raise ApiError(409, "Selections disagree", "conversation_needs_revalidation")
        return replace(
            packet,
            resolve_selection=resolve_selection,
            resolve_named_product=resolve_named_product,
            resolve_recommendation_evidence=resolve_recommendation_evidence,
            resolve_skincare_reason=resolve_skincare_reason,
            style_context=style_context,
            owned_context=request._owned_look_context.model_copy(deep=True)
            if server is not None and request._owned_look_context is not None
            else None,
            envelope=RequestEnvelope(
                request,
                canonical.model_copy(
                    update={
                        "selected": selected,
                        "selection_revision": (canonical.selection_revision or 1)
                        if selected
                        else None,
                    }
                ),
            ),
        )
