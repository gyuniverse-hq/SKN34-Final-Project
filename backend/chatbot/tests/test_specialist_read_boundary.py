"""I-03 execution contracts over fake tools/models; no live evaluation or paid calls."""

import json
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from app.clients.llm_client import LlmClient
from app.core.config import get_settings
from app.core.errors import ApiError, UpstreamError
from app.core.request_budget import BudgetExceeded, BudgetLimits, CallUsage, RequestBudget
from app.schemas.catalog import CatalogIngredients, OptionCheck
from app.schemas.chat import BeautyContext, BeautyFilters, ChatRequest
from app.schemas.compound_consultation import (
    CompoundContext,
    CompoundGoal,
    KnowledgeSearchCondition,
    KnowledgeSearchState,
)
from app.schemas.consultation_execution import MemorySelection
from app.schemas.consultation_request import (
    Condition,
    ConditionDelta,
    LookReference,
    ProductReference,
    RequirementDelta,
    ResultSetReference,
    ResultSnapshot,
    SelectedReference,
    SemanticProposal,
    TaskDelta,
    TaskSnapshot,
)
from app.schemas.memory import ConsultationMemory, StructuredMemoryValue
from app.schemas.owned_look_context import OwnedLookContext, OwnershipDeclaration
from app.schemas.skincare_recommendation import SkincareRecommendation
from app.schemas.specialist_read import NativeReadContext, StyleReadFocus
from app.schemas.style_recipe import StyleContext
from app.schemas.supervisor import ScreenContext
from app.services.consultation_request_contract import ContractViolation
from app.services.consultation_specialist_service import execute_specialist_read
from app.services.consultation_task_adapter import fingerprint
from app.services.knowledge_service import KnowledgeService
from app.services.owned_look_interpreter import snapshot
from app.services.specialist_read_runtime import ModelAccounting, ReadClient, SpecialistRuntime
from app.services.style_recipe_service import execute_style
from tests.test_common_specialist_contracts import option_result
from tests.test_consultation_execution_contract import (
    Runtime,
    envelope,
    memory_execution,
    prepared,
    task,
)
from tests.test_consultation_execution_contract import no_network as no_network
from tests.test_g8_compound_consultation import install_knowledge
from tests.test_g8_owned_look import Catalog as OwnedCatalog
from tests.test_g8_owned_look import owned
from tests.test_ingredient_consultation import evidence
from tests.test_knowledge_service import Model, Retrieval
from tests.test_skincare_recommendation_tool import match, payload
from tests.test_style_recipe import StyleCatalog, video

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("no_network")]


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setattr(get_settings(), "g8_enabled", True)
    monkeypatch.setattr(get_settings(), "g5_enabled", True)


@pytest.mark.parametrize("mode", ["goal_based", "profile_only"])
@pytest.mark.parametrize("missing", [None, "ingredients", "product", "option", "version", "source"])
def test_moisture_condition_requires_matching_option_and_function_evidence(mode, missing):
    from app.schemas.skincare_recommendation import SkincareToolInput
    from app.services.consultation_specialist_service import _condition_evidence

    row = match("dryness", ["skinProfile" if mode == "profile_only" else "conversation"])
    if missing == "ingredients":
        row["reasons"][0]["ingredientCodes"] = []
        with pytest.raises(ValueError):
            SkincareRecommendation.model_validate(payload(("dryness",), matches=[row]))
        return
    if missing == "source":
        row["reasons"][0]["sources"] = [
            "conversation" if mode == "profile_only" else "skinProfile",
        ]
    recommendation = SkincareRecommendation.model_validate(payload(("dryness",), matches=[row]))
    if missing == "version":
        recommendation = recommendation.model_copy(update={"data_version": ""})
    supplied = SkincareToolInput(
        intent_mode=mode, skin_type="dry", goals=["dryness"] if mode == "goal_based" else []
    )
    reference = ProductReference(
        product_id="different" if missing == "product" else "product-1",
        option_id="different" if missing == "option" else "option-1",
    )
    checks = _condition_evidence(
        Condition(
            field="moisturizing",
            value=True,
            origin="current_user",
            strength="required",
            source_ref="fixture",
            source_quote="fixture",
        ),
        reference,
        SimpleNamespace(checks=[]),
        None,
        [(supplied, recommendation)],
        None,
    )
    assert bool(checks) is (missing is None)
    if checks:
        assert checks[0].source_version == "fixture-v1"
        assert checks[0].reason == "dryness_ingredient_function_basis"


@pytest.mark.parametrize("field", ["max_price_krw", "price_basis"])
@pytest.mark.parametrize("fault", [None, "option", "product", "source", "over_budget"])
def test_registered_option_budget_evidence_stays_bound_to_its_sale_option(field, fault):
    from datetime import datetime

    from app.services.consultation_specialist_service import _condition_evidence

    item = option_result().items[0].model_copy(deep=True)
    item.price.requested_basis = "catalog_reference"
    item.price.observed_at_raw = datetime(2026, 10, 27)
    item.price.amount_krw = 36800 if fault == "over_budget" else 24000
    check = item.checks[-1]
    check.reason = "registered_option_reference"
    check.source_ref = item.price.source_ref
    check.source_version = item.price.source_version
    if fault == "source":
        check.source_version = "different-option-version"
    reference = ProductReference(
        product_id="other" if fault == "product" else item.product_id,
        option_id="other" if fault == "option" else item.option_id,
    )
    value = 30000 if field == "max_price_krw" else "catalog_reference"
    checks = _condition_evidence(
        Condition(
            field=field,
            value=value,
            origin="current_user",
            strength="required",
            source_ref="fixture",
            source_quote="fixture",
        ),
        reference,
        item,
        None,
        [],
        "catalog_reference",
    )
    expected = fault is None or (fault == "over_budget" and field == "price_basis")
    assert bool(checks) is expected


def condition(field, value):
    return ConditionDelta(field=field, action="set", value=value, quote="fixture")


def accounting():
    # Synthetic unit prices only. Actual provider rates are deliberately not configured.
    def measured(usage):
        i = usage["input_tokens"] if "input_tokens" in usage else usage["prompt_tokens"]
        o = usage["output_tokens"] if "output_tokens" in usage else usage["completion_tokens"]
        cached = (
            usage.get("input_tokens_details") or usage.get("prompt_tokens_details") or {}
        ).get("cached_tokens", 0)
        return CallUsage(i, o, Decimal(i + o) / Decimal(1000000), cached)

    return ModelAccounting(
        lambda data, output: CallUsage(20000, output, Decimal(20000 + output) / Decimal(1000000)),
        measured,
        4096,
    )


async def test_semantic_repair_metering_consumes_shared_budget_without_reset():
    from app.services.specialist_read_runtime import metered_request_call

    budget = RequestBudget(uuid4(), BudgetLimits(60, 10, 3, 100000, Decimal("1"), 1, 1))
    method = AsyncMock(return_value={"input_tokens": 10, "output_tokens": 4})
    active = AsyncMock()
    for repair in (False, True):
        await metered_request_call(
            budget,
            active,
            "semantic",
            method,
            (),
            {},
            kind="model",
            accounting=accounting(),
            usage=lambda value: value,
            semantic_repair=repair,
        )
    with pytest.raises(BudgetExceeded):
        await metered_request_call(
            budget,
            active,
            "semantic",
            method,
            (),
            {},
            kind="model",
            accounting=accounting(),
            usage=lambda value: value,
            semantic_repair=True,
        )
    result = budget.snapshot()
    assert method.await_count == 2 and result.model_calls == 2 and result.semantic_repairs == 1
    assert result.input_tokens == 20 and result.output_tokens == 8
    assert result.cost_usd == Decimal("0.000028") and result.reserved_cost_usd == 0


