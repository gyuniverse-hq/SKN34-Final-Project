"""AB branch integration with prepared semantic fixtures; no natural-language accuracy claim."""

from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.core.config import get_settings
from app.core.errors import ApiError, UpstreamError
from app.core.request_budget import BudgetLimits, RequestBudget
from app.schemas.catalog import CatalogIngredients
from app.schemas.chat import (
    BeautyContext,
    BeautyFilters,
    ChatRequest,
    IngredientFilter,
    PendingClarification,
)
from app.schemas.consultation_execution import DisplayAgreement, MemorySelection
from app.schemas.consultation_request import (
    CanonicalRequestState,
    Condition,
    ConditionDelta,
    ProductReference,
    RequestEnvelope,
    RequirementDelta,
    ResultSetReference,
    ResultSnapshot,
    SemanticProposal,
    TaskDelta,
    TaskSnapshot,
)
from app.schemas.consultation_task import ConsultationTaskRequest, ProductRequirement
from app.schemas.memory import ConsultationMemory, StructuredMemoryValue
from app.schemas.skincare_recommendation import SkincareRecommendation
from app.schemas.specialist_read import NativeReadContext, StyleReadFocus
from app.schemas.style_recipe import StyleContext
from app.services.chat_service import ChatService
from app.services.consultation_ab_service import ABReadConnector, ABReadPlan
from app.services.consultation_execution_contract import validate_specialist_result
from app.services.consultation_parent_graph import run_independent_reads
from app.services.consultation_request_contract import ContractViolation
from app.services.consultation_task_adapter import fingerprint
from app.services.specialist_read_runtime import SpecialistRuntime
from tests.test_beauty_consultation import product
from tests.test_chat_session_service import Repository, access, first_turn
from tests.test_common_specialist_contracts import option_result
from tests.test_consultation_execution_contract import (
    Runtime,
    product_response,
    registered_recipe,
    result_for,
    style_execution,
    task,
)
from tests.test_consultation_execution_contract import no_network as no_network
from tests.test_ingredient_consultation import evidence
from tests.test_skincare_recommendation_tool import match, payload
from tests.test_specialist_read_boundary import (
    AnswerModel,
    accounting,
    condition,
    ref,
    selected_look,
    selected_product,
)
from tests.test_style_recipe import StyleCatalog

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("no_network")]
OWNER = "guest:fixture"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def flags(monkeypatch):
    monkeypatch.setattr(get_settings(), "g8_enabled", False)
    monkeypatch.setattr(get_settings(), "g1_supervisor_enabled", False)
    monkeypatch.setattr(get_settings(), "g5_enabled", True)


def request(**kwargs):
    return ChatRequest(message="fixture", locale="ko", request_id=uuid4(), **kwargs)


def preparation(
    req,
    capability="product",
    operation="search",
    *,
    state=None,
    proposal=None,
    runtime=None,
    conditions=(),
    refs=(),
    requirements=(),
    context=None,
    memory_selection=(),
    principal=OWNER,
    limits=None,
    budget=None,
):
    env = RequestEnvelope(req, state or CanonicalRequestState())
    if proposal is None:
        proposal = SemanticProposal(
            mode="tasks",
            new_tasks=(
                task(
                    capability,
                    operation,
                    "T1",
                    conditions=conditions,
                    references=refs,
                    requirements=requirements,
                ),
            ),
        )
    authority = Runtime(env, frozenset({(capability, operation)}))
    authority.authority = replace(
        authority.authority, scope=replace(authority.authority.scope, principal_key=principal)
    )
    authority.budget = budget or RequestBudget(
        authority.authority.scope.request_id,
        limits or BudgetLimits(60, 100, 20, 200000, Decimal("10"), 1, 1),
    )
    return ABReadPlan(
        env,
        proposal,
        authority.authority,
        authority.budget,
        runtime or SpecialistRuntime(),
        context or NativeReadContext(),
        memory_selection,
    )


def connected(factory, *, boundary="single", sessions=None):
    events, visited, plans = [], [], []

    def source(req, selected, capability):
        visited.append((selected, capability))
        if selected != boundary:
            return None
        plan = factory(req)
        plans.append(plan)
        return plan

    connector = ABReadConnector(source, observe=events.append)
    service = ChatService(
        None, SimpleNamespace(configured=False), sessions=sessions, ab_reads=connector
    )
    return service, events, visited, plans


