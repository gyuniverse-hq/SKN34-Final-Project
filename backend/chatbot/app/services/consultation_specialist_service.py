"""I-03 compiled reads. No global interpretation, parent lifecycle, session or G7 writer."""

import json
import re
import time
from dataclasses import dataclass, replace
from functools import partial
from types import SimpleNamespace

from pydantic import ValidationError

from app.core.config import get_settings
from app.core.errors import ApiError, UpstreamError
from app.schemas.catalog import CatalogProductFactResponse, OptionCheck, OptionSearchResponse
from app.schemas.chat import BeautyContext, BeautyFilters, ChatRequest, ChatResponse
from app.schemas.compound_consultation import CompoundGoal
from app.schemas.consultation_execution import (
    ConditionEvidence,
    DisplayAgreement,
    ExecutionEnvelope,
    MemoryUse,
    Provenance,
    ResultCoverage,
    SpecialistResult,
)
from app.schemas.consultation_parent import ParentTask
from app.schemas.consultation_request import ArOptionRequirement, ProductReference
from app.schemas.consultation_task import ProductRequirement, TaskInputNeed
from app.schemas.knowledge import KnowledgeReply
from app.schemas.owned_look_context import OwnedLookFilters
from app.schemas.skincare_recommendation import SkincareRecommendation
from app.schemas.specialist_read import StyleReadFocus
from app.schemas.style_recipe import StyleCandidateRef, StyleContext
from app.schemas.supervisor import SearchPlan
from app.services.beauty_consultation_service import (
    execute_product_read,
    option_price_matches_basis,
)
from app.services.compound_consultation_graph import run_compound
from app.services.compound_consultation_service import normalized_ingredient
from app.services.consultation_execution_contract import (
    bound_product_references,
    execute_read,
    guard_execution,
)
from app.services.consultation_memory import (
    _color_preference,
    _matching_color_shade,
    has_catalog_color_preference,
    ignores_memory,
)
from app.services.consultation_request_contract import ContractViolation
from app.services.consultation_task_adapter import (
    fingerprint,
    json_value,
    task_input_needs,
    validate_results,
)
from app.services.g1_model_service import explain_general_question
from app.services.general_consultation_service import GUIDANCE_ONLY_SYSTEM_PROMPT
from app.services.ingredient_evidence_policy import ingredient_condition_verdict
from app.services.knowledge_service import Consultation, KnowledgeService
from app.services.memory_registry import normalize
from app.services.owned_look_consultation_service import execute_owned_look
from app.services.product_quality_service import assess_product_qualities
from app.services.product_search_contract import inspect_candidates
from app.services.skincare_recommendation_tool import SkincareRecommendationTool
from app.services.specialist_read_runtime import (
    KnowledgeModel,
    KnowledgeReads,
    ReadClient,
    ReadModel,
    SpecialistRuntime,
    metered_call,
)
from app.services.style_recipe_service import execute_style
from app.services.style_search_service import search_style

_FILTERS = {
    "category",
    "product_type",
    "max_price_krw",
    "price_basis",
    "ingredient_conditions",
    "texture",
    "fragrance_free",
    "moisturizing",
    "query",
}
_CATALOG_READS = {
    "search_product_facts",
    "get_product",
    "get_product_option",
    "get_ingredients",
    "search_products",
    "search_options",
    "get_style_look",
    "fetch_style_looks",
    "fetch_consultation_style_looks",
    "fetch_looks",
    "fetch_look_tags",
}
_STATUS = {
    "fulfilled": "completed",
    "no_match": "completed",
    "partial": "partial",
    "unknown": "partial",
    "needs_input": "waiting_user",
    "unsupported": "failed",
    "error": "failed",
}
_NOTICE = {
    "ko": {
        "needs_input": "실행에 필요한 대상이나 조건을 확인해 주세요.",
        "unsupported": "이 요청 조건은 현재 전문 조회에서 모두 확인할 수 없어요.",
        "error": "필요한 자료를 조회하지 못했어요. 잠시 후 다시 시도해 주세요.",
    },
    "en": {
        "needs_input": "Please confirm the target or conditions needed for this read.",
        "unsupported": "This specialist cannot verify every requested condition.",
        "error": "The required information could not be retrieved.",
    },
    "ja": {
        "needs_input": "確認に必要な対象や条件を教えてください。",
        "unsupported": "この専門機能では指定条件をすべて確認できません。",
        "error": "必要な情報を取得できませんでした。",
    },
    "zh": {
        "needs_input": "请确认此次查询所需的对象或条件。",
        "unsupported": "此专业功能无法核实所有请求条件。",
        "error": "未能获取所需资料。",
    },
}


class ReadUnavailable(ValueError):
    def __init__(self, outcome, code):
        self.outcome, self.code = outcome, code
        super().__init__(code)


def condition_fields_for(capability, operation):
    if capability == "product":
        return (
            _FILTERS
            | {"product_requirement"}
            | ({"ar_option"} if operation == "search" else set())
            | ({"skin_type", "skin_goals"} if operation == "recommend_profile" else set())
        )
    if capability == "skin":
        return {
            "skin_goals",
            "max_price_krw",
            "ingredient_conditions",
            "fragrance_free",
            "product_requirement",
            "category",
            "price_basis",
        }
    if capability == "owned_look":
        return {"max_price_krw", "price_basis", "ingredient_conditions", "fragrance_free"}
    return set()


@dataclass(frozen=True)
class CompiledRead:
    request: ChatRequest
    plan: SearchPlan
    filters: BeautyFilters
    products: tuple[ProductReference, ...]
    focus: StyleReadFocus | None = None
    goal: CompoundGoal | None = None


class _StyleSelectionOnly:
    """The controller writes the final reply; skip the leaf's extra acknowledgement call."""

    def __init__(self, model):
        self._model = model

    @property
    def configured(self):
        return self._model.configured

    async def complete_with_tools(self, messages, tools, **kwargs):
        if not tools:
            return {"choices": [{"message": {"content": ""}}]}, 0.0
        return await self._model.complete_with_tools(messages, tools, **kwargs)