async def execution(
    capability="general",
    operation="explain",
    *,
    state=None,
    context=None,
    conditions=(),
    requirements=(),
    refs=(),
    unresolved_requirements=(),
    memory_selection=(),
    principal=None,
):
    env = envelope(**(state or {}))
    env.request.locale = "ko"
    if principal:
        env.request.conversation_id = uuid4()
        env.request.expected_conversation_version = 0
        env.request.request_id = uuid4()
    proposed = task(
        capability,
        operation,
        "T1",
        conditions=conditions,
        requirements=requirements,
        references=refs,
        unresolved_requirements=unresolved_requirements,
    )
    authority = Runtime(env, frozenset({(capability, operation)}), calls=100)
    if principal:
        authority.authority = replace(
            authority.authority, scope=replace(authority.authority.scope, principal_key=principal)
        )
    authority.budget = RequestBudget(
        authority.authority.scope.request_id, BudgetLimits(60, 100, 20, 200000, Decimal("10"), 1, 1)
    )
    bundle, _, _ = await prepared(
        proposed,
        env,
        authority,
        native_contexts={"T1": context or NativeReadContext()},
        memory_selection=memory_selection,
    )
    return bundle.executions[0], authority


def selected_product(pid="p1", shade=None, option=None):
    return {
        "selected": ScreenContext(
            screen_id="product-detail", product_id=pid, shade_id=shade, option_id=option
        ),
        "selection_revision": 1,
    }


def selected_look(look_id="ST-A", *, video_look=True):
    return {
        "selected": ScreenContext(
            screen_id="style-detail" if video_look else "look-detail",
            **{"style_id" if video_look else "look_id": look_id},
        ),
        "selection_revision": 1,
    }


def ref(target="product"):
    return SelectedReference(target=target, revision=1)