async def test_direct_answer_enters_existing_single_branch_without_extra_model_or_tool():
    service, events, visited, plans = connected(
        lambda req: preparation(
            req,
            "general",
            "explain",
            proposal=SemanticProposal(mode="direct", answer="Prepared answer"),
        )
    )
    result = await service.answer(request(), OWNER)
    assert result.answer == "Prepared answer" and result.products == []
    assert visited == [("single", None)]
    assert events[0].outcome == "direct" and events[0].budget.calls == 0
    assert plans[0].envelope.state.tasks == ()


async def test_reg_t02_existing_single_branch_uses_exact_option_and_ingredient_evidence(
    monkeypatch,
):
    catalog = AsyncMock()
    p = product("a", 12000)
    p.shades[0].id = "a-03"
    catalog.get_product.return_value = p
    catalog.get_product_option.return_value = SimpleNamespace(
        product_id="a", option_id="option-a", ar_shade_id="a-03"
    )
    catalog.get_ingredients.return_value = CatalogIngredients.model_validate(evidence(name="향료"))
    service, events, _, _ = connected(
        lambda req: preparation(
            req,
            "product",
            "ingredient_check",
            state=CanonicalRequestState(**selected_product("a", "a-03", "option-a")),
            refs=(ref(),),
            runtime=SpecialistRuntime(catalog=catalog),
            conditions=(
                condition(
                    "ingredient_conditions", [{"ingredient_name": "향료", "operator": "includes"}]
                ),
            ),
        )
    )
    monkeypatch.setattr(
        service, "_run_supervisor", AsyncMock(side_effect=AssertionError("no fallback"))
    )
    result = await service.answer(request(), OWNER)
    assert events[0].outcome == "fulfilled"
    assert result.ingredient_results[0].option_id == "option-a"
    assert catalog.get_ingredients.call_args.args == ("a", "a-03")
    assert not result.memory_proposal and not result.ar_result


async def test_reg_t04_approved_memory_reaches_native_profile_and_g7_fence():
    memory = ConsultationMemory(
        id=uuid4(),
        version=2,
        structured=StructuredMemoryValue(
            key="skin.type", kind="profile", value={"type": "dry"}, display_value="건성"
        ),
    )
    selected = MemorySelection(memory_id=memory.id, version=2, value_fingerprint=fingerprint("dry"))
    canonical = TaskSnapshot(
        task_id="T1",
        capability="product",
        operation="recommend_profile",
        conditions_known=True,
        conditions=(
            Condition(
                field="skin_type",
                value="dry",
                origin="approved_memory",
                strength="preference",
                source_ref=str(memory.id),
                source_version=2,
            ),
        ),
    )
    state = CanonicalRequestState(plan_id=uuid4(), tasks=(canonical,))
    proposal = SemanticProposal(
        mode="tasks",
        plan_id=state.plan_id,
        version=state.version,
        changes=(TaskDelta(task_id="T1", operation="update", quote="fixture"),),
    )
    catalog, skincare = AsyncMock(), AsyncMock()
    raw = option_result()
    row = match("dryness", ["skinProfile"])
    row["product"].update(raw.products[0].model_dump(by_alias=True))
    row["optionId"] = "sale-1"
    skincare.recommend.return_value = SkincareRecommendation.model_validate(
        payload(("dryness",), matches=[row])
    )
    catalog.search_options.return_value = raw
    req = request(conversation_id=uuid4(), expected_conversation_version=0)
    req._consultation_memories = (memory,)
    receipt = SimpleNamespace(
        owner_id="fixture",
        conversation_id=req.conversation_id,
        request_id=req.request_id,
        check_active=AsyncMock(),
    )
    req._g7_execution = receipt
    service, events, _, _ = connected(
        lambda incoming: preparation(
            incoming,
            "product",
            "recommend_profile",
            state=state,
            proposal=proposal,
            principal="user:fixture",
            memory_selection=(selected,),
            runtime=SpecialistRuntime(
                catalog=catalog, skincare=skincare, memories=(memory,), g7_execution=receipt
            ),
        )
    )
    result = await service.answer(req, "user:fixture")
    assert result.applied_memories[0].memory_id == memory.id
    assert events[0].result.result.memory_use[0].application.memory_id == memory.id
    assert skincare.recommend.call_args.args[0].intent_mode == "profile_only"
    assert receipt.check_active.await_count > 2
    assert not result.conversation  # The enclosing ConversationService is the sole writer.