def compile_consultation_task_input(execution: ExecutionEnvelope) -> CompiledRead:
    """Project final typed conditions; never rebuild them by concatenating user messages."""
    source, task = execution.input, execution.input.task
    context = source.native_context
    values = {c.field: c.value for c in task.effective_conditions}
    if values.get("product_type"):
        if values.get("category") not in {None, "base"}:
            raise ContractViolation("base_product_category_conflict", task.task_id)
        values["category"] = "base"
    required = {c.field for c in task.effective_conditions if c.strength == "required"}
    request = ChatRequest(message=source.message, locale=source.locale)
    request.recent_messages = [m.model_copy(deep=True) for m in context.recent_messages]
    request._server_history = True
    request._consented_memories = []
    request._consultation_memories = ()
    request._product_requirement = ProductRequirement.model_validate(
        values.get("product_requirement", {})
    )
    request._product_contract_required = True
    products = bound_product_references(source)
    looks = [r.entity for r in task.references if r.entity.kind == "look"]
    if task.capability == "general":
        if not task.requirements.include_explanation:
            raise ReadUnavailable("unsupported", "explanation_output_withdrawn")
        if task.references or task.depends_on or task.effective_conditions:
            raise ReadUnavailable("unsupported", "general_read_requires_plain_explanation")
        # Quotes were checked against the original request before execution was authorized.
        request.message = "\n".join(dict.fromkeys(task.source_quotes))
    filters = BeautyFilters.model_validate({k: v for k, v in values.items() if k in _FILTERS})
    if (
        task.capability == "product"
        and task.operation == "search"
        and request._product_requirement.kind
        in {
            "toner",
            "cream",
            "lotion",
            "serum",
            "cleanser",
            "mask",
            "cleansing_cream",
            "eye_cream",
        }
    ):
        if filters.category not in {None, "skincare"}:
            raise ContractViolation("skincare_product_category_conflict", task.task_id)
        filters.category = "skincare"
    plan = source.product_plan or SearchPlan.model_validate(
        {
            **{k: v for k, v in values.items() if k in _FILTERS},
            "intent": "detail" if task.operation in {"compare", "ingredient_compare"} else "search",
        }
    )
    if plan.product_type and plan.category is None:
        plan = plan.model_copy(update={"category": "base"})
    focus, goal = None, None
    if not task.requirements.include_products and (
        task.capability == "owned_look"
        or task.capability == "product"
        and task.operation in {"search", "recommend_profile"}
    ):
        raise ReadUnavailable("unsupported", "recommendation_output_withdrawn")
    if (
        context.style_focus is not None or context.style is not None
    ) and task.capability != "style":
        raise ContractViolation("unexpected_native_style_context")
    if context.style_conditions is not None and (task.capability, task.operation) != (
        "style",
        "search",
    ):
        raise ContractViolation("unexpected_native_style_conditions")
    if context.compound is not None and task.capability != "skin":
        raise ContractViolation("unexpected_native_compound_context")
    if context.owned is not None and task.capability != "owned_look":
        raise ContractViolation("unexpected_native_owned_context")
    if context.product is not None and task.capability != "product":
        raise ContractViolation("unexpected_native_product_context")
    if task.capability == "product":
        allowed = _FILTERS | {"product_requirement"}
        if task.operation == "search":
            allowed.add("ar_option")
        if task.operation == "recommend_profile":
            allowed |= {"skin_type", "skin_goals"}
        if required - allowed:
            raise ReadUnavailable("unsupported", "product_condition_not_supported")
        if task.operation in {"compare", "ingredient_compare"} and len(products) != 2:
            raise ReadUnavailable("needs_input", "comparison_targets_required")
        if (
            task.operation not in {"search", "recommend_profile", "compare", "ingredient_compare"}
            and len(products) != 1
        ):
            raise ReadUnavailable("needs_input", "product_reference_required")
        if (
            task.operation in {"compare", "ingredient_compare"}
            and len({p.product_id for p in products}) != 2
        ):
            raise ReadUnavailable("unsupported", "same_product_option_comparison_unsupported")
        request.chat_context = (
            context.product.model_copy(deep=True)
            if context.product
            else BeautyContext(
                issued_at=int(time.time()),
                filters=filters,
                candidate_ids=[p.product_id for p in products],
                scope_ids=[p.product_id for p in products],
                selected_product_id=products[0].product_id if len(products) == 1 else None,
                shade_selections={p.product_id: p.shade_id for p in products if p.shade_id},
            )
        )
        request.chat_context.filters = filters.model_copy(deep=True)
        if context.product is not None:
            if any(p.product_id not in context.product.candidate_ids for p in products):
                raise ReadUnavailable("needs_input", "product_reference_outside_native_context")
            request.chat_context.shade_selections.update(
                {p.product_id: p.shade_id for p in products if p.shade_id is not None}
            )
        if task.operation in {"search", "recommend_profile"} and products:
            plan = plan.model_copy(update={"scope": "previous"})
            request.chat_context = BeautyContext(
                issued_at=int(time.time()),
                filters=filters,
                candidate_ids=[p.product_id for p in products],
                scope_ids=[p.product_id for p in products],
            )
        if task.operation == "recommend_profile":
            if task.recommendation_input is None:
                raise ReadUnavailable("needs_input", "profile_input_required")
            if filters.category not in {None, "skincare"}:
                raise ReadUnavailable("unsupported", "profile_category_not_supported")
            filters.category = "skincare"
    elif task.capability in {"style", "owned_look"}:
        if task.operation not in {"search", "compare"}:
            if len(looks) != 1:
                raise ReadUnavailable("needs_input", "look_reference_required")
            kind = "video" if looks[0].look_type == "style" else "catalog"
            if context.style is not None and (context.style.kind, context.style.look_id) != (
                kind,
                looks[0].look_id,
            ):
                raise ContractViolation("native_style_selection_mismatch")
            request.style_context = (
                context.style.model_copy(deep=True)
                if context.style is not None
                else StyleContext(kind=kind, look_id=looks[0].look_id)
            )
        if task.capability == "style":
            if context.style_conditions is not None:
                request.style_conditions = [
                    c.model_copy(deep=True) for c in context.style_conditions
                ]
            if required:
                raise ReadUnavailable("unsupported", "style_condition_not_supported")
            if task.operation in {"step", "advice"} and context.style_focus is None:
                raise ReadUnavailable("needs_input", "style_focus_required")
            if task.operation not in {"search", "compare"}:
                focus = context.style_focus or StyleReadFocus(operation=task.operation)
                if focus.operation != task.operation:
                    raise ContractViolation("style_operation_changed")
        else:
            if required - {
                "max_price_krw",
                "price_basis",
                "ingredient_conditions",
                "fragrance_free",
            }:
                raise ReadUnavailable("unsupported", "owned_condition_not_supported")
            if context.owned is None and task.operation == "refine_missing":
                raise ReadUnavailable("needs_input", "owned_snapshot_required")
            request._owned_look_context = (
                context.owned.model_copy(deep=True) if context.owned else None
            )
    elif task.capability == "skin":
        if required - {
            "skin_goals",
            "max_price_krw",
            "ingredient_conditions",
            "fragrance_free",
            "product_requirement",
            "category",
            "price_basis",
        }:
            raise ReadUnavailable("unsupported", "skin_condition_not_supported")
        if not values.get("skin_goals"):
            raise ReadUnavailable("needs_input", "skin_goals_required")
        if (
            values.get("category", "skincare") != "skincare"
            or values.get("price_basis", "collected_snapshot") != "collected_snapshot"
        ):
            raise ReadUnavailable("unsupported", "skin_catalog_scope_not_supported")
        ingredients = values.get("ingredient_conditions", [])
        if (
            any(c["operator"] != "excludes" for c in ingredients)
            or values.get("skin_type") is not None
        ):
            raise ReadUnavailable("unsupported", "skin_input_not_supported_by_native_workflow")
        goal = CompoundGoal(
            goals=values["skin_goals"],
            max_price_krw=values.get("max_price_krw"),
            excluded_ingredients=[c["ingredient_name"] for c in ingredients],
            fragrance_free=values.get("fragrance_free", False),
            wants_knowledge=task.requirements.include_explanation,
            wants_products=task.requirements.include_products,
        )
    elif required:
        raise ReadUnavailable("unsupported", "condition_not_supported_by_read")
    return CompiledRead(request, plan, filters, products, focus, goal)