class AnswerModel:
    configured = True

    def __init__(self, usage=None):
        self.calls = []
        self.usage = usage or {"input_tokens": 10, "output_tokens": 4}

    async def complete_with_usage(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        return "Synthetic general answer", self.usage


async def test_general_read_uses_one_metered_model_and_no_top_level_service(monkeypatch):
    for path in (
        "app.services.chat_service.ChatService.answer",
        "app.services.chat_service.ChatService._answer_session",
        "app.services.conversation_service.ConversationService.answer",
    ):
        monkeypatch.setattr(path, AsyncMock(side_effect=AssertionError("not a specialist read")))
    run, authority = await execution()
    model = AnswerModel()
    result = (
        await execute_specialist_read(
            run, SpecialistRuntime(llm=model, model_accounting=accounting())
        )
    ).result
    assert result.outcome == "fulfilled" and result.payload.answer == "Synthetic general answer"
    assert result.payload.conversation is None and result.payload.chat_context is None
    assert len(model.calls) == 1
    counts = dict(authority.budget.snapshot().calls_by_kind)
    assert counts == {"model": 1, "specialist": 1}
    assert authority.budget.snapshot().input_tokens == 10
    assert result.request_id == run.request.request_id and result.plan_id == run.request.plan_id


async def test_missing_model_accounting_blocks_only_this_read_before_io():
    run, authority = await execution()
    model = AnswerModel()
    result = (await execute_specialist_read(run, SpecialistRuntime(llm=model))).result
    assert result.outcome == "error" and model.calls == []
    assert authority.budget.snapshot().model_calls == 0


async def test_general_leaf_receives_only_its_validated_source_quotes():
    from app.schemas.consultation_request import TaskProposal

    env = envelope(message="설명 부분. 그리고 상품을 찾아줘.")
    env.request.locale = "ko"
    authority = Runtime(env, calls=100)
    authority.budget = RequestBudget(
        authority.authority.scope.request_id,
        BudgetLimits(60, 100, 5, 200000, Decimal("10"), 1, 1),
    )
    bundle, _, _ = await prepared(
        TaskProposal(
            task_id="G",
            capability="general",
            operation="explain",
            source_quotes=("설명 부분.",),
        ),
        env,
        authority,
    )
    model, catalog = AnswerModel(), AsyncMock()
    captured = []
    result = await execute_specialist_read(
        bundle.executions[0],
        SpecialistRuntime(llm=model, catalog=catalog, model_accounting=accounting()),
        capture=captured.append,
    )
    assert result.result.outcome == "fulfilled"
    assert model.calls[0][0][-1]["content"] == "설명 부분."
    assert result.result.inputs["message"] == env.request.message
    assert captured[0]["specialist_guidance"] == "Synthetic general answer"
    catalog.get_product.assert_not_awaited()
    catalog.search_options.assert_not_awaited()


@pytest.mark.parametrize("invalid", ["selected_fact", "withdrawn_explanation"])
async def test_general_leaf_cannot_claim_selected_facts_or_ignore_explanation_withdrawal(invalid):
    run, _ = await execution(
        state=selected_product() if invalid == "selected_fact" else None,
        refs=(ref(),) if invalid == "selected_fact" else (),
        requirements=(RequirementDelta(field="include_explanation", value=False, quote="fixture"),)
        if invalid == "withdrawn_explanation"
        else (),
    )
    model = AnswerModel()
    result = await execute_specialist_read(
        run,
        SpecialistRuntime(
            llm=model,
            model_accounting=accounting(),
        ),
    )
    assert result.result.outcome == "unsupported" and model.calls == []


async def test_unknown_measured_usage_is_not_recorded_as_free():
    run, authority = await execution()
    model = AnswerModel({"bad": "no usage"})
    with pytest.raises((KeyError, ValueError)):
        await execute_specialist_read(
            run, SpecialistRuntime(llm=model, model_accounting=accounting())
        )
    assert len(model.calls) == 1
    assert not authority.budget.snapshot().usage_complete
    assert authority.budget.snapshot().unknown_cost_usd > 0


async def test_revocation_after_native_io_blocks_the_result():
    run, authority = await execution()
    model = AnswerModel()
    original = model.complete_with_usage

    async def revoked(*args, **kwargs):
        result = await original(*args, **kwargs)
        authority.revoked = True
        return result

    model.complete_with_usage = revoked
    with pytest.raises(ApiError) as caught:
        await execute_specialist_read(
            run, SpecialistRuntime(llm=model, model_accounting=accounting())
        )
    assert caught.value.code == "request_interrupted" and len(model.calls) == 1


async def test_catalog_wrapper_cannot_reach_writers_or_choose_tools():
    run, _ = await execution()
    client = ReadClient(SimpleNamespace(commit=AsyncMock()), run, {"get_product"})
    with pytest.raises(AttributeError):
        _ = client.commit


async def test_product_search_preserves_kind_budget_and_price_basis_without_interpretation(
    monkeypatch,
):
    monkeypatch.setattr(
        "app.services.beauty_consultation_service.interpret_beauty",
        AsyncMock(side_effect=AssertionError("no reinterpretation")),
    )
    run, authority = await execution(
        "product",
        "search",
        conditions=(
            condition("category", "skincare"),
            condition("product_requirement", {"kind": "cream"}),
            condition("max_price_krw", 30000),
            condition("price_basis", "collected_snapshot"),
        ),
    )
    catalog = AsyncMock()
    catalog.search_options.return_value = option_result(("수분 크림", "보습 세럼"))
    result = (await execute_specialist_read(run, SpecialistRuntime(catalog=catalog))).result
    assert result.outcome == "fulfilled"
    assert [p.id for p in result.payload.products] == ["p1"]
    assert [r.product_id for r in result.display.eligible] == ["p1"]
    sent = catalog.search_options.call_args.args[0]
    assert sent.max_price_krw == 30000 and sent.price_basis == "collected_snapshot"
    assert result.payload._product_assessment.requirement.kind == "cream"
    assert {e.field for e in result.condition_checks} == {
        "category",
        "product_requirement",
        "max_price_krw",
        "price_basis",
    }
    assert dict(authority.budget.snapshot().calls_by_kind) == {"read": 1, "specialist": 1}


async def test_unproven_hard_condition_is_removed_from_eligible_cards():
    run, _ = await execution(
        "product",
        "search",
        conditions=(condition("category", "skincare"), condition("texture", "matte")),
    )
    catalog = AsyncMock()
    catalog.search_options.return_value = option_result()
    result = (await execute_specialist_read(run, SpecialistRuntime(catalog=catalog))).result
    assert result.outcome == "partial" and result.payload.products == []
    assert not result.display.eligible and len(result.display.reference_only) == 1
    assert result.payload.option_search.items[0].group == "REFERENCE_ONLY"
    assert "조건에 맞는 상품" not in result.payload.answer


@pytest.mark.parametrize("exhaustive", [True, False])
async def test_empty_scope_distinguishes_no_match_and_unfinished_read(exhaustive):
    run, _ = await execution("product", "search", conditions=(condition("category", "skincare"),))
    raw = option_result(())
    raw.checked_scope.exhaustive = exhaustive
    if not exhaustive:
        raw.status = "PARTIAL"
        raw.checked_scope.stopped_reason = "WORK_LIMIT"
    catalog = AsyncMock()
    catalog.search_options.return_value = raw
    result = (await execute_specialist_read(run, SpecialistRuntime(catalog=catalog))).result
    assert result.outcome == ("no_match" if exhaustive else "partial")
    assert result.coverage.complete is exhaustive and not result.payload.products


@pytest.mark.parametrize("operator", ["includes", "excludes"])
@pytest.mark.parametrize("absence", [False, True])
async def test_reg_t02_uses_exact_selected_product_shade_and_source_option(operator, absence):
    run, authority = await execution(
        "product",
        "ingredient_check",
        state=selected_product("a", "a-03", "option-a"),
        refs=(ref(),),
        conditions=(
            condition("ingredient_conditions", [{"ingredient_name": "향료", "operator": operator}]),
        ),
    )
    catalog = AsyncMock()
    from tests.test_beauty_consultation import product

    p = product("a", 12000)
    p.shades[0].id = "a-03"
    catalog.get_product.return_value = p
    catalog.get_product_option.return_value = SimpleNamespace(
        product_id="a", option_id="option-a", ar_shade_id="a-03"
    )
    raw = evidence(name="향료", operator=operator)
    if absence:
        identity = {
            "mfdsIngredientId": 1,
            "nameKo": "정제수",
            "sourceHash": "a" * 64,
            "matchMethod": "standard_name",
            "ruleVersion": "fixture",
        }
        raw.update(
            verdict="NOT_MATCH" if operator == "includes" else "MATCH",
            reason="ingredient_absent_registered_list",
            ingredientCoverage="partial",
            ingredients=[{"name": "정제수", "sequence": 1, "identity": identity}],
        )
        raw["conditions"][0].update(
            verdict="NOT_MATCH" if operator == "includes" else "MATCH",
            reason="ingredient_absent_registered_list",
            queryIdentity={**identity, "mfdsIngredientId": 2, "nameKo": "향료"},
        )
    catalog.get_ingredients.return_value = CatalogIngredients.model_validate(raw)
    result = (await execute_specialist_read(run, SpecialistRuntime(catalog=catalog))).result
    assert result.outcome == "fulfilled"
    assert result.payload.ingredient_results[0].option_id == "option-a"
    assert result.display.requested[0].product_id == "a"
    assert catalog.get_ingredients.call_args.args == ("a", "a-03")
    assert catalog.get_ingredients.call_args.kwargs == {
        "ingredient_name": "향료",
        "operator": operator,
    }
    if absence:
        assert result.payload.ingredient_results[0].conditions[0].verdict == (
            "NOT_MATCH" if operator == "includes" else "MATCH"
        )
        assert result.payload.ingredient_results[0].ingredient_coverage == "partial"
    assert not result.payload.ar_result and not result.payload.memory_proposal
    assert dict(authority.budget.snapshot().calls_by_kind)["read"] == 4


async def test_whole_list_comparison_does_not_gain_completion_from_an_empty_predicate_set():
    from tests.test_beauty_consultation import product

    snapshot = ResultSnapshot(
        snapshot_id="shown",
        revision=1,
        display_unit="product_card",
        source_task_id="prior",
        entities=tuple(ProductReference(product_id=p, shade_id="real-shade") for p in ("a", "b")),
    )
    run, _ = await execution(
        "product",
        "ingredient_compare",
        state={"result_snapshots": (snapshot,)},
        refs=tuple(
            ResultSetReference(
                snapshot_id="shown", revision=1, display_unit="product_card", position=p
            )
            for p in (1, 2)
        ),
    )
    catalog = AsyncMock()
    catalog.get_product.side_effect = lambda pid: product(pid, 12000)
    catalog.get_ingredients.side_effect = lambda pid, shade, **kwargs: (
        CatalogIngredients.model_validate(
            evidence(
                pid,
                shade,
                ingredientCoverage="partial",
                normalizationStatus="unverified",
            )
        )
    )
    result = (await execute_specialist_read(run, SpecialistRuntime(catalog=catalog))).result
    assert len(result.payload.ingredient_results) == 2
    assert result.outcome != "fulfilled"


async def test_reg_t02_does_not_replace_a_changed_option_mapping_with_another_option():
    run, _ = await execution(
        "product", "ingredient_check", state=selected_product("p1", option="sale-1"), refs=(ref(),)
    )
    catalog = AsyncMock()
    catalog.get_product.return_value = option_result().products[0]
    catalog.get_product_option.return_value = SimpleNamespace(
        product_id="p1", option_id="different", ar_shade_id=None
    )
    result = (await execute_specialist_read(run, SpecialistRuntime(catalog=catalog))).result
    assert result.outcome == "needs_input"
    catalog.get_ingredients.assert_not_awaited()


async def test_reg_t04_native_profile_input_and_actual_application_are_linked():
    run, selection = await memory_execution()
    memory = ConsultationMemory(
        id=selection.memory_id,
        version=selection.version,
        structured=StructuredMemoryValue(
            key="skin.type", kind="profile", value={"type": "dry"}, display_value="건성"
        ),
    )
    raw = option_result()
    row = match("dryness", ["skinProfile"])
    row["product"].update(raw.products[0].model_dump(by_alias=True))
    row["optionId"] = "sale-1"
    skincare, catalog = AsyncMock(), AsyncMock()
    skincare.recommend.return_value = SkincareRecommendation.model_validate(
        payload(("dryness",), matches=[row])
    )
    catalog.search_options.return_value = raw
    result = (
        await execute_specialist_read(
            run, SpecialistRuntime(catalog=catalog, skincare=skincare, memories=(memory,))
        )
    ).result
    assert result.outcome == "fulfilled" and result.memory_use[0].application.memory_id == memory.id
    sent = skincare.recommend.call_args.args[0]
    assert sent.intent_mode == "profile_only" and sent.goals == [] and sent.skin_type == "dry"
    assert result.memory_use[0].selection == selection


async def test_selected_profile_cannot_be_replaced_by_changed_runtime_memory():
    run, selection = await memory_execution()
    memory = ConsultationMemory(
        id=selection.memory_id,
        version=selection.version,
        structured=StructuredMemoryValue(
            key="skin.type", kind="profile", value={"type": "oily"}, display_value="지성"
        ),
    )
    catalog = AsyncMock()
    with pytest.raises(ContractViolation, match="runtime_memory_snapshot_changed"):
        await execute_specialist_read(run, SpecialistRuntime(catalog=catalog, memories=(memory,)))
    catalog.search_options.assert_not_awaited()


@pytest.mark.parametrize(
    "operation,focus",
    [
        ("registered_products", None),
        (
            "advice",
            StyleReadFocus(
                operation="advice", zone="blush", advice_kind="position", allow_general=True
            ),
        ),
    ],
)
async def test_reg_t03_style_read_does_not_turn_into_look_search(operation, focus, monkeypatch):
    run, authority = await execution(
        "style",
        operation,
        state=selected_look(),
        refs=(ref("look"),),
        context=NativeReadContext(style_focus=focus),
    )
    catalog = StyleCatalog()
    catalog.fetch_style_looks = AsyncMock(side_effect=AssertionError("not a search"))
    model = AnswerModel()
    result = (
        await execute_specialist_read(run, SpecialistRuntime(catalog=catalog, llm=model))
    ).result
    assert result.outcome == "fulfilled" and model.calls == []
    assert (
        result.payload.style_recipe.look_id == "ST-A"
        and result.payload.style_recipe.video_analyzed is False
    )
    assert result.payload.style_recipe.product_question is (operation == "registered_products")
    assert dict(authority.budget.snapshot().calls_by_kind)["read"] == 1


async def test_missing_style_focus_returns_scoped_question_without_any_io():
    run, authority = await execution("style", "advice", state=selected_look(), refs=(ref("look"),))
    catalog = AsyncMock()
    result = (await execute_specialist_read(run, SpecialistRuntime(catalog=catalog))).result
    assert result.outcome == "needs_input" and result.reason == "style_focus_required"
    assert result.missing_inputs and authority.budget.snapshot().calls == 1
    catalog.get_style_look.assert_not_awaited()


async def test_native_context_mutation_is_rejected_before_dispatch():
    context = NativeReadContext(style_focus=StyleReadFocus(operation="step", step=2))
    run, _ = await execution(
        "style", "step", state=selected_look(), refs=(ref("look"),), context=context
    )
    run.input.native_context.style_focus.__dict__["step"] = 1
    with pytest.raises(ContractViolation, match="execution_input_changed"):
        await execute_specialist_read(run, SpecialistRuntime(catalog=AsyncMock()))


async def test_g5_model_embedding_and_context_reads_share_the_same_budget():
    run, authority = await execution("knowledge", "consult")
    service = KnowledgeService(Retrieval(), Model())
    policy = accounting()
    result = (
        await execute_specialist_read(
            run,
            SpecialistRuntime(
                knowledge=service, knowledge_accounting=policy, embedding_accounting=policy
            ),
        )
    ).result
    assert result.outcome == "fulfilled" and result.payload.knowledge.claims
    state = authority.budget.snapshot()
    assert dict(state.calls_by_kind) == {"specialist": 1, "embedding": 1, "read": 1, "model": 3}
    assert state.model_calls == 4 and state.cost_usd > 0 and state.usage_complete


async def test_u_s09_01_price_uses_bound_second_product_and_preserves_original_order():
    state = {
        "result_snapshots": (
            ResultSnapshot(
                snapshot_id="R-A",
                revision=1,
                display_unit="product_card",
                source_task_id="P0",
                entities=(ProductReference(product_id="p1"), ProductReference(product_id="p2")),
            ),
        )
    }
    context = NativeReadContext(
        product=BeautyContext(
            issued_at=1,
            filters=BeautyFilters(),
            candidate_ids=["p1", "p2"],
            scope_ids=["p1", "p2"],
            selected_product_id="p1",
        )
    )
    run, _ = await execution(
        "product",
        "price",
        state=state,
        refs=(
            ResultSetReference(
                snapshot_id="R-A", revision=1, display_unit="product_card", position=2
            ),
        ),
        context=context,
    )
    catalog = AsyncMock()
    catalog.get_product.return_value = option_result(("first", "second")).products[1]
    result = (await execute_specialist_read(run, SpecialistRuntime(catalog=catalog))).result
    assert result.outcome == "fulfilled"
    catalog.get_product.assert_awaited_once_with("p2")
    assert result.payload.chat_context.candidate_ids == ["p1", "p2"]
    assert result.payload.chat_context.selected_product_id == "p1"
    assert result.display.requested[0].product_id == "p2"
    assert context.product.candidate_ids == ["p1", "p2"]


async def test_unsupported_skin_condition_stops_before_any_model_or_catalog_call():
    run, _ = await execution(
        "skin",
        "consult",
        conditions=(condition("skin_goals", ["dryness"]), condition("texture", "matte")),
    )
    catalog, skincare = AsyncMock(), AsyncMock()
    result = (
        await execute_specialist_read(run, SpecialistRuntime(catalog=catalog, skincare=skincare))
    ).result
    assert result.outcome == "unsupported" and result.reason == "skin_condition_not_supported"
    catalog.search_options.assert_not_awaited()
    skincare.recommend.assert_not_awaited()


async def test_llm_native_method_returns_measured_usage_without_changing_legacy_contract(
    monkeypatch,
):
    requests = []
    original = httpx.AsyncClient

    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "answer"}}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2},
            },
        )

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(handler), **kw)
    )
    client = LlmClient("https://fixture.test/v1", "synthetic-key", "synthetic-model", 2)
    assert await client.complete([{"role": "user", "content": "fixture"}]) == "answer"
    answer, usage = await client.complete_with_usage(
        [{"role": "user", "content": "fixture"}], max_output_tokens=20
    )
    assert answer == "answer" and usage == {"prompt_tokens": 3, "completion_tokens": 2}
    assert "max_completion_tokens" not in requests[0]
    assert requests[1]["max_completion_tokens"] == 20 and requests[1]["store"] is False
    assert "tools" not in requests[1]