async def test_reg_t05_delta_preserves_kind_budget_and_recommendation_when_explanation_is_withdrawn(
    monkeypatch,
):
    monkeypatch.setattr(get_settings(), "g8_enabled", True)
    monkeypatch.setattr(
        "app.services.consultation_intent_service.prepare_entry", AsyncMock(return_value=None)
    )
    conditions = tuple(
        Condition(
            field=f,
            value=v,
            origin="prior_user",
            strength="required",
            source_ref="previous",
            source_quote="previous",
        )
        for f, v in (
            ("skin_goals", ["dryness"]),
            ("product_requirement", {"kind": "cream"}),
            ("max_price_krw", 20000),
            ("price_basis", "collected_snapshot"),
        )
    )
    state = CanonicalRequestState(
        plan_id=uuid4(),
        tasks=(
            TaskSnapshot(
                task_id="T1",
                capability="skin",
                operation="consult",
                conditions_known=True,
                conditions=conditions,
            ),
        ),
    )
    proposal = SemanticProposal(
        mode="tasks",
        plan_id=state.plan_id,
        version=1,
        changes=(
            TaskDelta(
                task_id="T1",
                operation="update",
                quote="fixture",
                condition_changes=(
                    ConditionDelta(
                        field="max_price_krw", action="set", value=30000, quote="fixture"
                    ),
                ),
                requirement_changes=(
                    RequirementDelta(field="include_explanation", value=False, quote="fixture"),
                ),
            ),
        ),
    )
    catalog, skincare = AsyncMock(), AsyncMock()
    raw = option_result(("수분 크림", "보습 세럼"))
    rows = []
    for i, p in enumerate(raw.products, 1):
        row = match("dryness")
        row["product"].update(p.model_dump(by_alias=True))
        row["optionId"] = f"sale-{i}"
        rows.append(row)
    catalog.search_options.return_value = raw
    skincare.recommend.return_value = SkincareRecommendation.model_validate(
        payload(("dryness",), matches=rows)
    )
    service, events, _, _ = connected(
        lambda req: preparation(
            req,
            "skin",
            "consult",
            state=state,
            proposal=proposal,
            runtime=SpecialistRuntime(catalog=catalog, skincare=skincare),
        )
    )
    result = await service.answer(request(), OWNER)
    assert events[0].outcome == "fulfilled" and result.knowledge is None
    assert [r.product_id for r in events[0].result.result.display.eligible] == ["p1"]
    assert catalog.search_options.call_args.args[0].max_price_krw == 30000
    assert skincare.recommend.await_count == 1