def _selected_memories(execution, runtime):
    selected = execution.input.memory_selection
    rows = {m.id: m for m in runtime.memories or ()}
    if len(rows) != len(runtime.memories or ()):
        raise ContractViolation("duplicate_runtime_memories")
    result = []
    for selection in selected:
        row = rows.get(selection.memory_id)
        if (
            row is None
            or row.version != selection.version
            or row.structured is None
            or row.structured.key != selection.key
            or row.structured.context is not None
        ):
            raise ContractViolation("runtime_memory_snapshot_changed")
        value = (
            row.structured.value["type"] if selection.key == "skin.type" else row.structured.value
        )
        if fingerprint(value) != selection.value_fingerprint:
            raise ContractViolation("runtime_memory_snapshot_changed")
        if selection.key == "makeup.color" and value != {
            "area": selection.area,
            "family": selection.family,
        }:
            raise ContractViolation("runtime_memory_snapshot_changed")
        result.append(replace(row, structured=row.structured.model_copy(deep=True)))
    return tuple(result)


async def _enriched_option_search(catalog, request):
    """Add bounded same-product facts; retain the untouched HTTP result in observations."""
    result = await catalog.search_options(request)
    if result.status == "ERROR" or result.checked_scope.stopped_reason == "INGREDIENT_CONFIRMATION":
        return result
    result = result.model_copy(deep=True)
    products = {p.id: p for p in result.products}
    identities = list(
        dict.fromkeys(
            i.product_id
            for i in result.items
            if i.group != "EXCLUDED"
            and any(c.condition == "identity" and c.verdict == "MATCH" for c in i.checks)
        )
    )[:6]
    for product_id in identities:
        if len(products) >= 6:
            break
        if product_id not in products:
            product = await catalog.get_product(product_id)
            if product is not None and product.id == product_id:
                products[product_id] = product
    items = []
    for item in result.items:
        product = products.get(item.product_id)
        identity = any(c.condition == "identity" and c.verdict == "MATCH" for c in item.checks)
        checks = []
        for check in item.checks:
            if (
                identity
                and product is not None
                and check.condition == "texture"
                and check.verdict == "UNKNOWN"
                and check.reason == "option_texture_unverified"
                and request.texture is not None
                and check.texture_code == request.texture
                and product.texture == request.texture
                and check.source_ref
                and check.source_version
            ):
                check = check.model_copy(
                    update={
                        "verdict": "MATCH",
                        "reason": "registered_attribute_user_approved_policy",
                        "source_ref": f"/api/products/{product.id}",
                        "source_version": fingerprint(product),
                        "limitations": [],
                    }
                )
            checks.append(check)
        verdicts = {c.verdict for c in checks}
        group = (
            "EXCLUDED"
            if "NOT_MATCH" in verdicts
            else ("ELIGIBLE" if verdicts == {"MATCH"} else "REFERENCE_ONLY")
        )
        items.append(
            type(item).model_validate(
                {
                    **item.model_dump(),
                    "checks": checks,
                    "group": group,
                }
            )
        )
    return OptionSearchResponse.model_validate(
        {
            **result.model_dump(),
            "items": items,
            "products": list(products.values())[:6],
        }
    )