async def test_reg_t05_skin_read_preserves_kind_budget_without_reinterpretation(monkeypatch):
    monkeypatch.setattr(
        "app.services.compound_consultation_graph.interpret",
        AsyncMock(side_effect=AssertionError("no global interpretation")),
    )
    run, authority = await execution(
        "skin",
        "consult",
        conditions=(
            condition("skin_goals", ["dryness"]),
            condition("product_requirement", {"kind": "cream"}),
            condition("max_price_krw", 30000),
            condition("price_basis", "collected_snapshot"),
        ),
        requirements=(RequirementDelta(field="include_explanation", value=False, quote="fixture"),),
    )
    raw = option_result(("수분 크림", "보습 세럼"))
    rows = []
    for i, product in enumerate(raw.products, 1):
        row = match("dryness")
        row["product"].update(product.model_dump(by_alias=True))
        row["optionId"] = f"sale-{i}"
        rows.append(row)
    catalog, skincare = AsyncMock(), AsyncMock()
    skincare.recommend.return_value = SkincareRecommendation.model_validate(
        payload(("dryness",), matches=rows)
    )
    catalog.search_options.return_value = raw
    result = (
        await execute_specialist_read(run, SpecialistRuntime(catalog=catalog, skincare=skincare))
    ).result
    assert result.outcome == "fulfilled" and result.payload.knowledge is None
    assert [o.outcome for o in result.payload.compound.options] == ["eligible", "excluded"]
    assert [r.product_id for r in result.display.eligible] == ["p1"]
    assert catalog.search_options.call_args.args[0].max_price_krw == 30000
    assert skincare.recommend.await_count == 1
    assert all(record.plan_id != run.request.plan_id for record in result.payload._task_results)
    assert dict(authority.budget.snapshot().calls_by_kind) == {"specialist": 1, "read": 2}

    followup, _ = await execution(
        "skin",
        "consult",
        conditions=(
            condition("skin_goals", ["dryness"]),
            condition("product_requirement", {"kind": "cream"}),
            condition("max_price_krw", 25000),
            condition("price_basis", "collected_snapshot"),
        ),
        requirements=(RequirementDelta(field="include_explanation", value=False, quote="fixture"),),
        context=NativeReadContext(compound=result.payload.chat_context.compound),
    )
    refreshed = (
        await execute_specialist_read(
            followup, SpecialistRuntime(catalog=catalog, skincare=skincare)
        )
    ).result
    assert refreshed.outcome == "fulfilled" and refreshed.payload.knowledge is None
    assert skincare.recommend.await_count == 2
    assert catalog.search_options.call_args.args[0].max_price_krw == 25000