async def test_u_s09_01_existing_session_keeps_original_order_and_commits_once(monkeypatch):
    monkeypatch.setattr("app.services.chat_service.legacy_owner_access", access)
    repo, catalog = Repository(), AsyncMock()
    catalog.get_product.return_value = option_result(("first", "second")).products[1]
    canonical = CanonicalRequestState(
        result_snapshots=(
            ResultSnapshot(
                snapshot_id="R1",
                revision=1,
                display_unit="product_card",
                source_task_id="P0",
                entities=(ProductReference(product_id="p1"), ProductReference(product_id="p2")),
            ),
        )
    )
    context = BeautyContext(
        issued_at=1,
        filters=BeautyFilters(),
        candidate_ids=["p1", "p2"],
        scope_ids=["p1", "p2"],
        selected_product_id="p1",
    )
    service, events, _, _ = connected(
        lambda req: preparation(
            req,
            "product",
            "price",
            state=canonical,
            refs=(
                ResultSetReference(
                    snapshot_id="R1", revision=1, display_unit="product_card", position=2
                ),
            ),
            context=NativeReadContext(product=context),
            runtime=SpecialistRuntime(catalog=catalog),
        ),
        boundary="session",
        sessions=repo,
    )
    _, bootstrap = await first_turn(repo)
    repo.state.context = context.model_copy(deep=True)
    incoming_context = context.model_copy(
        deep=True, update={"session": bootstrap.chat_context.session}
    )
    req = request(request_type="beauty_consultation", chat_context=incoming_context)
    first = await service.answer(req, OWNER)
    assert first.chat_context.candidate_ids == ["p1", "p2"]
    assert first.chat_context.selected_product_id == "p1" and len(repo.writes) == 2
    assert events[0].result.result.display.requested[0].product_id == "p2"
    retry = req.model_copy(deep=True)
    replayed = await service.answer(retry, OWNER)
    assert replayed.answer == first.answer and len(repo.writes) == 2
    assert catalog.get_product.await_count == 1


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
async def test_selected_look_branch_distinguishes_registered_products_and_general_advice(
    operation, focus
):
    catalog = StyleCatalog()
    service, events, _, _ = connected(
        lambda req: preparation(
            req,
            "style",
            operation,
            state=CanonicalRequestState(**selected_look()),
            refs=(ref("look"),),
            context=NativeReadContext(style_focus=focus),
            runtime=SpecialistRuntime(catalog=catalog),
        ),
        boundary="style",
    )
    result = await service.answer(
        request(
            request_type="style_consultation",
            style_context=StyleContext(kind="video", look_id="ST-A"),
        ),
        OWNER,
    )
    assert events[0].outcome == "fulfilled" and result.style_recipe.look_id == "ST-A"


@pytest.mark.parametrize(
    "fault,code",
    [
        ("principal", "ab_request_scope_mismatch"),
        ("request", "ab_request_scope_mismatch"),
        ("memory", "ab_memory_snapshot_mismatch"),
        ("branch", "ab_branch_capability_mismatch"),
        ("stale", "unknown_plan"),
        ("multiple", "ab_single_task_boundary_required"),
    ],
)
async def test_invalid_preparation_is_terminal_and_never_calls_legacy_or_catalog(
    fault, code, monkeypatch
):
    catalog = AsyncMock()

    def factory(req):
        plan = preparation(
            req,
            conditions=(condition("category", "skincare"),),
            runtime=SpecialistRuntime(catalog=catalog),
        )
        if fault == "principal":
            return replace(
                plan,
                authority=replace(
                    plan.authority, scope=replace(plan.authority.scope, principal_key="guest:other")
                ),
            )
        if fault == "request":
            return replace(plan, envelope=RequestEnvelope(req.model_copy(), plan.envelope.state))
        if fault == "memory":
            return replace(plan, runtime=replace(plan.runtime, memories=()))
        if fault == "multiple":
            return replace(
                plan,
                proposal=SemanticProposal(
                    mode="tasks",
                    new_tasks=(task("product", "search", "T1"), task("general", "explain", "T2")),
                ),
            )
        if fault == "stale":
            return replace(
                plan,
                proposal=SemanticProposal(
                    mode="tasks", plan_id=uuid4(), version=1, new_tasks=plan.proposal.new_tasks
                ),
            )
        return plan

    boundary = "parent" if fault == "branch" else "single"
    service, events, _, _ = connected(factory, boundary=boundary)
    monkeypatch.setattr(
        service, "_run_supervisor", AsyncMock(side_effect=AssertionError("no fallback"))
    )
    with pytest.raises(ApiError) as caught:
        if fault == "branch":
            await service._dispatch_parent_read("skin", request(), principal_key=OWNER)
        else:
            await service.answer(request(), OWNER)
    assert caught.value.code == "consultation_plan_invalid"
    assert events[0].rejection_code == code
    catalog.search_options.assert_not_awaited()
    catalog.get_product.assert_not_awaited()


async def test_parent_boundary_forwards_partial_result_without_owning_parent_or_retry():
    catalog = AsyncMock()
    raw = option_result()
    service, events, _, plans = connected(
        lambda req: preparation(
            req,
            conditions=(condition("category", "skincare"), condition("texture", "matte")),
            runtime=SpecialistRuntime(catalog=catalog),
        ),
        boundary="parent",
    )
    catalog.search_options.return_value = raw
    result = await service._dispatch_parent_read("product", request(), principal_key=OWNER)
    assert events[0].outcome == "partial" and result.products == []
    assert result._consultation_parent is None
    assert plans[0].budget.snapshot().read_retries == ()