def _swatch_lightness(hex_value):
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", hex_value):
        return None
    rgb = [int(hex_value[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    linear = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in rgb]
    return sum(v * weight for v, weight in zip(linear, (0.2126, 0.7152, 0.0722), strict=True))


async def _try_on_options(catalog, result, requirement):
    products = {p.id: p for p in result.products}
    choices = []
    for item in result.items:
        product = products.get(item.product_id)
        if product is None or item.group != "ELIGIBLE":
            continue
        shade = next((shade for shade in product.shades if shade.id == item.shade_id), None)
        if shade is None or (
            requirement.color_family is not None and shade.color_family != requirement.color_family
        ):
            continue
        lightness = (
            _swatch_lightness(shade.hex)
            if "placeholder" not in (shade.measure_method, shade.color_source)
            else None
        )
        if requirement.prefer_lighter and lightness is None:
            continue
        choices.append((item, shade, lightness))
    if requirement.prefer_lighter:
        choices.sort(key=lambda entry: entry[2], reverse=True)
    verified = {}
    for item, shade, _ in choices[:12]:
        if item.product_id in verified:
            continue
        try:
            option = await catalog.get_product_option(item.product_id, item.option_id)
        except UpstreamError:
            continue
        if option is None or (option.product_id, option.option_id, option.ar_shade_id) != (
            item.product_id,
            item.option_id,
            shade.id,
        ):
            continue
        reference = f"/api/products/{item.product_id}/options/{item.option_id}"
        check = OptionCheck(
            condition="ar_option",
            verdict="MATCH",
            reason="registered_try_on_shade",
            source_ref=reference,
            source_version=fingerprint((option, shade)),
        )
        verified[item.product_id] = (
            item.model_copy(update={"checks": [*item.checks, check]}),
            products[item.product_id].model_copy(update={"shades": [shade]}),
        )
        if len(verified) == (requirement.limit or 6):
            break
    items = [entry[0] for entry in verified.values()]
    return result.model_copy(
        update={
            "items": items,
            "products": [entry[1] for entry in verified.values()],
            "excluded_count": 0,
            "omitted_count": result.omitted_count + len(result.items) - len(items),
            "status": "PARTIAL",
        }
    )


async def _dispatch(execution, compiled, runtime, observations):
    task, context = execution.input.task, execution.input.native_context
    request = compiled.request
    request._consultation_memories = _selected_memories(execution, runtime)
    if (
        any(n.key == "makeup.color" for n in task.memory_needs)
        and not request._consultation_memories
        and not ignores_memory(request.message)
    ):
        return ChatResponse(
            answer={
                "ko": "저장된 색상 취향이 없어요. 선호하는 색상을 알려주시면 맞춰 추천할게요.",
                "en": "There is no saved color preference. Which colors do you prefer?",
                "ja": "保存された色の好みがありません。好きな色を教えてください。",
                "zh": "没有已保存的颜色偏好。请告诉我您喜欢的颜色。",
            }[request.locale],
            products=[],
            result_type="clarification",
        )
    catalog = (
        ReadClient(runtime.catalog, execution, _CATALOG_READS, observations)
        if runtime.catalog
        else None
    )
    skincare = (
        ReadClient(runtime.skincare, execution, {"recommend"}, observations)
        if runtime.skincare
        else None
    )
    model = ReadModel(runtime.llm, execution, runtime.model_accounting)
    knowledge = None
    if (
        get_settings().g5_enabled
        and runtime.knowledge is not None
        and runtime.knowledge_accounting
        and runtime.embedding_accounting
    ):
        call = partial(metered_call, execution)
        knowledge = KnowledgeService(
            KnowledgeReads(runtime.knowledge.retrieval, call, runtime.embedding_accounting),
            KnowledgeModel(runtime.knowledge.model, call, runtime.knowledge_accounting),
        )
    if task.capability == "general":
        if not model.configured:
            raise ReadUnavailable("error", "model_accounting_unavailable")
        return ChatResponse(
            answer=await explain_general_question(request, model, with_products=False), products=[]
        )
    if task.capability == "knowledge":
        if knowledge is None:
            raise ReadUnavailable("error", "knowledge_accounting_unavailable")
        reference = execution.input.bound_values.get("referenceContext", {})
        if "recipe" in execution.input.bound_values:
            reference = {"styleRecipe": execution.input.bound_values["recipe"]}
        consultation = await knowledge.consult(
            request.message,
            prior_user_context=json.dumps(reference, ensure_ascii=False) if reference else "",
        )
        return ChatResponse(answer=consultation.answer, products=[], knowledge=consultation.reply)
    if catalog is None:
        raise ReadUnavailable("error", "catalog_unavailable")
    if task.capability == "product":
        product_catalog = catalog
        ar_option = next(
            (
                ArOptionRequirement.model_validate(c.value)
                for c in task.effective_conditions
                if c.field == "ar_option"
            ),
            None,
        )
        quality_checks, fact_scope = {}, None
        scoped_profile = task.operation == "recommend_profile" and bool(compiled.products)
        profile_ids = list(dict.fromkeys(p.product_id for p in compiled.products))
        scoped_catalog = (
            get_settings().g5_enabled
            and get_settings().g5_internal_token
            and getattr(runtime.catalog, "supports_product_facts", False) is True
        )
        if scoped_profile and not scoped_catalog:
            raise ReadUnavailable("unsupported", "bounded_profile_catalog_unavailable")
        literal_kind = (
            request._product_requirement.name_term if request._product_requirement else None
        )
        if (
            task.operation == "recommend_profile"
            and (literal_kind or scoped_profile)
            and scoped_catalog
        ):

            async def scoped_recommend(body):
                facts = await catalog.search_product_facts(
                    {
                        "category": "skincare",
                        "query": literal_kind or "",
                        "limit": 6,
                        "skincare": body,
                        **({"productIds": profile_ids} if scoped_profile else {}),
                    }
                )
                result = SkincareRecommendation.model_validate(facts.recommendation)
                if scoped_profile and any(
                    match.product.id not in profile_ids
                    for group in [
                        result.overall_top10,
                        *result.by_concern.values(),
                        result.balance_matches or [],
                    ]
                    for match in group
                ):
                    raise ReadUnavailable("error", "profile_result_outside_scope")
                return result

            skincare = ReadClient(
                SkincareRecommendationTool(SimpleNamespace(recommend=scoped_recommend)),
                execution,
                {"recommend"},
                observations,
            )
        if (
            (task.operation == "search" or scoped_profile)
            and task.unresolved_requirements
            and compiled.filters.category
            and getattr(runtime.catalog, "supports_product_facts", False) is True
        ):
            try:
                facts = await catalog.search_product_facts(
                    {
                        "category": compiled.filters.category,
                        "productType": compiled.filters.product_type,
                        "query": compiled.filters.query
                        or (
                            task.recommendation_input.product_requirement.name_term
                            if task.recommendation_input
                            and task.recommendation_input.product_requirement
                            else request._product_requirement.name_term
                            if request._product_requirement
                            else ""
                        )
                        or "",
                        "maxPriceKRW": compiled.filters.max_price_krw
                        if compiled.filters.price_basis in {None, "catalog_reference"}
                        else None,
                        "productIds": request.chat_context.candidate_ids
                        if compiled.plan.scope == "previous" and request.chat_context
                        else None,
                        "limit": 6,
                    }
                )
                allowed_fact_ids = (
                    profile_ids
                    if scoped_profile
                    else request.chat_context.candidate_ids
                    if compiled.plan.scope == "previous" and request.chat_context
                    else None
                )
                if allowed_fact_ids is not None and any(
                    row.product.id not in allowed_fact_ids for row in facts.products
                ):
                    raise ReadUnavailable("error", "profile_review_outside_scope")
                if facts.products:
                    quality_checks = await assess_product_qualities(
                        model,
                        task.unresolved_requirements,
                        facts,
                    )
                    fact_scope = (
                        profile_ids
                        if scoped_profile
                        else [row.product.id for row in facts.products]
                    )
                observations.append(("product_quality_checks", (), {}, quality_checks))
            except (UpstreamError, ValidationError, ContractViolation):
                # Keep the requirement pending; an unavailable review never becomes a match.
                quality_checks, fact_scope = {}, None
        if task.operation in {"search", "recommend_profile"}:

            async def search_options(value):
                if fact_scope is not None:
                    allowed = set(value.product_ids) if value.product_ids is not None else None
                    value = value.model_copy(
                        update={
                            "product_ids": [
                                pid for pid in fact_scope if allowed is None or pid in allowed
                            ]
                        }
                    )
                preferred = []
                memory = None
                if (
                    value.product_ids is None
                    and value.option_scope is None
                    and compiled.plan.scope == "catalog"
                    and has_catalog_color_preference(request)
                ):
                    memory = _color_preference(request, value.category, normalize(request.message))
                    if memory is not None:
                        candidates = await catalog.search_products(
                            category=value.category,
                            q=value.query or "",
                        )
                        candidates, _, _ = inspect_candidates(
                            candidates,
                            request._product_requirement or ProductRequirement(),
                        )
                        preferred = [
                            p
                            for p in candidates
                            if p.category == value.category
                            and _matching_color_shade(
                                p,
                                memory.structured.value["family"],
                            )
                        ]
                        preferred.sort(
                            key=lambda p: (
                                value.max_price_krw is not None
                                and (p.price_krw <= 0 or p.price_krw > value.max_price_krw),
                            )
                        )
                narrowed = (
                    value.model_copy(
                        update={
                            "product_ids": list(dict.fromkeys(p.id for p in preferred))[:6],
                        }
                    )
                    if preferred
                    else value
                )
                result = await _enriched_option_search(catalog, narrowed)
                if preferred:
                    eligible = {
                        (i.product_id, i.shade_id) for i in result.items if i.group == "ELIGIBLE"
                    }
                    matches = any(
                        _matching_color_shade(
                            p.model_copy(
                                update={"shades": [s for s in p.shades if (p.id, s.id) in eligible]}
                            ),
                            memory.structured.value["family"],
                        )
                        for p in result.products
                    )
                    observations.append(
                        (
                            "color_preference_scope",
                            (),
                            {},
                            {
                                "productIds": narrowed.product_ids,
                                "eligibleColorObserved": matches,
                                "fallback": not matches,
                            },
                        )
                    )
                    if not matches:
                        result = await _enriched_option_search(catalog, value)
                if ar_option is not None:
                    result = await _try_on_options(catalog, result, ar_option)
                if task.unresolved_requirements:
                    items = []
                    for item in result.items:
                        checks = [
                            *item.checks,
                            *[
                                quality_checks.get(
                                    (item.product_id, requirement.requirement_id),
                                    OptionCheck(
                                        condition="quality:" + requirement.requirement_id,
                                        verdict="UNKNOWN",
                                        reason="review_property_unresolved",
                                    ),
                                )
                                for requirement in task.unresolved_requirements
                            ],
                        ]
                        verdicts = {c.verdict for c in checks}
                        group = (
                            "EXCLUDED"
                            if "NOT_MATCH" in verdicts
                            else ("ELIGIBLE" if verdicts == {"MATCH"} else "REFERENCE_ONLY")
                        )
                        items.append(
                            type(item).model_validate(
                                {
                                    **item.model_dump(),
                                    "checks": checks,
                                    "group": group,
                                }
                            )
                        )
                    result = result.model_copy(
                        update={
                            "items": items,
                            "status": "PARTIAL" if fact_scope is not None else result.status,
                        }
                    )
                return result

            product_catalog = SimpleNamespace(search_options=search_options)
        reply = await execute_product_read(
            request,
            task.operation,
            compiled.plan,
            product_catalog,
            compiled.filters,
            compiled.products,
            skincare=skincare,
            recommendation=task.recommendation_input,
        )
        if task.operation == "compare" and compiled.filters.price_basis == "catalog_reference":
            rows, _ = _catalog_rows(observations)
            compared = [rows[card.id] for card in reply.products if card.id in rows]
            if len(compared) == 2 and all(
                p.price_krw > 0 and p.price_evidence != "synthetic-price" for p in compared
            ):
                difference = abs(compared[0].price_krw - compared[1].price_krw)
                line = {
                    "ko": f"앱 등록 가격 차이는 {difference:,}원입니다.",
                    "en": f"The catalog reference prices differ by KRW {difference:,}.",
                    "ja": f"アプリ登録価格の差は{difference:,}ウォンです。",
                    "zh": f"应用登记价格相差{difference:,}韩元。",
                }[request.locale]
                reply.answer = f"{reply.answer}\n\n{line}"
        return reply
    if task.capability == "style":
        if task.operation in {"search", "compare"}:
            search_catalog = catalog
            if getattr(runtime.catalog, "supports_celebrity_looks", False) is True:
                search_catalog = SimpleNamespace(
                    fetch_looks=catalog.fetch_looks,
                    fetch_style_looks=catalog.fetch_consultation_style_looks,
                    fetch_look_tags=catalog.fetch_look_tags,
                )
            references = [
                StyleCandidateRef(
                    kind="video" if r.entity.look_type == "style" else "catalog",
                    look_id=r.entity.look_id,
                )
                for r in task.references
                if r.entity.kind == "look"
            ]
            if task.operation == "compare" and len(references) < 2:
                raise ReadUnavailable("needs_input", "look_comparison_targets_required")
            return await search_style(
                request,
                search_catalog,
                _StyleSelectionOnly(model),
                bound_comparison=references if task.operation == "compare" else None,
            )
        response, tool = await execute_style(request, catalog, focus=compiled.focus)
        response.tool_result = tool
        return response
    if task.capability == "skin":
        if not get_settings().g8_enabled or request.locale != "ko":
            raise ReadUnavailable("unsupported", "g8_disabled")
        if skincare is None or compiled.goal.wants_knowledge and knowledge is None:
            raise ReadUnavailable("error", "skin_specialist_unavailable")

        async def unavailable_research(question, **kwargs):
            return Consultation(
                KnowledgeReply(status="error", limitations=_NOTICE[source_locale]["error"]), {}
            )

        source_locale = execution.input.locale
        return await run_compound(
            compiled.goal,
            request.message,
            skincare,
            catalog,
            previous=context.compound,
            # A prior ranking is not fresh V4 evidence for this outer execution contract.
            reuse_candidates=False,
            deadline=execution.budget.deadline,
            llm=model,
            product_requirement=request._product_requirement,
            knowledge_action="clear"
            if "ingredient_conditions" in task.cleared_condition_fields
            else "keep",
            researcher=knowledge.consult if knowledge else unavailable_research,
            read_retries=0,
        )
    if task.capability == "owned_look":
        if not get_settings().g8_enabled or request.locale != "ko":
            raise ReadUnavailable("unsupported", "owned_feature_or_locale_unavailable")
        lease = runtime.g7_execution
        scope = execution.authority.scope
        if runtime.memories is None or lease is None or scope.conversation_id is None:
            raise ReadUnavailable("needs_input", "owned_permission_snapshot_required")
        if (getattr(lease, "request_id", None), getattr(lease, "conversation_id", None)) != (
            scope.request_id,
            scope.conversation_id,
        ) or scope.principal_key != "user:" + str(getattr(lease, "owner_id", "")):
            raise ContractViolation("g7_execution_scope_mismatch")
        request.structured_memory = True
        request._g7_execution = lease
        return await execute_owned_look(
            request,
            catalog,
            prepared=request._owned_look_context,
            show_guidance=context.show_guidance,
            prepared_read=True,
            declaration_changes=task.owned_changes,
            read_filters=OwnedLookFilters.model_validate(
                {
                    c.field: c.value
                    for c in task.effective_conditions
                    if c.field
                    in {"max_price_krw", "price_basis", "ingredient_conditions", "fragrance_free"}
                }
            ),
        )
    raise ReadUnavailable("unsupported", "specialist_operation_not_supported")


def _failure(execution, outcome, code, payload=None):
    request = execution.request
    question = _NOTICE[execution.input.locale][outcome]
    return SpecialistResult(
        **request.model_dump(exclude={"requires_success"}),
        family="independent",
        status=_STATUS[outcome],
        outcome=outcome,
        payload=payload
        or ChatResponse(
            answer=question,
            products=[],
            result_type="clarification" if outcome == "needs_input" else None,
        ),
        bindings=list(execution.input.bindings),
        limitations=[code],
        reason=code,
        missing_inputs=[
            TaskInputNeed(
                key="consent" if code == "owned_permission_snapshot_required" else "selection",
                question=question,
            )
        ]
        if outcome == "needs_input"
        else [],
    )


async def execute_specialist_read(
    execution: ExecutionEnvelope, runtime: SpecialistRuntime, *, capture=None
):
    """One guarded attempt. The owning executor decides recovery and the sole final store."""
    await guard_execution(execution)
    try:
        compiled = compile_consultation_task_input(execution)
    except ReadUnavailable as unavailable:
        failure = _failure(execution, unavailable.outcome, unavailable.code)

        async def blocked(request, budget):
            return failure

        return await execute_read(execution, blocked)
    observations = []

    async def read(request, budget):
        try:
            payload = await _dispatch(execution, compiled, runtime, observations)
        except ReadUnavailable as unavailable:
            return _failure(execution, unavailable.outcome, unavailable.code)
        except (ApiError, UpstreamError, TimeoutError, ValidationError) as exc:
            if isinstance(exc, ApiError) and exc.code == "request_interrupted":
                raise
            return _failure(execution, "error", "specialist_read_unavailable")
        if payload is None:
            return _failure(execution, "needs_input", "native_input_or_evidence_required")
        _selected_memories(execution, runtime)
        return adapt_native_read_result(execution, compiled, payload, observations)

    accepted = await execute_read(execution, read)
    if capture is not None:
        payload = accepted.result.payload
        allowed = {p.id for p in payload.products}
        allowed.update(p.product_id for p in bound_product_references(execution.input))
        allowed.update(r.product_id for r in accepted.result.display.reference_only)
        products = {
            key: value for key, value in _catalog_rows(observations)[0].items() if key in allowed
        }
        capture(
            {
                "result_fingerprint": accepted.result_fingerprint,
                "catalog_products": json_value(list(products.values())),
                "catalog_looks": [
                    {"id": value.id, "title": value.title, "source": value.video_url}
                    for method, _args, _kwargs, rows in observations
                    if method in {"fetch_style_looks", "fetch_consultation_style_looks"}
                    for value in rows
                    if any(c.look_id == value.id for c in payload.style_candidates or [])
                ],
                "ingredient_resolutions": [
                    r.model_dump(mode="json", by_alias=True)
                    for method, _args, _kwargs, value in observations
                    if method == "search_options"
                    for r in value.ingredient_resolutions
                ],
                "product_review_facts": [
                    f.model_dump(mode="json", by_alias=True)
                    for method, _args, _kwargs, value in observations
                    if method == "search_product_facts"
                    for row in value.products
                    if row.product.id in allowed
                    for f in row.facts
                ],
                "skincare_reasons": [
                    {
                        "productId": match.product.id,
                        "optionId": match.option_id,
                        "reasons": json_value(match.reasons),
                        "dataVersion": value.data_version,
                    }
                    for method, _args, _kwargs, value in observations
                    if method == "recommend" and isinstance(value, SkincareRecommendation)
                    for match in value.overall_top10
                    if match.product.id in allowed
                ],
                "specialist_guidance": payload.answer
                if (
                    accepted.result.outcome in {"fulfilled", "partial"}
                    or execution.input.task.capability == "owned_look"
                    and accepted.result.outcome == "needs_input"
                )
                and (
                    execution.input.task.capability == "general"
                    or execution.input.task.capability == "owned_look"
                    and execution.input.native_context.show_guidance
                    or execution.input.task.capability == "style"
                    and execution.input.task.operation in {"guide", "step", "advice"}
                    and payload.style_recipe is not None
                )
                else None,
            }
        )
    return accepted


def _catalog_rows(observations):
    products, recommendations = {}, []
    for _method, args, _kwargs, result in observations:
        if isinstance(result, OptionSearchResponse):
            products.update((p.id, p) for p in result.products)
        elif isinstance(result, CatalogProductFactResponse):
            products.update((row.product.id, row.product) for row in result.products)
        elif isinstance(result, SkincareRecommendation):
            products.update((m.product.id, m.product) for m in result.overall_top10)
            recommendations.append((args[0], result))
        else:
            for row in result if isinstance(result, list) else [result]:
                if hasattr(row, "shades") and hasattr(row, "category"):
                    products[row.id] = row
    return products, recommendations


def _condition_evidence(condition, reference, item, product, recommendations, expected_price_basis):
    field, value = condition.field, condition.value
    checks = []
    source_ref = f"/api/products/{reference.product_id}" if product else None
    source_version = fingerprint(product) if product else None
    matches = (
        field == "category"
        and product is not None
        and product.category == value
        or field == "query"
        and product is not None
        and value.casefold() in f"{product.brand} {product.name_ko or product.name}".casefold()
        or field == "product_type"
        and item.product_type == value
        or field == "product_requirement"
        and product is not None
        and bool(inspect_candidates([product], ProductRequirement.model_validate(value))[0])
    )
    if matches:
        if field == "product_type":
            source_ref = f"/api/products/{reference.product_id}/options/{reference.option_id}"
            source_version = item.source_version
        checks = [
            OptionCheck(
                condition=field,
                verdict="MATCH",
                reason="catalog_fact_matches",
                source_ref=source_ref,
                source_version=source_version,
            )
        ]
    elif field in {"max_price_krw", "price_basis"}:
        price = item.price
        if (
            price
            and (item.product_id, item.option_id) == (reference.product_id, reference.option_id)
            and option_price_matches_basis(item, expected_price_basis)
            and (
                price.amount_krw <= value
                if field == "max_price_krw"
                else price.requested_basis == value
            )
        ):
            checks = [
                OptionCheck(
                    condition="price",
                    verdict="MATCH",
                    reason="native_price_matches",
                    source_ref=price.source_ref,
                    source_version=price.source_version,
                )
            ]
    elif field == "ingredient_conditions":
        for required in value:
            found = [
                c
                for c in item.checks
                if c.condition == "ingredient"
                and c.verdict == "MATCH"
                and normalized_ingredient(c.ingredient_name or "")
                == normalized_ingredient(required["ingredient_name"])
                and c.operator == required["operator"]
            ]
            if not found:
                return []
            checks.extend(found)
    elif field in {"texture", "fragrance_free", "moisturizing", "ar_option"}:
        checks = [c for c in item.checks if c.condition == field and c.verdict == "MATCH"]
        if field == "moisturizing" and not checks:
            for supplied, recommendation in recommendations:
                profile_basis = (
                    supplied.intent_mode == "profile_only" and supplied.skin_type == "dry"
                )
                if not recommendation.data_version or not (
                    "dryness" in supplied.goals or profile_basis
                ):
                    continue
                candidate = next(
                    (
                        m
                        for m in recommendation.overall_top10
                        if (m.product.id, m.option_id)
                        == (reference.product_id, reference.option_id)
                    ),
                    None,
                )
                if candidate and any(
                    r.goal == "dryness"
                    and r.ingredient_codes
                    and ("skinProfile" if profile_basis else "conversation") in r.sources
                    for r in candidate.reasons
                ):
                    checks = [
                        OptionCheck(
                            condition=field,
                            verdict="MATCH",
                            reason="dryness_ingredient_function_basis",
                            source_ref="/api/recommendations/skincare/v4",
                            source_version=recommendation.data_version,
                        )
                    ]
                    break
    elif field in {"skin_goals", "skin_type"}:
        for supplied, recommendation in recommendations:
            candidate = next(
                (
                    m
                    for m in recommendation.overall_top10
                    if (m.product.id, m.option_id) == (reference.product_id, reference.option_id)
                ),
                None,
            )
            if not candidate or not recommendation.data_version:
                continue
            goals = {r.goal for r in candidate.reasons if "conversation" in r.sources}
            matched = (
                bool(set(value) & goals) and set(supplied.goals) == set(value)
                if field == "skin_goals"
                else supplied.skin_type == value
                and any(
                    r.goal == {"dry": "dryness", "oily": "oiliness"}.get(value)
                    and "skinProfile" in r.sources
                    for r in candidate.reasons
                )
            )
            if matched:
                checks = [
                    OptionCheck(
                        condition=field,
                        verdict="MATCH",
                        reason="native_recommendation_input_applied",
                        source_ref="/api/recommendations/skincare/v4",
                        source_version=recommendation.data_version,
                    )
                ]
                break
    return [c for c in checks if c.source_ref and c.source_version]


def adapt_native_read_result(execution, compiled, original, observations):
    """Keep native plan IDs in their records; the outer task has its own identity and proof."""
    payload = original.model_copy(deep=True)
    validate_results(payload._task_results)
    task, native = execution.input.task, execution.request
    provenance, evidence = {}, []

    def source(kind, ref, version):
        identifier = "read-" + fingerprint([kind, ref, version])[:24]
        provenance[identifier] = Provenance(
            id=identifier, source_kind=kind, source_ref=ref, source_version=version
        )
        return identifier

    for method, args, _kwargs, result in observations:
        if method == "get_style_look" and result is not None:
            source(
                "registered_metadata",
                getattr(result, "video_url", None) or f"/api/looks/{args[1]}",
                fingerprint(result),
            )
        elif method == "search_options":
            source("catalog_api", "/api/catalog/options/search", fingerprint(result))
        elif method == "search_product_facts":
            for row in result.products:
                for fact in row.facts:
                    source("catalog_api", fact.source, fact.source_version)
        elif method == "recommend" and isinstance(result, SkincareRecommendation):
            if result.data_version:
                source("catalog_api", "/api/recommendations/skincare/v4", result.data_version)
        elif method in {"fetch_style_looks", "fetch_looks"}:
            source(
                "registered_metadata",
                "/api/style-looks" if method == "fetch_style_looks" else "/api/looks",
                fingerprint(result),
            )
        elif method == "fetch_consultation_style_looks":
            source(
                "registered_metadata",
                "catalog:style-and-celebrity-video-registry",
                fingerprint(result),
            )
        elif method == "fetch_look_tags":
            source("catalog_api", "/api/look-consult/look-tags", fingerprint(result))
        elif method == "get_product" and result is not None:
            source("catalog_api", f"/api/products/{args[0]}", fingerprint(result))
        elif (
            method == "get_ingredients"
            and result.verified
            and result.source
            and result.source_version
        ):
            source("catalog_api", result.source, result.source_version)
    recipe = payload.style_recipe
    if recipe and recipe.review_status == "verified" and recipe.evidence_id:
        source("reviewed_recipe", recipe.source, recipe.recipe_version)
    if (
        task.capability == "general"
        or task.capability == "style"
        and compiled.focus
        and compiled.focus.allow_general
    ):
        source(
            "general_guidance",
            "general-guidance",
            fingerprint(GUIDANCE_ONLY_SYSTEM_PROMPT)
            if task.capability == "general"
            else fingerprint([compiled.focus, payload.answer]),
        )
    if payload.knowledge:
        for item in payload.knowledge.evidence:
            source("knowledge", item.chunk_id, item.source_version or fingerprint(item))
    products, recommendations = _catalog_rows(observations)
    items = (
        list(payload.option_search.items)
        if payload.option_search
        else [o.verification for o in payload.compound.options if o.verification]
        if payload.compound
        else [i for b in payload.owned_look_options.batches for i in b.items]
        if payload.owned_look_options
        else []
    )
    eligible, references, excluded = [], [], []
    replacements, unproven = {}, False
    recommendation = (
        task.capability in {"product", "skin", "owned_look"}
        and task.operation
        not in {"detail", "price", "compare", "ingredient_check", "ingredient_compare"}
        and task.requirements.include_products
    )
    required = [
        c
        for c in task.effective_conditions
        if c.strength == "required"
        and not (c.field in {"fragrance_free", "moisturizing"} and c.value is False)
    ]
    for item in items if recommendation else []:
        reference = ProductReference(
            product_id=item.product_id, option_id=item.option_id, shade_id=item.shade_id
        )
        group = item.group
        if group in {"ELIGIBLE", "REFERENCE_ONLY"}:
            for condition in required:
                checks = _condition_evidence(
                    condition,
                    reference,
                    item,
                    products.get(item.product_id),
                    recommendations,
                    compiled.filters.price_basis
                    or (
                        "collected_snapshot"
                        if task.capability in {"skin", "owned_look"}
                        else "catalog_reference"
                    ),
                )
                if not checks:
                    if group == "ELIGIBLE":
                        group, unproven = "REFERENCE_ONLY", True
                    continue
                for check in checks:
                    ref_id = source("catalog_api", check.source_ref, check.source_version)
                    evidence.append(
                        ConditionEvidence(
                            field=condition.field,
                            value_fingerprint=fingerprint(condition.value),
                            subject=reference,
                            check=check.model_copy(update={"evidence_id": ref_id}),
                        )
                    )
        if group != item.group:
            replacements[(item.product_id, item.option_id, item.shade_id)] = item.model_copy(
                update={
                    "group": group,
                    "checks": [
                        *item.checks,
                        OptionCheck(
                            condition="required_contract",
                            verdict="UNKNOWN",
                            reason="required_condition_unverified",
                        ),
                    ],
                }
            )
        {"ELIGIBLE": eligible, "REFERENCE_ONLY": references, "EXCLUDED": excluded}[group].append(
            reference
        )
    if recommendation and task.capability == "owned_look" and not items and not required:
        for card in payload.products:
            links = (
                [p for p in recipe.products if p.product_id == card.id and p.catalog_valid]
                if recipe
                else []
            )
            if len(links) == 1:
                eligible.append(
                    ProductReference(
                        product_id=card.id, option_id=links[0].option_id, shade_id=links[0].shade_id
                    )
                )
            else:
                references.append(ProductReference(product_id=card.id))
    if recommendation:
        allowed = {r.product_id for r in eligible}
        payload.products = [p for p in payload.products if p.id in allowed]
        if payload.option_search:
            payload.option_search.items = [
                replacements.get((i.product_id, i.option_id, i.shade_id), i)
                for i in payload.option_search.items
            ]
            payload.option_search.products = [
                p for p in payload.option_search.products if p.id in allowed
            ]
            if unproven:
                payload.option_search.status = "PARTIAL"
        if payload.compound:
            for option in payload.compound.options:
                changed = replacements.get(
                    (option.candidate.product_id, option.candidate.option_id, None)
                )
                if changed:
                    option.verification, option.outcome, option.reason = (
                        changed,
                        "unknown",
                        "required_condition_unverified",
                    )
        if unproven:
            prefix = (
                Consultation(payload.knowledge, {}).answer + "\n\n"
                if payload.knowledge and task.requirements.include_explanation
                else ""
            )
            payload.answer = prefix + _NOTICE[execution.input.locale]["unsupported"]
            payload._consultation_answer = None
    requested = []
    if not recommendation and task.capability == "product":
        card_ids = {p.id for p in payload.products}
        requested = [r for r in compiled.products if r.product_id in card_ids]
    elif task.capability == "style" and task.operation == "registered_products":
        requested = [ProductReference(product_id=p.id) for p in payload.products]
    ingredient_verdicts = (
        [
            ingredient_condition_verdict(item, condition)
            for item in payload.ingredient_results or []
            if item.reason not in {"shade_required", "no_registered_shades"}
            for condition in item.conditions
        ]
        if task.operation in {"ingredient_check", "ingredient_compare"}
        else []
    )
    unresolved_ingredients = [v for v in ingredient_verdicts if v in {"UNKNOWN", "ERROR"}]
    if (
        task.operation in {"ingredient_check", "ingredient_compare"}
        and payload.ingredient_results
        and ingredient_verdicts
        and all(item.verified for item in payload.ingredient_results)
        and not unresolved_ingredients
        and payload.result_type == "clarification"
    ):
        # A confirmed negative answers a factual question; it need not satisfy a search filter.
        payload.result_type = "product_detail"
    if unresolved_ingredients:
        outcome = (
            "error"
            if "ERROR" in unresolved_ingredients
            else "partial"
            if all(i.verified for i in payload.ingredient_results)
            else "unknown"
        )
        reason = "ingredient_predicate_unresolved"
    elif payload.result_type == "clarification" or payload.style_status == "clarification":
        outcome, reason = "needs_input", "native_clarification"
    elif (
        payload.style_status == "error"
        or payload.knowledge
        and payload.knowledge.status == "error"
        or payload.option_search
        and payload.option_search.status == "ERROR"
    ):
        outcome, reason = "error", "native_read_error"
    elif (
        unproven
        or references
        or payload.option_search
        and payload.option_search.status == "PARTIAL"
        or payload.knowledge
        and payload.knowledge.status in {"partial", "insufficient_evidence"}
        or payload.compound
        and (
            payload.compound.limitations
            or any(o.outcome in {"unknown", "failed"} for o in payload.compound.options)
        )
    ):
        outcome, reason = "partial", "native_evidence_incomplete"
    elif (
        task.capability == "style"
        and task.operation == "search"
        and any(c.match_type == "related" for c in payload.style_candidates or [])
    ):
        outcome, reason = "partial", "style_related_reference_unverified"
    elif (
        task.capability == "style"
        and task.operation == "search"
        and payload.style_status == "not_found"
        and payload.style_candidates == []
    ):
        outcome, reason = "partial", "style_metadata_no_verified_match"
    elif (
        task.capability == "style"
        and task.operation in {"guide", "step"}
        and recipe
        and recipe.review_status != "verified"
    ):
        outcome, reason = "partial", "source_recipe_unverified"
    elif payload._owned_look_outcome is not None:
        outcome = {
            "completed": "fulfilled",
            "partial": "partial",
            "waiting_user": "needs_input",
            "failed": "error",
        }[payload._owned_look_outcome.status]
        reason = "owned_native_" + payload._owned_look_outcome.status
    elif recommendation and not eligible:
        outcome, reason = "unknown", "candidate_scope_not_proven_complete"
    elif task.operation in {"ingredient_check", "ingredient_compare"} and (
        not payload.ingredient_results or any(not i.verified for i in payload.ingredient_results)
    ):
        outcome, reason = "unknown", "ingredient_evidence_unverified"
    elif task.operation == "price" and (
        compiled.filters.price_basis == "current_offer"
        or payload.option_search
        and any(
            i.price is None or not option_price_matches_basis(i, i.price.requested_basis)
            for i in payload.option_search.items
        )
    ):
        outcome, reason = "partial", "requested_price_basis_unverified"
    else:
        outcome, reason = "fulfilled", None
    if task.unresolved_requirements and outcome in {"fulfilled", "no_match"}:
        outcome, reason = "partial", "unresolved_user_requirements"
    if (
        task.operation in {"ingredient_check", "ingredient_compare"}
        and outcome in {"partial", "unknown", "error"}
        and payload.result_type == "clarification"
    ):
        payload.result_type = "product_detail" if payload.ingredient_results else "empty"
    search = payload.option_search
    coverage = (
        ResultCoverage(
            scope_fingerprint=execution.input_fingerprint,
            complete=(
                search.status == "SUCCESS"
                and search.checked_scope.exhaustive
                and not search.checked_scope.errors
                and not search.checked_scope.unidentified_options
                and search.checked_scope.checked_options == search.checked_scope.candidate_options
                and search.checked_scope.stopped_reason == "COMPLETE"
            ),
            native=search.checked_scope,
        )
        if search
        else None
    )
    if recommendation and not eligible and not references and coverage and coverage.complete:
        outcome, reason = "no_match", None
    application = {m.memory_id: m for m in payload.applied_memories or []}
    memory_use = tuple(
        MemoryUse(selection=s, application=application.get(s.memory_id))
        for s in execution.input.memory_selection
    )
    assessment = payload._product_assessment
    if assessment is not None:
        assessment.status = _STATUS[outcome]
    return SpecialistResult(
        **native.model_dump(exclude={"requires_success"}),
        family="independent",
        status=_STATUS[outcome],
        outcome=outcome,
        bindings=list(execution.input.bindings),
        payload=payload,
        reason=reason,
        limitations=[reason] if reason else [],
        product_assessment=assessment,
        condition_checks=tuple(evidence),
        provenance=tuple(provenance.values()),
        display=DisplayAgreement(
            eligible=tuple(eligible),
            reference_only=tuple(references),
            excluded=tuple(excluded),
            requested=tuple(requested),
        ),
        coverage=coverage,
        memory_use=memory_use,
        missing_inputs=task_input_needs(
            ParentTask(
                task_id=native.task_id,
                goal=task.capability,
                version=native.plan_version,
                status="waiting_user",
            ),
            payload,
        )
        if outcome == "needs_input"
        else [],
    )