async def test_native_compound_does_not_start_a_second_retry_owner():
    run, authority = await execution(
        "skin",
        "consult",
        conditions=(condition("skin_goals", ["dryness"]),),
        requirements=(RequirementDelta(field="include_explanation", value=False, quote="fixture"),),
    )
    catalog, skincare = AsyncMock(), AsyncMock()
    skincare.recommend.side_effect = UpstreamError("synthetic transient failure")
    result = (
        await execute_specialist_read(run, SpecialistRuntime(catalog=catalog, skincare=skincare))
    ).result
    assert result.outcome in {"unknown", "partial"} and skincare.recommend.await_count == 1
    assert authority.budget.snapshot().read_retries == ()


async def test_wrong_observed_price_basis_cannot_satisfy_required_budget():
    run, _ = await execution(
        "product",
        "search",
        conditions=(
            condition("category", "skincare"),
            condition("max_price_krw", 30000),
            condition("price_basis", "catalog_reference"),
        ),
    )
    catalog = AsyncMock()
    catalog.search_options.return_value = option_result()
    result = (await execute_specialist_read(run, SpecialistRuntime(catalog=catalog))).result
    assert (
        result.outcome == "partial"
        and result.payload.products == []
        and not result.display.eligible
    )


@pytest.mark.parametrize("all_owned,current_missing", [(False, True), (True, False), (True, True)])
async def test_prepared_owned_read_uses_inventory_without_lexical_reentry(
    all_owned, current_missing, monkeypatch
):
    catalog = OwnedCatalog()
    request = ChatRequest(message="fixture", locale="ko")
    request.style_context = StyleContext(kind="catalog", look_id="fixture-look")
    style, _ = await execute_style(request, catalog)
    state = OwnedLookContext(
        kind="catalog",
        look_id="fixture-look",
        recipe_version=style.style_recipe.recipe_version,
        references=snapshot(style.style_recipe),
        declarations={
            "blush": OwnershipDeclaration(
                status="missing", quote="fixture", scope="zone", confirmed_current=True
            )
        },
    )
    if not current_missing:
        state.declarations = {}
    memories = (owned("lip-a", "lip-a-shade"),) + (
        (owned("blush-b", "blush-b-shade"),) if all_owned else ()
    )
    selections = tuple(
        MemorySelection(
            memory_id=m.id,
            version=m.version,
            key="inventory.product",
            value_fingerprint=fingerprint(m.structured.value),
        )
        for m in memories
    )
    run, _ = await execution(
        "owned_look",
        "recommend_missing",
        state=selected_look("fixture-look", video_look=False),
        context=NativeReadContext(owned=state),
        refs=(ref("look"),),
        memory_selection=selections,
        principal="user:fixture-owner",
    )
    lease = SimpleNamespace(
        owner_id="fixture-owner",
        conversation_id=run.authority.scope.conversation_id,
        request_id=run.authority.scope.request_id,
    )
    monkeypatch.setattr(
        "app.services.owned_look_interpreter.interpret",
        AsyncMock(side_effect=AssertionError("prepared input must not reinterpret")),
    )
    result = (
        await execute_specialist_read(
            run, SpecialistRuntime(catalog=catalog, memories=memories, g7_execution=lease)
        )
    ).result
    assert result.outcome == "fulfilled"
    assert [p.id for p in result.payload.products] == (
        [] if all_owned and not current_missing else ["blush-b"]
    )
    assert all(record.plan_id != run.request.plan_id for record in result.payload._task_results)
    assert result.payload._consultation_parent is None
    assert state.version == 1 and result.payload._owned_look_context.version == 2
    assert len(result.memory_use) == len(memories)
    assert sum(use.application is not None for use in result.memory_use) == (
        1 if current_missing else 2
    )


async def test_bound_look_comparison_preserves_canonical_order_without_model_reselection():
    first = video()
    first.title = "First source"
    second = first.model_copy(deep=True, update={"id": "ST-B", "title": "Second source"})
    state = {
        "result_snapshots": (
            ResultSnapshot(
                snapshot_id="looks",
                revision=1,
                display_unit="look_card",
                source_task_id="S0",
                entities=(
                    LookReference(look_id="ST-A", look_type="style"),
                    LookReference(look_id="ST-B", look_type="style"),
                ),
            ),
        )
    }
    refs = tuple(
        ResultSetReference(snapshot_id="looks", revision=1, display_unit="look_card", position=p)
        for p in (2, 1)
    )
    run, authority = await execution("style", "compare", state=state, refs=refs)
    catalog = SimpleNamespace(
        fetch_style_looks=AsyncMock(return_value=[first, second]),
        fetch_looks=AsyncMock(return_value=[]),
    )
    model = AnswerModel()
    result = (
        await execute_specialist_read(run, SpecialistRuntime(catalog=catalog, llm=model))
    ).result
    assert result.outcome == "fulfilled" and model.calls == []
    assert result.payload.answer.index("Second source") < result.payload.answer.index(
        "First source"
    )
    assert len(result.provenance) == 2
    assert dict(authority.budget.snapshot().calls_by_kind) == {"specialist": 1, "read": 2}