async def test_budget_exhaustion_does_not_retry_or_fall_back(monkeypatch):
    model = AnswerModel()

    def factory(req):
        return preparation(
            req,
            "general",
            "explain",
            runtime=SpecialistRuntime(llm=model, model_accounting=accounting()),
            limits=BudgetLimits(60, 100, 0, 100000, Decimal("10"), 1, 1),
        )

    service, events, _, _ = connected(factory)
    monkeypatch.setattr(
        service, "_run_supervisor", AsyncMock(side_effect=AssertionError("no fallback"))
    )
    with pytest.raises(ApiError, match="limit reached"):
        await service.answer(request(), OWNER)
    assert events[0].rejection_code == "model_call_limit" and model.calls == []


@pytest.mark.parametrize("body", ["AR에 적용해줘", "내 피부가 건성인 것을 기억해줘"])
async def test_explicit_ar_and_memory_writes_do_not_enter_read_connector(body):
    def source(*args):
        pytest.fail("Protected actions cannot enter AB reads")

    service = ChatService(None, SimpleNamespace(configured=False), ab_reads=ABReadConnector(source))
    req = request()
    req.message = body
    assert await service._try_ab_read(req, OWNER, "single") is None


async def test_unselected_boundary_preserves_existing_fallback(monkeypatch):
    service = ChatService(
        None, SimpleNamespace(configured=False), ab_reads=ABReadConnector(lambda *args: None)
    )
    from app.schemas.chat import ChatResponse

    old = AsyncMock(return_value=ChatResponse(answer="Legacy reply", products=[]))
    monkeypatch.setattr(service, "_run_supervisor", old)
    assert (await service.answer(request(), OWNER)).answer == "Legacy reply"
    old.assert_awaited_once()


async def test_source_cannot_modify_request_then_fall_back():
    def source(req, *args):
        req.message = "changed"
        return None

    service = ChatService(None, SimpleNamespace(configured=False), ab_reads=ABReadConnector(source))
    with pytest.raises(ApiError) as caught:
        await service.answer(request(), OWNER)
    assert caught.value.code == "consultation_plan_invalid"


async def test_tool_error_remains_typed_without_an_implicit_retry():
    catalog = AsyncMock()
    catalog.search_options.side_effect = UpstreamError("synthetic failure")
    service, events, _, _ = connected(
        lambda req: preparation(
            req,
            conditions=(condition("category", "skincare"),),
            runtime=SpecialistRuntime(catalog=catalog),
        )
    )
    result = await service.answer(request(), OWNER)
    assert events[0].outcome == "error" and not result.products
    assert catalog.search_options.await_count == 1


async def test_projected_response_does_not_mutate_validated_result_for_later_bindings():
    service, events, _, _ = connected(
        lambda req: preparation(
            req,
            "general",
            "explain",
            runtime=SpecialistRuntime(llm=AnswerModel(), model_accounting=accounting()),
        )
    )
    req = request()
    req.chat_context = BeautyContext(issued_at=1, filters=BeautyFilters())
    # Exercise the boundary directly so unrelated legacy session-routing decisions do not run.
    result = await service._try_ab_read(req, OWNER, "single")
    assert result.chat_context == req.chat_context
    validated = events[0].result
    assert validated.result_fingerprint == fingerprint(validated.result)
    assert validated.result.payload.chat_context is None


async def pending_session():
    repo = Repository()
    _, bootstrap = await first_turn(repo)
    repo.state.context = BeautyContext(
        issued_at=1,
        filters=BeautyFilters(),
        candidate_ids=["a"],
        scope_ids=["a"],
        selected_product_id="a",
    )
    pending = PendingClarification(
        id=uuid4(),
        missing_slot="shade",
        product_id="a",
        result_set_id=repo.state.result_set_id,
        created_request_id=repo.state.last_request_id,
        created_state_version=1,
        expires_at=repo.state.expires_at,
        ingredient_conditions=[IngredientFilter(ingredient_name="향료", operator="includes")],
    )
    repo.state.pending_clarification = pending
    return (
        repo,
        pending,
        repo.state.context.model_copy(
            deep=True, update={"session": bootstrap.chat_context.session}
        ),
    )


async def test_u_s04_01_general_topic_preserves_pending_question_then_resumes_exact_ingredient_read(
    monkeypatch,
):
    monkeypatch.setattr(get_settings(), "g1_supervisor_enabled", True)
    monkeypatch.setattr("app.services.chat_service.legacy_owner_access", access)
    repo, pending, ctx = await pending_session()
    catalog = AsyncMock()
    p = product("a", 12000)
    p.shades[0].id = "a-03"
    catalog.get_product.return_value = p
    catalog.get_product_option.return_value = SimpleNamespace(
        product_id="a", option_id="option-a", ar_shade_id="a-03"
    )
    catalog.get_ingredients.return_value = CatalogIngredients.model_validate(evidence(name="향료"))

    def factory(req):
        if req.clarification_id is None:
            return preparation(
                req,
                "general",
                "explain",
                proposal=SemanticProposal(mode="direct", answer="Other topic"),
            )
        return preparation(
            req,
            "product",
            "ingredient_check",
            state=CanonicalRequestState(**selected_product("a", "a-03", "option-a")),
            refs=(ref(),),
            conditions=(
                condition(
                    "ingredient_conditions", [{"ingredient_name": "향료", "operator": "includes"}]
                ),
            ),
            context=NativeReadContext(
                product=req.chat_context.model_copy(deep=True, update={"session": None})
            ),
            runtime=SpecialistRuntime(catalog=catalog),
        )

    service, events, _, _ = connected(factory, boundary="session", sessions=repo)
    changed_topic = await service.answer(
        request(request_type="beauty_consultation", chat_context=ctx), OWNER
    )
    assert changed_topic.pending_clarification == pending
    assert repo.state.pending_clarification == pending
    catalog.get_ingredients.assert_not_awaited()
    resumed = await service.answer(
        request(
            request_type="beauty_consultation",
            chat_context=changed_topic.chat_context,
            clarification_id=pending.id,
        ),
        OWNER,
    )
    assert resumed.ingredient_results[0].verified and resumed.pending_clarification is None
    assert repo.state.pending_clarification is None
    assert catalog.get_ingredients.call_args.args == ("a", "a-03")
    assert [event.outcome for event in events] == ["direct", "fulfilled"]
    assert len(repo.writes) == 3  # Bootstrap plus exactly one store per AB turn.


@pytest.mark.parametrize("fault", ["target", "conditions", "direct"])
async def test_pending_answer_cannot_change_original_target_or_ingredient_conditions(
    fault, monkeypatch
):
    monkeypatch.setattr(get_settings(), "g1_supervisor_enabled", True)
    monkeypatch.setattr("app.services.chat_service.legacy_owner_access", access)
    repo, pending, ctx = await pending_session()
    catalog = AsyncMock()

    def factory(req):
        if fault == "direct":
            return preparation(
                req,
                "general",
                "explain",
                proposal=SemanticProposal(mode="direct", answer="Not resolved"),
            )
        return preparation(
            req,
            "product",
            "ingredient_check",
            state=CanonicalRequestState(
                **selected_product("other" if fault == "target" else "a", "a-03")
            ),
            refs=(ref(),),
            conditions=()
            if fault == "conditions"
            else (
                condition(
                    "ingredient_conditions", [{"ingredient_name": "향료", "operator": "includes"}]
                ),
            ),
            runtime=SpecialistRuntime(catalog=catalog),
        )

    service, events, _, _ = connected(factory, boundary="session", sessions=repo)
    with pytest.raises(ApiError) as caught:
        await service.answer(
            request(
                request_type="beauty_consultation", chat_context=ctx, clarification_id=pending.id
            ),
            OWNER,
        )
    assert caught.value.code == "consultation_plan_invalid"
    assert events[0].rejection_code.startswith("ab_pending_")
    assert repo.state.pending_clarification == pending and len(repo.writes) == 1
    catalog.get_product.assert_not_awaited()
    catalog.get_ingredients.assert_not_awaited()