async def test_style_search_metadata_selection_and_intro_use_the_shared_model_budget():
    run, authority = await execution("style", "search")
    look = video()
    look.title = "fixture look"
    model = AnswerModel()
    model.complete_with_tools = AsyncMock(
        return_value=(
            {
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "tool_calls": [
                                {
                                    "type": "function",
                                    "function": {
                                        "name": "select_looks",
                                        "arguments": json.dumps(
                                            {
                                                "looks": [{"index": 0, "match": "fixture"}],
                                                "adjustments": [],
                                                "changes": [],
                                            }
                                        ),
                                    },
                                }
                            ]
                        },
                    }
                ],
                "usage": {"prompt_tokens": 12, "completion_tokens": 5},
            },
            0,
        )
    )
    catalog = SimpleNamespace(
        fetch_style_looks=AsyncMock(return_value=[look]), fetch_looks=AsyncMock(return_value=[])
    )
    result = (
        await execute_specialist_read(
            run, SpecialistRuntime(catalog=catalog, llm=model, model_accounting=accounting())
        )
    ).result
    assert result.outcome == "fulfilled" and [
        c.look_id for c in result.payload.style_candidates
    ] == ["ST-A"]
    assert model.complete_with_tools.await_count == 1
    assert model.complete_with_tools.call_args.kwargs["max_output_tokens"] == 4096
    assert authority.budget.snapshot().model_calls == 1 + len(model.calls)


async def test_cached_usage_is_measured_without_counting_input_twice():
    run, authority = await execution()
    model = AnswerModel(
        {"input_tokens": 10, "output_tokens": 4, "input_tokens_details": {"cached_tokens": 6}}
    )
    await execute_specialist_read(run, SpecialistRuntime(llm=model, model_accounting=accounting()))
    state = authority.budget.snapshot()
    assert (state.input_tokens, state.cached_input_tokens, state.output_tokens) == (10, 6, 4)
    assert state.cost_usd == Decimal("0.000014")


async def test_withdrawn_product_requirement_does_not_start_a_recommendation():
    run, _ = await execution(
        "product",
        "search",
        requirements=(RequirementDelta(field="include_products", value=False, quote="fixture"),),
    )
    catalog = AsyncMock()
    result = (await execute_specialist_read(run, SpecialistRuntime(catalog=catalog))).result
    assert result.reason == "recommendation_output_withdrawn" and result.outcome == "unsupported"
    catalog.search_options.assert_not_awaited()


@pytest.mark.parametrize("fault", ["owner", "room", "request", "unavailable_memories"])
async def test_owned_permission_scope_is_checked_before_catalog_reads(fault):
    state = OwnedLookContext(kind="video", look_id="ST-A", recipe_version="fixture-version")
    run, _ = await execution(
        "owned_look",
        "recommend_missing",
        state=selected_look(),
        refs=(ref("look"),),
        context=NativeReadContext(owned=state),
        principal="user:fixture-owner",
    )
    lease = SimpleNamespace(
        owner_id="fixture-owner",
        conversation_id=run.authority.scope.conversation_id,
        request_id=run.authority.scope.request_id,
    )
    if fault == "owner":
        lease.owner_id = "other-owner"
    elif fault == "room":
        lease.conversation_id = uuid4()
    elif fault == "request":
        lease.request_id = uuid4()
    catalog = AsyncMock()
    runtime = SpecialistRuntime(
        catalog=catalog,
        memories=None if fault == "unavailable_memories" else (),
        g7_execution=lease,
    )
    if fault == "unavailable_memories":
        result = (await execute_specialist_read(run, runtime)).result
        assert result.outcome == "needs_input" and result.missing_inputs[0].key == "consent"
    else:
        with pytest.raises(ContractViolation, match="g7_execution_scope_mismatch"):
            await execute_specialist_read(run, runtime)
    catalog.get_style_look.assert_not_awaited()
    catalog.search_products.assert_not_awaited()


async def test_first_owned_read_uses_current_recipe_and_keeps_unknown_ownership_as_a_question():
    catalog = OwnedCatalog()
    memory = owned("lip-a", "lip-a-shade")
    selection = MemorySelection(
        memory_id=memory.id,
        version=memory.version,
        key="inventory.product",
        value_fingerprint=fingerprint(memory.structured.value),
    )
    run, _ = await execution(
        "owned_look",
        "recommend_missing",
        state=selected_look("fixture-look", video_look=False),
        refs=(ref("look"),),
        memory_selection=(selection,),
        principal="user:fixture-owner",
    )
    lease = SimpleNamespace(
        owner_id="fixture-owner",
        conversation_id=run.authority.scope.conversation_id,
        request_id=run.authority.scope.request_id,
    )
    result = (
        await execute_specialist_read(
            run, SpecialistRuntime(catalog=catalog, memories=(memory,), g7_execution=lease)
        )
    ).result
    assert result.outcome == "needs_input" and not result.payload.products
    assert result.payload._owned_look_context.version == 1
    assert result.missing_inputs and all(n.key == "ownership" for n in result.missing_inputs)
    assert all(
        n.need_id and n.recipe_version == result.payload.style_recipe.recipe_version
        for n in result.missing_inputs
    )


async def test_cleared_ingredient_conditions_do_not_return_from_cached_knowledge(monkeypatch):
    knowledge = install_knowledge(monkeypatch).return_value.reply
    knowledge.claims[0].claim = "판테놀 관련 관리 자료입니다."
    knowledge.evidence[0].quote = knowledge.claims[0].claim
    knowledge.evidence[0].end_utf16 = len(knowledge.claims[0].claim.encode("utf-16-le")) // 2
    previous = CompoundContext(
        plan_version=1,
        goal=CompoundGoal(goals=["dryness"]),
        knowledge_search=KnowledgeSearchState(
            goals=["dryness"],
            knowledge=knowledge,
            conditions=[
                KnowledgeSearchCondition(
                    ingredient_name="판테놀",
                    operator="includes",
                    claim_index=0,
                    evidence_id=knowledge.evidence[0].id,
                    quote=knowledge.evidence[0].quote,
                )
            ],
        ),
    )
    env = envelope(
        plan_id=uuid4(),
        version=2,
        tasks=(
            TaskSnapshot(
                task_id="T1",
                capability="skin",
                operation="consult",
                conditions_known=True,
                conditions=tuple(
                    Condition(
                        field=field,
                        value=value,
                        origin="prior_user",
                        strength="required",
                        source_ref="fixture:previous-turn",
                        source_quote="fixture",
                    )
                    for field, value in (
                        ("skin_goals", ["dryness"]),
                        (
                            "ingredient_conditions",
                            [{"ingredient_name": "판테놀", "operator": "includes"}],
                        ),
                    )
                ),
            ),
        ),
    )
    env.request.locale = "ko"
    authority = Runtime(env, frozenset({("skin", "consult")}))
    authority.budget = RequestBudget(
        authority.authority.scope.request_id, BudgetLimits(60, 100, 20, 200000, Decimal("10"), 1, 1)
    )
    proposal = SemanticProposal(
        mode="tasks",
        plan_id=env.state.plan_id,
        version=env.state.version,
        changes=(
            TaskDelta(
                task_id="T1",
                operation="update",
                quote="fixture",
                condition_changes=(
                    ConditionDelta(field="ingredient_conditions", action="clear", quote="fixture"),
                ),
                requirement_changes=(
                    RequirementDelta(field="include_explanation", value=False, quote="fixture"),
                ),
            ),
        ),
    )
    prepared_run, _, _ = await prepared(
        proposal,
        env,
        authority,
        native_contexts={"T1": NativeReadContext(compound=previous)},
    )
    run = prepared_run.executions[0]
    assert run.input.task.cleared_condition_fields == ("ingredient_conditions",)
    catalog, skincare = AsyncMock(), AsyncMock()
    raw = option_result()
    row = match("dryness")
    row["product"].update(raw.products[0].model_dump(by_alias=True))
    row["optionId"] = "sale-1"
    skincare.recommend.return_value = SkincareRecommendation.model_validate(
        payload(("dryness",), matches=[row])
    )
    catalog.search_options.return_value = raw
    result = (
        await execute_specialist_read(run, SpecialistRuntime(catalog=catalog, skincare=skincare))
    ).result
    assert result.outcome == "fulfilled"
    assert catalog.search_options.call_args.args[0].ingredient_conditions == []
    assert previous.knowledge_search.conditions[0].ingredient_name == "판테놀"