async def test_real_g7_receipt_revocation_between_tool_calls_stops_execution():
    catalog = AsyncMock()
    req = request(conversation_id=uuid4(), expected_conversation_version=0)
    active = [True]

    async def check_active():
        if not active[0]:
            raise ApiError(409, "revoked", "request_interrupted")

    async def product_read(*args):
        active[0] = False
        return product("a", 12000)

    receipt = SimpleNamespace(
        owner_id="fixture",
        conversation_id=req.conversation_id,
        request_id=req.request_id,
        check_active=check_active,
    )
    req._g7_execution = receipt
    catalog.get_product.side_effect = product_read
    service, events, _, _ = connected(
        lambda incoming: preparation(
            incoming,
            "product",
            "ingredient_check",
            principal="user:fixture",
            state=CanonicalRequestState(**selected_product("a", "a-03")),
            refs=(ref(),),
            runtime=SpecialistRuntime(catalog=catalog, g7_execution=receipt),
        )
    )
    with pytest.raises(ApiError) as caught:
        await service.answer(req, "user:fixture")
    assert caught.value.code == "request_interrupted"
    catalog.get_ingredients.assert_not_awaited()
    assert events == []


async def test_legacy_unknown_operation_is_not_inferred_from_current_implementation():
    state = CanonicalRequestState(
        plan_id=uuid4(), tasks=(TaskSnapshot(task_id="T1", capability="product"),)
    )
    proposal = SemanticProposal(
        mode="tasks",
        plan_id=state.plan_id,
        version=1,
        changes=(TaskDelta(task_id="T1", operation="update", quote="fixture"),),
    )
    catalog = AsyncMock()
    service, events, _, _ = connected(
        lambda req: preparation(
            req, state=state, proposal=proposal, runtime=SpecialistRuntime(catalog=catalog)
        )
    )
    with pytest.raises(ApiError) as caught:
        await service.answer(request(), OWNER)
    assert caught.value.code == "consultation_plan_invalid"
    assert events[0].rejection_code == "legacy_operation_unknown"
    catalog.search_options.assert_not_awaited()


async def test_u_s09_04_actual_compare_success_is_retained_when_other_parent_read_fails():
    req = request()
    req.request_id = uuid4()  # A server request ID, independent from public chat field filtering.
    budget = RequestBudget(req.request_id, BudgetLimits(60, 100, 0, 100000, Decimal("1"), 1, 1))
    catalog = AsyncMock()
    products = option_result(("first", "second")).products
    catalog.get_product.side_effect = lambda pid: next(p for p in products if p.id == pid)
    catalog.get_style_look.side_effect = UpstreamError("synthetic style failure")
    state = CanonicalRequestState(
        result_snapshots=(
            ResultSnapshot(
                snapshot_id="R1",
                revision=1,
                display_unit="product_card",
                source_task_id="P0",
                entities=tuple(ProductReference(product_id=p.id) for p in products),
            ),
        )
    )
    events = []

    def source(incoming, boundary, capability):
        assert boundary == "parent"
        if capability == "product":
            return preparation(
                incoming,
                "product",
                "compare",
                state=state,
                refs=tuple(
                    ResultSetReference(
                        snapshot_id="R1", revision=1, display_unit="product_card", position=i
                    )
                    for i in (1, 2)
                ),
                budget=budget,
                runtime=SpecialistRuntime(catalog=catalog),
            )
        return preparation(
            incoming,
            "style",
            "registered_products",
            state=CanonicalRequestState(**selected_look()),
            refs=(ref("look"),),
            budget=budget,
            runtime=SpecialistRuntime(catalog=catalog),
        )

    service = ChatService(
        None,
        SimpleNamespace(configured=False),
        ab_reads=ABReadConnector(source, observe=events.append),
    )

    async def compare():
        return await service._dispatch_parent_read("product", req, principal_key=OWNER)

    async def style():
        return await service._dispatch_parent_read("style", req, principal_key=OWNER)

    parent, results, _ = await run_independent_reads(
        "fixture",
        {"product": compare, "style": style},
        {},
        requests={
            key: ConsultationTaskRequest(
                task_id=key, capability=key, inputs={"objective": "fixture"}
            )
            for key in ("product", "style")
        },
    )
    assert {task.task_id: task.status for task in parent.tasks} == {
        "product": "completed",
        "style": "failed",
    }
    assert [p.id for p in results["product"].products] == ["p1", "p2"]
    assert [(event.outcome, event.rejection_code) for event in events] == [
        ("fulfilled", None),
        ("error", None),
    ]
    assert catalog.get_product.await_count == 2 and catalog.get_style_look.await_count == 1
    assert dict(budget.snapshot().calls_by_kind) == {"specialist": 2, "read": 3}
    assert "_specialist_read_result" not in results["product"].model_dump()
    assert "specialistReadResult" not in results["product"].model_json_schema()["properties"]


@pytest.mark.parametrize("fault", ["operation", "kind"])
async def test_parent_selected_operation_and_required_kind_cannot_be_overwritten(fault):
    req = request()
    req._product_contract_required = True
    req._product_operation = "compare" if fault == "operation" else "search"
    req._product_requirement = ProductRequirement(kind="cream")
    catalog = AsyncMock()
    service, events, _, _ = connected(
        lambda incoming: preparation(
            incoming,
            conditions=(condition("category", "skincare"),),
            runtime=SpecialistRuntime(catalog=catalog),
        ),
        boundary="parent",
    )
    with pytest.raises(ApiError):
        await service._dispatch_parent_read("product", req, principal_key=OWNER)
    assert events[0].rejection_code == "ab_parent_product_contract_changed"
    catalog.search_options.assert_not_awaited()


async def test_reference_outside_restored_context_asks_for_input_before_catalog_io():
    catalog = AsyncMock()
    context = NativeReadContext(
        product=BeautyContext(
            issued_at=1,
            filters=BeautyFilters(),
            candidate_ids=["original"],
            scope_ids=["original"],
            selected_product_id="original",
        )
    )
    service, events, _, _ = connected(
        lambda req: preparation(
            req,
            "product",
            "ingredient_check",
            state=CanonicalRequestState(**selected_product("other", "other-shade")),
            refs=(ref(),),
            context=context,
            runtime=SpecialistRuntime(catalog=catalog),
        )
    )
    response = await service.answer(request(), OWNER)
    assert events[0].outcome == "needs_input" and response.products == []
    assert events[0].result.result.reason == "product_reference_outside_native_context"
    assert context.product.candidate_ids == ["original"] and context.product.shade_selections == {}
    catalog.get_product.assert_not_awaited()


@pytest.mark.parametrize("fault", ["owner", "unscoped"])
async def test_g7_receipt_cannot_be_reused_for_another_owner_or_stateless_request(fault):
    req = (
        request(conversation_id=uuid4(), expected_conversation_version=0)
        if fault == "owner"
        else request()
    )
    receipt = SimpleNamespace(
        owner_id="other" if fault == "owner" else "fixture",
        conversation_id=req.conversation_id or uuid4(),
        request_id=req.request_id,
        check_active=AsyncMock(),
    )
    req._g7_execution = receipt
    catalog = AsyncMock()
    service, events, _, _ = connected(
        lambda incoming: preparation(
            incoming,
            principal="user:fixture",
            runtime=SpecialistRuntime(catalog=catalog, g7_execution=receipt),
        )
    )
    with pytest.raises(ApiError) as caught:
        await service.answer(req, "user:fixture")
    assert caught.value.code == "consultation_plan_invalid"
    assert events[0].rejection_code == "ab_execution_receipt_mismatch"
    catalog.search_options.assert_not_awaited()


@pytest.mark.parametrize(
    "outcome,status,native_status",
    [("fulfilled", "completed", "ready"), ("error", "failed", "error")],
)
async def test_registered_products_still_require_metadata_when_they_are_shown(
    outcome, status, native_status
):
    execution = await style_execution("registered_products")
    response = product_response(style_recipe=registered_recipe(), style_status=native_status)
    result = result_for(
        execution.request,
        response,
        status=status,
        outcome=outcome,
        reason="native_read_error" if outcome == "error" else None,
        limitations=["native_read_error"] if outcome == "error" else [],
        display=DisplayAgreement(requested=(ProductReference(product_id="p1"),)),
    )
    with pytest.raises(ContractViolation) as caught:
        validate_specialist_result(execution, result)
    assert caught.value.code == "registered_product_provenance_missing"