def profile_reference_tools():
    catalog, skincare = AsyncMock(), AsyncMock()
    raw = option_result(groups=["REFERENCE_ONLY"])
    raw.items[0].checks[-1].verdict = "MATCH"
    raw.items[0].checks.append(
        raw.items[0]
        .checks[-1]
        .model_copy(
            update={
                "condition": "fragrance_free",
                "verdict": "UNKNOWN",
                "reason": "unsupported_claim",
            }
        )
    )
    row = match("dryness")
    row["product"].update(raw.products[0].model_dump(by_alias=True))
    row["optionId"] = "sale-1"
    skincare.recommend.return_value = SkincareRecommendation.model_validate(
        payload(("dryness",), matches=[row])
    )
    catalog.search_options.return_value = raw
    return catalog, skincare


def bounded_profile_tools(
    *,
    missing_review=True,
    outside_recommendation=False,
    outside_review=False,
):
    from app.schemas.catalog import CatalogProductFactResponse

    catalog, skincare = AsyncMock(), AsyncMock()
    catalog.supports_product_facts = True
    options = option_result(("크림", "크림", "크림"))
    matches = []
    for item, product in zip(options.items, options.products, strict=True):
        row = match("dryness")
        row["product"].update(product.model_dump(mode="json", by_alias=True))
        row["optionId"] = item.option_id
        matches.append(row)
    if outside_recommendation:
        matches[-1]["product"]["id"] = "outside"
    raw = payload(("dryness",), matches=matches)
    raw["byConcern"]["dryness"] = matches
    recommendation = SkincareRecommendation.model_validate(raw)
    products = options.products[:2] if missing_review else options.products
    if outside_review:
        products = [products[0].model_copy(update={"id": "outside"})]
    facts = CatalogProductFactResponse.model_validate(
        {
            "products": [
                {
                    "product": p.model_dump(mode="json", by_alias=True),
                    "facts": [
                        {
                            "productId": p.id,
                            "evidenceId": "review:" + p.id,
                            "title": "Finish",
                            "text": "A light finish",
                            "source": "https://source.test/" + p.id,
                            "sourceType": "collected_review_summary",
                            "sourceVersion": "a" * 64,
                            "collectedAt": "2026-12-01T00:00:00",
                        }
                    ],
                }
                for p in products
            ],
            "exhaustive": False,
        }
    )

    async def read(body):
        return (
            CatalogProductFactResponse(
                products=[],
                exhaustive=False,
                recommendation=recommendation.model_dump(mode="json", by_alias=True),
            )
            if body.get("skincare") is not None
            else facts
        )

    catalog.search_product_facts.side_effect = read
    catalog.search_options.return_value = options
    decisions = [
        {
            "product_id": p.id,
            "requirement_id": "R1",
            "verdict": "MATCH",
            "evidence_id": "review:" + p.id,
            "quote": "A light finish",
        }
        for p in products
    ]
    return catalog, skincare, options, decisions


async def test_previous_search_rejects_product_facts_outside_shown_candidates(monkeypatch):
    monkeypatch.setattr(get_settings(), "g5_internal_token", "fixture")
    catalog, _, options, _ = bounded_profile_tools(outside_review=True)
    snapshot = ResultSnapshot(
        snapshot_id="shown",
        revision=1,
        display_unit="product_card",
        source_task_id="previous",
        entities=tuple(ProductReference(product_id=p.id) for p in options.products[:2]),
    )
    run, _ = await execution(
        "product",
        "search",
        state={"result_snapshots": (snapshot,)},
        conditions=(condition("category", "skincare"),),
        refs=tuple(
            ResultSetReference(
                snapshot_id="shown", revision=1, display_unit="product_card", position=i
            )
            for i in (1, 2)
        ),
        unresolved_requirements=(
            {"requirement_id": "R1", "text": "light finish", "quote": "fixture"},
        ),
    )
    model = AsyncMock(configured=True)
    result = (
        await execute_specialist_read(
            run, SpecialistRuntime(catalog=catalog, llm=model, model_accounting=accounting())
        )
    ).result
    assert result.outcome == "error"
    assert catalog.search_product_facts.call_args.args[0]["productIds"] == ["p1", "p2"]
    catalog.search_options.assert_not_awaited()
    model.complete_with_usage.assert_not_awaited()


@pytest.mark.parametrize(
    "fault", [None, "missing_review", "missing_api", "outside_recommendation", "outside_review"]
)
async def test_profile_followup_keeps_three_targets_conditions_and_review_gaps(monkeypatch, fault):
    monkeypatch.setattr(get_settings(), "g5_internal_token", "fixture")
    catalog, skincare, options, decisions = bounded_profile_tools(
        missing_review=fault == "missing_review",
        outside_recommendation=fault == "outside_recommendation",
        outside_review=fault == "outside_review",
    )
    if fault == "missing_api":
        catalog.supports_product_facts = False
    snapshot = ResultSnapshot(
        snapshot_id="shown",
        revision=1,
        display_unit="product_card",
        source_task_id="previous",
        entities=tuple(ProductReference(product_id=p.id) for p in options.products),
    )
    run, _ = await execution(
        "product",
        "recommend_profile",
        state={"result_snapshots": (snapshot,)},
        conditions=(
            condition("category", "skincare"),
            condition("skin_goals", ["dryness"]),
            condition("product_requirement", {"kind": "cream"}),
            condition("max_price_krw", 20000),
            condition("price_basis", "collected_snapshot"),
        ),
        refs=tuple(
            ResultSetReference(
                snapshot_id="shown", revision=1, display_unit="product_card", position=i
            )
            for i in range(1, 4)
        ),
        unresolved_requirements=(
            {"requirement_id": "R1", "text": "light finish", "quote": "fixture"},
        ),
    )
    model = AsyncMock(configured=True)
    model.complete_with_usage.return_value = (
        json.dumps({"decisions": decisions}),
        {"input_tokens": 10, "output_tokens": 5},
    )
    accepted = await execute_specialist_read(
        run,
        SpecialistRuntime(
            catalog=catalog,
            skincare=skincare,
            llm=model,
            model_accounting=accounting(),
        ),
    )
    result = accepted.result
    skincare.recommend.assert_not_awaited()
    if fault in {"missing_api", "outside_recommendation", "outside_review"}:
        assert result.outcome in {"unsupported", "error"} and not result.display.eligible
        catalog.search_options.assert_not_awaited()
        return
    assert len(catalog.search_product_facts.call_args_list) == 2
    assert all(
        c.args[0]["productIds"] == ["p1", "p2", "p3"]
        for c in catalog.search_product_facts.call_args_list
    )
    sent = catalog.search_options.call_args.args[0]
    assert sent.product_ids == ["p1", "p2", "p3"] and sent.max_price_krw == 20000
    assert {r.product_id for r in result.display.eligible} == (
        {"p1", "p2"} if fault == "missing_review" else {"p1", "p2", "p3"}
    )
    if fault == "missing_review":
        assert {r.product_id for r in result.display.reference_only} == {"p3"}
    assert {c.field for c in result.condition_checks} >= {"skin_goals", "max_price_krw"}


@pytest.mark.parametrize("option_id", [None, "sale-1", "wrong-option"])
async def test_profile_leaf_limits_options_before_catalog_validation(option_id):
    from app.schemas.consultation_request import RecommendationInput
    from app.schemas.supervisor import SearchPlan
    from app.services.beauty_consultation_service import _recommend_with_skin_type

    catalog, skincare, _, _ = bounded_profile_tools()
    facts = await catalog.search_product_facts({"skincare": {}})
    skincare.recommend.return_value = SkincareRecommendation.model_validate(facts.recommendation)
    catalog.search_options.return_value = option_result()
    response = await _recommend_with_skin_type(
        ChatRequest(message="fixture", locale="ko"),
        SearchPlan(intent="search", category="skincare"),
        catalog,
        BeautyFilters(category="skincare", max_price_krw=20000),
        skincare,
        recommendation=RecommendationInput(goals=("dryness",)),
        allow_user_profile=True,
        candidate_references=(ProductReference(product_id="p1", option_id=option_id),),
    )
    if option_id == "wrong-option":
        assert response is None
        catalog.search_options.assert_not_awaited()
    else:
        assert [p.id for p in response.products] == ["p1"]
        sent = catalog.search_options.call_args.args[0]
        assert [(r.product_id, r.option_id) for r in sent.option_scope] == [("p1", "sale-1")]


async def test_profile_reference_records_required_proof_without_promoting_native_grade():
    run, _ = await execution(
        "product",
        "recommend_profile",
        conditions=(
            condition("category", "skincare"),
            condition("skin_goals", ["dryness"]),
            condition("max_price_krw", 20000),
            condition("price_basis", "collected_snapshot"),
            condition("product_requirement", {"kind": "cream"}),
        ),
    )
    catalog, skincare = profile_reference_tools()
    accepted = await execute_specialist_read(
        run,
        SpecialistRuntime(catalog=catalog, skincare=skincare),
    )
    result = accepted.result
    assert not result.display.eligible and len(result.display.reference_only) == 1
    assert result.payload.option_search.items[0].group == "REFERENCE_ONLY"
    assert result.payload.products == []
    assert {e.field for e in result.condition_checks} == {
        "category",
        "skin_goals",
        "max_price_krw",
        "price_basis",
        "product_requirement",
    }
    assert all(e.subject == result.display.reference_only[0] for e in result.condition_checks)
    assert all(e.check.verdict == "MATCH" for e in result.condition_checks)
    sources = {p.id: p for p in result.provenance}
    assert all(e.check.evidence_id in sources for e in result.condition_checks)
    goal_proof = next(e for e in result.condition_checks if e.field == "skin_goals")
    assert goal_proof.check.source_version == "fixture-v1"


async def test_disabled_fragrance_flag_does_not_require_a_false_product_trait():
    run, _ = await execution(
        "product",
        "search",
        conditions=(
            condition("category", "skincare"),
            condition("fragrance_free", False),
            condition(
                "ingredient_conditions", [{"ingredient_name": "향료", "operator": "includes"}]
            ),
        ),
    )
    raw = option_result()
    raw.items[0].checks.append(
        OptionCheck(
            condition="ingredient",
            verdict="MATCH",
            reason="verified_present",
            ingredient_name="향료",
            operator="includes",
            source_ref="fixture:label",
            source_version="fixture-v1",
            evidence_id="label-1",
        )
    )
    catalog = AsyncMock()
    catalog.search_options.return_value = raw
    result = (await execute_specialist_read(run, SpecialistRuntime(catalog=catalog))).result
    assert result.outcome == "fulfilled"
    sent = catalog.search_options.call_args.args[0]
    assert sent.fragrance_free is False and sent.ingredient_conditions[0].operator == "includes"
    assert not any(e.field == "fragrance_free" for e in result.condition_checks)


async def test_multiple_concerns_keep_native_relevant_candidate_semantics():
    run, _ = await execution(
        "skin",
        "consult",
        conditions=(condition("skin_goals", ["dryness", "pores"]),),
        requirements=(RequirementDelta(field="include_explanation", value=False, quote="fixture"),),
    )
    raw = option_result(("수분 크림", "모공 세럼"))
    rows = []
    for i, (product, goal) in enumerate(zip(raw.products, ("dryness", "pores"), strict=True), 1):
        row = match(goal)
        row["product"].update(product.model_dump(by_alias=True))
        row["optionId"] = f"sale-{i}"
        rows.append(row)
    catalog, skincare = AsyncMock(), AsyncMock()
    catalog.search_options.return_value = raw
    skincare.recommend.return_value = SkincareRecommendation.model_validate(
        payload(("dryness", "pores"), matches=rows)
    )
    result = (
        await execute_specialist_read(run, SpecialistRuntime(catalog=catalog, skincare=skincare))
    ).result
    assert result.outcome == "fulfilled" and len(result.display.eligible) == 2
    assert skincare.recommend.call_args.args[0].goals == ["dryness", "pores"]


async def test_model_budget_is_checked_before_provider_call():
    run, authority = await execution()
    blocked = RequestBudget(
        run.budget.request_id, BudgetLimits(60, 5, 0, 200000, Decimal("10"), 1, 1)
    )
    run = replace(run, budget=blocked)
    authority.budget = blocked
    model = AnswerModel()
    with pytest.raises(BudgetExceeded) as caught:
        await execute_specialist_read(
            run, SpecialistRuntime(llm=model, model_accounting=accounting())
        )
    assert caught.value.code == "model_call_limit" and model.calls == []


def test_color_read_snapshot_checks_full_value_and_version():
    from app.schemas.consultation_execution import MemorySelection
    from app.services.consultation_specialist_service import _selected_memories
    from tests.test_unified_consultation_service import color_memory

    memory = color_memory()
    selection = MemorySelection(
        memory_id=memory.id,
        version=memory.version,
        key="makeup.color",
        area="lip",
        family="coral",
        value_fingerprint=fingerprint(memory.structured.value),
    )
    source = SimpleNamespace(input=SimpleNamespace(memory_selection=(selection,)))
    assert _selected_memories(source, SimpleNamespace(memories=(memory,))) == (memory,)
    for altered in (
        replace(memory, version=2),
        replace(
            memory,
            structured=memory.structured.model_copy(
                update={
                    "value": {"area": "lip", "family": "pink"},
                }
            ),
        ),
    ):
        with pytest.raises(ContractViolation, match="runtime_memory_snapshot_changed"):
            _selected_memories(source, SimpleNamespace(memories=(altered,)))
