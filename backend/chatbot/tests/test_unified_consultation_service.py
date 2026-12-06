"""Single-controller contracts using scripted model output and fake native readers."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.core.config import get_settings
from app.core.errors import ApiError, UpstreamError
from app.core.request_budget import BudgetLimits
from app.schemas.catalog import CatalogIngredients
from app.schemas.chat import (
    BeautyContext,
    BeautyFilters,
    ChatRequest,
    ChatResponse,
    RecentChatMessage,
)
from app.schemas.consultation_request import (
    CanonicalRequestState,
    Condition,
    ConditionDelta,
    MemoryNeed,
    ProductReference,
    RequirementDelta,
    ResultSetReference,
    ResultSnapshot,
    SemanticProposal,
    TaskDelta,
    TaskSnapshot,
)
from app.schemas.memory import ConsultationMemory, StructuredMemoryValue
from app.schemas.skincare_recommendation import SkincareRecommendation
from app.schemas.specialist_read import NativeReadContext, StyleReadFocus
from app.services.chat_service import ChatService
from app.services.consultation_ab_service import ABReadConnector
from app.services.consultation_task_adapter import fingerprint
from app.services.general_consultation_service import READ_ROUTING_POLICY
from app.services.knowledge_service import KnowledgeService
from app.services.specialist_read_runtime import SpecialistRuntime
from app.services.unified_consultation_service import UnifiedConsultationService, UnifiedRequest
from app.services.unified_response_service import FinalResponseUnavailable
from tests.test_beauty_consultation import product
from tests.test_chat_session_service import Repository, access, first_turn
from tests.test_common_specialist_contracts import option_result
from tests.test_consultation_ab_service import OWNER, pending_session, preparation, request
from tests.test_consultation_execution_contract import no_network as no_network
from tests.test_consultation_execution_contract import task
from tests.test_ingredient_consultation import evidence
from tests.test_knowledge_service import Model, Retrieval
from tests.test_skincare_recommendation_tool import match, payload
from tests.test_specialist_read_boundary import (
    accounting,
    condition,
    ref,
    selected_look,
    selected_product,
)
from tests.test_style_recipe import StyleCatalog

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("no_network")]
READS = frozenset(
    {
        ("general", "explain"),
        ("product", "search"),
        ("product", "price"),
        ("product", "compare"),
        ("product", "ingredient_check"),
        ("product", "recommend_profile"),
        ("style", "registered_products"),
        ("style", "guide"),
        ("style", "advice"),
        ("knowledge", "consult"),
        ("skin", "consult"),
    }
)


@pytest.mark.parametrize(
    "message,count,quote,expected",
    [
        ("보습 크림 3만원으로 두개만 골라줘", 2, "두개만", 2),
        ("립 2개 보여줘", 2, "2개", 2),
        ("립 12개 보여줘", 2, "2개", None),
        ("립 두개만 보여줘", 1, "두개만", None),
        ("립 두개만 보여줘", 2, "세개", None),
        ("립 2만원 이하", 2, "2만", None),
        ("립 2개만 보여줘", 2, "2개", None),
    ],
)
def test_reference_count_requires_exact_current_count_expression(message, count, quote, expected):
    from app.services.unified_consultation_service import _checked_reference_count

    request = SimpleNamespace(message=message)
    proposal = SimpleNamespace(
        mode="tasks",
        product_set_size=None,
        reference_count=SimpleNamespace(count=count, quote=quote),
    )
    assert _checked_reference_count(request, proposal) == expected


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "missing_product",
        "wrong_product",
        "missing_option",
        "wrong_option",
        "wrong_shade",
        "synthetic",
    ],
)
async def test_recommendation_reason_revalidates_current_product_and_option(case):
    from app.services.unified_request_preparation import revalidate_recommendation_evidence
    from tests.test_unified_app_wiring import synthetic_shopping_result

    search = synthetic_shopping_result(reference=True)
    if case == "synthetic":
        search.items[0].synthetic = True
    catalog_product = product("other" if case == "wrong_product" else "a", 15000)
    option = SimpleNamespace(
        product_id="other" if case == "wrong_option" else "a",
        option_id="option-a",
        ar_shade_id="different" if case == "wrong_shade" else "real-shade",
    )

    async def read(method, *_args):
        if method == "get_product":
            return None if case == "missing_product" else catalog_product
        if method == "get_product_option":
            return None if case == "missing_option" else option
        raise AssertionError("Unexpected read")

    result = await revalidate_recommendation_evidence(search, read)
    if case != "valid":
        assert result is None
        return
    checked, refs = result
    assert [row["id"] for row in refs] == ["a"]
    assert checked.items[0].group == "REFERENCE_ONLY"
    assert any(check.verdict == "UNKNOWN" for check in checked.items[0].checks)


@pytest.mark.parametrize("fail", [False, True])
@pytest.mark.parametrize("parallelism", [1, 2, 3])
async def test_recommendation_revalidation_is_bounded_and_keeps_order(fail, parallelism):
    from app.services.unified_request_preparation import revalidate_recommendation_evidence
    from tests.test_unified_app_wiring import synthetic_shopping_result

    search = synthetic_shopping_result(reference=True)
    for option_id in ("option-b", "option-c"):
        item = search.items[0].model_copy(deep=True)
        item.option_id = option_id
        search.items.append(item)
    active = maximum = 0
    calls = []

    async def read(method, *args):
        nonlocal active, maximum
        calls.append((method, args))
        active += 1
        maximum = max(maximum, active)
        try:
            await asyncio.sleep(0)
            if method == "get_product":
                return product("a", 15000)
            if fail and args[1] == "option-b":
                raise ApiError(503, "unavailable", "catalog_unavailable")
            return SimpleNamespace(product_id="a", option_id=args[1], ar_shade_id="real-shade")
        finally:
            active -= 1

    if fail:
        with pytest.raises(ApiError, match="unavailable"):
            await revalidate_recommendation_evidence(search, read, parallelism=parallelism)
    else:
        result = await revalidate_recommendation_evidence(search, read, parallelism=parallelism)
        assert [item.option_id for item in result[0].items] == ["option-a", "option-b", "option-c"]
        assert [method for method, _ in calls].count("get_product") == 1
    assert maximum == parallelism and active == 0


async def test_recommendation_reason_returns_historical_checks_after_revalidation():
    from tests.test_unified_app_wiring import synthetic_shopping_result

    question = "왜 이 제품들 추천 된거야?"
    proposal = SemanticProposal.model_validate(
        {
            "mode": "direct",
            "answer": "모델이 추측한 이유",
            "recommendation_reason": {"quote": question},
        }
    )
    search = synthetic_shopping_result(reference=True)
    resolver = AsyncMock(
        return_value=(
            search,
            [{"id": "a", "brand": "Catalog Brand", "name": "a", "category": "lip"}],
        )
    )
    chat, _, _ = connected(
        SemanticModel(proposal),
        mutate_packet=lambda packet: replace(packet, resolve_recommendation_evidence=resolver),
    )
    response = await chat.answer(
        ChatRequest(message=question, locale="ko", request_id=uuid4()), OWNER
    )
    assert [row.id for row in response.products] == ["a"]
    assert response.option_search.items[0].group == "REFERENCE_ONLY"
    assert "이전 검사 기록" in response.answer
    assert "지금도 같거나 피부에 맞는다고 보장하지 않아요" in response.answer
    assert "모델이 추측한 이유" not in response.answer
    resolver.assert_awaited_once()


async def test_recommendation_reason_prefers_verified_v4_session_evidence():
    from app.schemas.chat import SkincareRecommendationEvidence
    from tests.test_chat_session_service import profile_evidence

    question = "이 제품들을 보습 관리에 추천한 이유를 알려줘."
    proposal = SemanticProposal.model_validate(
        {
            "mode": "direct",
            "answer": "추측한 이유",
            "recommendation_reason": {"quote": question},
        }
    )
    saved = SkincareRecommendationEvidence.model_validate(profile_evidence())
    resolver = AsyncMock(
        return_value=[
            (SimpleNamespace(id="shown", name="cream", name_ko="확인된 크림"), saved, saved.reasons)
        ]
    )
    old_checks = AsyncMock(side_effect=AssertionError("unneeded historical check"))
    chat, _, _ = connected(
        SemanticModel(proposal),
        mutate_packet=lambda packet: replace(
            packet, resolve_skincare_reason=resolver, resolve_recommendation_evidence=old_checks
        ),
    )
    response = await chat.answer(
        ChatRequest(message=question, locale="ko", request_id=uuid4()), OWNER
    )
    assert "확인된 크림" in response.answer and "보습" in response.answer
    assert "성분 2개" in response.answer and "추측한 이유" not in response.answer
    resolver.assert_awaited_once()
    old_checks.assert_not_awaited()


async def test_session_v4_reason_survives_budget_turn_and_revalidates_catalog(monkeypatch):
    import time

    from app.schemas.catalog import IngredientSelection
    from app.schemas.supervisor import SearchPlan
    from app.services.chat_session_service import load_session_scope, store_session_reply
    from tests.test_beauty_consultation import PlanLlm
    from tests.test_chat_session_service import profile_evidence, profile_read

    repo = Repository()
    initial = ChatRequest(message="첫 추천", locale="ko", request_id=uuid4())
    loaded = await load_session_scope(initial, "guest:fixture", repo, owner_access=access)
    first = ChatResponse(
        answer="추천",
        products=[{"id": "a", "brand": "테스트", "name": "크림", "category": "skincare"}],
        chat_context=BeautyContext(
            issued_at=int(time.time()),
            filters=BeautyFilters(category="skincare", option_search=True),
            candidate_ids=["a"],
            scope_ids=["a"],
            option_scope=[IngredientSelection(product_id="a", option_id="option-a")],
        ),
    )
    first._native_product_read = profile_read(
        recommendation_evidence=[profile_evidence("a", "option-a")]
    )
    first = await store_session_reply(
        initial,
        "guest:fixture",
        repo,
        None,
        None,
        first,
        loaded.request_id,
        loaded.fingerprint,
        None,
        next_pending=None,
        renewed=True,
        owner_access=access,
    )
    budget = ChatRequest(
        message="그중 3만 원 이하",
        locale="ko",
        request_type="beauty_consultation",
        request_id=uuid4(),
        chat_context=first.chat_context,
    )
    loaded_budget = await load_session_scope(budget, "guest:fixture", repo, owner_access=access)
    narrowed = first.model_copy(deep=True)
    narrowed.chat_context.filters.max_price_krw = 30000
    narrowed._native_product_read = profile_read()
    narrowed = await store_session_reply(
        budget,
        "guest:fixture",
        repo,
        loaded_budget.state,
        loaded_budget.ref,
        narrowed,
        loaded_budget.request_id,
        loaded_budget.fingerprint,
        None,
        next_pending=None,
        renewed=False,
        owner_access=access,
    )
    followup = ChatRequest(
        message="이 제품을 보습 관리에 추천한 이유를 알려줘.",
        locale="ko",
        request_type="beauty_consultation",
        request_id=uuid4(),
        chat_context=narrowed.chat_context,
    )
    catalog = AsyncMock()
    actual = product("a", 15000).model_copy(update={"shades": [], "category": "skincare"})
    catalog.get_product.return_value = actual
    catalog.search_products.return_value = [actual]
    catalog.get_product_option.return_value = SimpleNamespace(
        product_id="a", option_id="option-a", ar_shade_id=None
    )
    monkeypatch.setattr(get_settings(), "g1_supervisor_enabled", True)
    service = ChatService(None, PlanLlm(), catalog, sessions=repo)
    monkeypatch.setattr(
        service,
        "_interpret_beauty",
        AsyncMock(
            return_value=SearchPlan(
                intent="detail", scope="previous", selection="recommendation_reason"
            )
        ),
    )
    result = await service._answer_session(followup, "guest:fixture")
    assert "보습" in result.answer and "성분 2개" in result.answer
    assert "추측 금지" not in result.answer
    assert catalog.get_product.await_count >= 1
    catalog.get_product_option.assert_awaited_once_with("a", "option-a")


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "removed_history",
        "changed_state",
        "wrong_room",
        "wrong_owner",
        "missing_option",
    ],
)
async def test_legacy_persistent_recommendation_reason_uses_verified_display(case):
    from app.core.config import Settings
    from app.services.conversation_context import display_payload, updated_context
    from app.services.persistent_input_guard_service import verified_legacy_recommendation_evidence
    from app.services.unified_request_preparation import UnifiedRequestPreparation
    from tests.test_unified_app_wiring import synthetic_shopping_result

    question = "왜 이 제품들 추천 된거야?"
    room_id, source_request_id, message_id = uuid4(), uuid4(), uuid4()
    req = ChatRequest(
        message=question,
        locale="ko",
        request_id=uuid4(),
        conversation_id=room_id,
        expected_conversation_version=1,
    )
    req._g7_execution = SimpleNamespace(
        owner_id="owner",
        conversation_id=room_id,
        request_id=req.request_id,
        check_active=AsyncMock(),
    )
    search = synthetic_shopping_result(reference=True)
    first = ChatResponse(
        answer="조건을 확인한 제품입니다.",
        products=[{"id": "a", "brand": "Catalog Brand", "name": "a", "category": "lip"}],
        option_search=search,
        chat_context=BeautyContext(
            issued_at=1, filters=BeautyFilters(), candidate_ids=["a"], scope_ids=["a"]
        ),
    )
    raw = updated_context({"schemaVersion": 1}, first)
    room = SimpleNamespace(id=room_id, context_json=raw, conversation_version=1)
    message = SimpleNamespace(
        id=message_id,
        request_id=source_request_id,
        role="assistant",
        display_payload=display_payload(first, guard_decision="ALLOW"),
    )
    turn = SimpleNamespace(
        operation="chat",
        status="COMMITTED",
        guard_contract_version=0,
        result_payload=None,
        conversation_id=uuid4() if case == "wrong_room" else room_id,
        committed_version=1,
        response_message_id=message_id,
    )
    repo = SimpleNamespace(
        get_turn=AsyncMock(return_value=turn),
        has_committed_state_update_after=AsyncMock(return_value=case == "changed_state"),
    )
    req._legacy_recommendation_evidence = await verified_legacy_recommendation_evidence(
        repo,
        room,
        SimpleNamespace(owner_id="owner"),
        raw,
        [message],
        set() if case == "removed_history" else {str(message_id)},
        req.request_id,
    )
    proposal = SemanticProposal.model_validate(
        {
            "mode": "direct",
            "answer": "추측한 이유",
            "recommendation_reason": {"quote": question},
        }
    )
    model = SemanticModel(proposal)
    catalog = SimpleNamespace(
        get_product=AsyncMock(return_value=product("a", 15000)),
        get_product_option=AsyncMock(
            return_value=(
                None
                if case == "missing_option"
                else SimpleNamespace(product_id="a", option_id="option-a", ar_shade_id="real-shade")
            )
        ),
    )
    settings = Settings(_env_file=None, env="local", unified_consultation_enabled=True)
    service = UnifiedConsultationService(
        UnifiedRequestPreparation(
            SpecialistRuntime(llm=model, model_accounting=accounting(), catalog=catalog), settings
        )
    )
    if case == "wrong_owner":
        with pytest.raises(ApiError):
            await service.answer(req, "user:other")
        catalog.get_product.assert_not_awaited()
        return
    response = await service.answer(req, "user:owner")
    if case == "valid":
        assert [item.id for item in response.products] == ["a"]
        assert "이전 검사 기록" in response.answer
        assert response.option_search.items[0].group == "REFERENCE_ONLY"
    else:
        assert response.products == []
        assert "이전 추천 근거를 확인할 수 없어요" in response.answer
    assert "추측한 이유" not in response.answer


@pytest.mark.parametrize("case", ["valid", "no_source", "missing_option", "wrong_owner"])
async def test_stored_recommendation_reason_uses_bound_source_and_current_catalog(case):
    from app.core.config import Settings
    from app.schemas.consultation_state import MemoryFence
    from app.services.consultation_state_contract import (
        bind_recommendation_evidence,
        bind_server_context,
    )
    from app.services.unified_request_preparation import UnifiedRequestPreparation
    from tests.test_unified_app_wiring import synthetic_shopping_result

    question = "왜 이 제품들 추천 된거야?"
    req = ChatRequest(
        message=question,
        locale="ko",
        request_id=uuid4(),
        conversation_id=uuid4(),
        expected_conversation_version=0,
    )
    req._g7_execution = SimpleNamespace(
        owner_id="owner",
        conversation_id=req.conversation_id,
        request_id=req.request_id,
        check_active=AsyncMock(),
    )
    server = bind_server_context({}, req, "owner", 0, MemoryFence(epoch=0))
    if case != "no_source":
        server = bind_recommendation_evidence(server, synthetic_shopping_result(reference=True))
    req._server_consultation_state = server
    proposal = SemanticProposal.model_validate(
        {
            "mode": "direct",
            "answer": "추측한 이유",
            "recommendation_reason": {"quote": question},
        }
    )
    model = SemanticModel(proposal)
    catalog = SimpleNamespace(
        get_product=AsyncMock(return_value=product("a", 15000)),
        get_product_option=AsyncMock(
            return_value=(
                None
                if case == "missing_option"
                else SimpleNamespace(product_id="a", option_id="option-a", ar_shade_id="real-shade")
            )
        ),
    )
    settings = Settings(
        _env_file=None,
        env="local",
        unified_state_contract_enabled=True,
        unified_consultation_enabled=True,
    )
    preparer = UnifiedRequestPreparation(
        SpecialistRuntime(llm=model, model_accounting=accounting(), catalog=catalog), settings
    )
    service = UnifiedConsultationService(preparer)
    if case == "wrong_owner":
        with pytest.raises(ApiError):
            await service._answer(req, "user:other")
        catalog.get_product.assert_not_awaited()
        return
    response = await service._answer(req, "user:owner")
    if case == "valid":
        assert [item.id for item in response.products] == ["a"]
        assert "이전 검사 기록" in response.answer
        assert response.option_search.items[0].group == "REFERENCE_ONLY"
    else:
        assert response.products == []
        assert "이전 추천 근거를 확인할 수 없어요" in response.answer
    assert response._next_consultation_state is not None
    assert "추측한 이유" not in response.answer


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setattr(get_settings(), "g8_enabled", True)
    monkeypatch.setattr(get_settings(), "g5_enabled", True)
    monkeypatch.setattr(get_settings(), "g1_supervisor_enabled", False)


class SemanticModel:
    configured = True

    def __init__(self, *outputs):
        self.outputs, self.calls = list(outputs), []

    async def complete_with_usage(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        result = self.outputs.pop(0)
        return result.model_dump_json() if isinstance(result, SemanticProposal) else result, {
            "input_tokens": 10,
            "output_tokens": 4,
        }


def proposed(*tasks):
    return SemanticProposal(mode="tasks", new_tasks=tasks)


@pytest.mark.parametrize("joined", [False, True])
async def test_separated_source_spans_stay_exact_without_weakening_quote_validation(joined):
    from app.schemas.consultation_request import TaskProposal

    req = request()
    req.message = "First portion. Intervening portion. Last portion."
    quotes = ("First portion. Last portion.",) if joined else ("First portion.", "Last portion.")
    proposal = proposed(
        TaskProposal(task_id="G", capability="general", operation="explain", source_quotes=quotes)
    )
    model = SemanticModel(proposal, proposal if joined else "General explanation")
    catalog = AsyncMock()
    service, events, packets = connected(model, runtime=SpecialistRuntime(catalog=catalog))
    if joined:
        with pytest.raises(ApiError):
            await service.answer(req, OWNER)
        assert events[-1].rejection_code == "ungrounded_quote" and len(model.calls) == 2
        assert not any(event.phase == "read" for event in events)
    else:
        assert (await service.answer(req, OWNER)).answer == "General explanation"
        assert len(model.calls) == 2
    assert all(call[0] == "__bool__" for call in catalog.mock_calls)
    assert packets[0].envelope.request.message == req.message
    contract = json.loads(model.calls[0][0][0]["content"].splitlines()[-1])
    assert (
        "exact contiguous substring"
        in contract["proposalSchema"]["$defs"]["TaskProposal"]["properties"]["source_quotes"][
            "description"
        ]
    )


async def retain_read_response(packet, response, results, check_active, **kwargs):
    """Isolate execution/lifecycle contracts; the final writer has its own tests."""
    return response


def connected(
    model,
    *,
    runtime=None,
    state=None,
    contexts=None,
    reads=READS,
    sessions=None,
    limits=None,
    mutate_packet=None,
    compose=retain_read_response,
):
    events, packets = [], []

    def prepare(req, principal):
        selected = runtime or SpecialistRuntime()
        selected = replace(
            selected,
            llm=model,
            model_accounting=accounting(),
            memories=req._consultation_memories,
            g7_execution=req._g7_execution,
        )
        base = preparation(req, state=state, runtime=selected, principal=principal, limits=limits)
        packet = UnifiedRequest(
            base.envelope,
            replace(base.authority, allowed_reads=reads),
            base.budget,
            selected,
            contexts(req) if callable(contexts) else contexts or {},
        )
        if mutate_packet:
            packet = mutate_packet(packet)
        packets.append(packet)
        return packet

    unified = UnifiedConsultationService(prepare, observe=events.append, compose=compose)
    legacy = SimpleNamespace(
        configured=True,
        complete=AsyncMock(side_effect=AssertionError("legacy model must not run")),
        complete_with_tools=AsyncMock(
            side_effect=AssertionError("legacy global tools must not run")
        ),
    )
    return ChatService(None, legacy, sessions=sessions, unified=unified), events, packets


def forbid_legacy(service, monkeypatch):
    for method in (
        "_answer",
        "_answer_single",
        "_answer_session",
        "_choose_g1_turn",
        "_run_supervisor",
        "_dispatch_parent_read",
    ):
        monkeypatch.setattr(
            service, method, AsyncMock(side_effect=AssertionError("duplicate high-level entry"))
        )
    monkeypatch.setattr(
        "app.services.chat_service.route_intent", lambda *args: pytest.fail("legacy routing")
    )
    monkeypatch.setattr(
        "app.services.consultation_intent_service.prepare_entry",
        AsyncMock(side_effect=AssertionError("legacy G8 entry")),
    )


def pending_owned_fixture(zone="eyeliner", *, conflicting=False):
    from app.schemas.consultation_request import BoundReference, LookReference, QuestionTarget

    state = CanonicalRequestState(
        plan_id=uuid4(),
        **selected_look("fixture-look", video_look=False),
        tasks=(
            TaskSnapshot(
                task_id="O",
                capability="owned_look",
                operation="recommend_missing",
                conditions_known=True,
                conditions=(
                    Condition(
                        field="max_price_krw",
                        value=30000,
                        origin="prior_user",
                        strength="required",
                        source_ref="prior",
                        source_quote="prior",
                    ),
                    Condition(
                        field="price_basis",
                        value="collected_snapshot",
                        origin="prior_user",
                        strength="required",
                        source_ref="prior",
                        source_quote="prior",
                    ),
                ),
                references=(
                    BoundReference(
                        selector="selected",
                        revision=1,
                        entity=LookReference(look_id="fixture-look", look_type="look"),
                    ),
                ),
            ),
        ),
        pending_questions=(
            QuestionTarget(
                task_id="O",
                input_key="ownership",
                need_id="N",
                parent_version=1,
                text=f"Actual question for {zone}",
                zone=zone,
            ),
        ),
    )
    proposal = SemanticProposal(
        mode="tasks",
        plan_id=state.plan_id,
        version=state.version,
        changes=(
            TaskDelta(
                task_id="O",
                operation="update",
                quote="fixture",
                condition_changes=(
                    {"field": "max_price_krw", "action": "set", "value": 20000, "quote": "fixture"},
                ),
                owned_changes=(
                    {"zone": "blush", "action": "set", "status": "missing", "quote": "fixture"},
                ),
            ),
        ),
        question_changes=(
            {
                "taskId": "O",
                "inputKey": "ownership",
                "needId": "N",
                "operation": "answer",
                "quote": "fixture",
            },
        )
        if conflicting
        else (),
    )
    return state, proposal


@pytest.mark.parametrize("zone", ["eyeliner", "blush"])
async def test_owned_declaration_uses_task_delta_with_pending_question_context(zone):
    from app.schemas.consultation_parent import QuestionChange
    from app.services.consultation_request_contract import compile_request
    from app.services.unified_consultation_service import interpret_semantics

    state, proposal = pending_owned_fixture(zone)
    before = state.model_dump(mode="json")
    generic_schema = QuestionChange.model_json_schema()
    model = SemanticModel(proposal)
    runtime = SpecialistRuntime(llm=model, model_accounting=accounting())
    base = preparation(request(), state=state, runtime=runtime)
    packet = UnifiedRequest(base.envelope, base.authority, base.budget, runtime)
    proposed_change = await interpret_semantics(packet, AsyncMock())
    decision = compile_request(proposed_change, packet.envelope)
    task = decision.changes[0].task
    assert {c.field: c.value for c in task.effective_conditions} == {
        "max_price_krw": 20000,
        "price_basis": "collected_snapshot",
    }
    assert task.owned_changes[0].zone == "blush" and task.owned_changes[0].status == "missing"
    assert decision.question_changes == () and state.model_dump(mode="json") == before
    material = json.loads(model.calls[0][0][1]["content"])
    question = material["canonical"]["pending_questions"][0]
    assert question["zone"] == zone and question["text"] == f"Actual question for {zone}"
    schema = json.loads(model.calls[0][0][0]["content"].rsplit("\n", 1)[-1])["proposalSchema"]
    question_schema = schema["$defs"]["QuestionChange"]
    assert question_schema["allOf"][0]["then"]["properties"]["inputKey"]["const"] == "selection"
    assert QuestionChange.model_json_schema() == generic_schema
    assert len(model.calls) == 1


async def test_owned_update_and_question_answer_still_reject_before_specialist_or_resolver():
    state, proposal = pending_owned_fixture(conflicting=True)
    catalog, resolver = AsyncMock(), AsyncMock()
    model = SemanticModel(proposal, proposal)
    service, events, _ = connected(
        model,
        state=state,
        runtime=SpecialistRuntime(catalog=catalog),
        reads=READS | frozenset({("owned_look", "recommend_missing")}),
        mutate_packet=lambda p: replace(p, resolve_selection=resolver),
    )
    before = state.model_dump(mode="json")
    with pytest.raises(ApiError) as caught:
        await service.answer(request(), OWNER)
    assert caught.value.code == "consultation_plan_invalid"
    assert events[-1].rejection_code == "conflicting_task_and_question_changes"
    assert not any(e.phase == "read" for e in events)
    resolver.assert_not_awaited()
    assert not catalog.mock_calls and state.model_dump(mode="json") == before
    assert len(model.calls) == 2


async def test_direct_general_uses_one_semantic_call_and_skips_every_legacy_entry(monkeypatch):
    model = SemanticModel(SemanticProposal(mode="direct", answer="General explanation"))
    service, events, packets = connected(model)
    forbid_legacy(service, monkeypatch)
    response = await service.answer(request(), OWNER)
    assert response.answer == "General explanation" and response.products == []
    assert len(model.calls) == 1 and model.calls[0][1] == {
        "max_output_tokens": 4096,
        "json_mode": True,
    }
    assert [event.phase for event in events] == ["semantic", "complete"]
    assert packets[0].budget.snapshot().model_calls == 1


async def test_missing_ingredient_exclusion_clarification_does_not_start_a_product_read():
    model = SemanticModel(SemanticProposal(mode="direct", answer="어떤 성분을 제외하고 찾을까요?"))
    catalog = AsyncMock()
    service, events, _ = connected(model, runtime=SpecialistRuntime(catalog=catalog))
    req = request().model_copy(update={"message": "없는 걸로 바꾼다면 뭐가 있어?"})
    req.recent_messages = [
        RecentChatMessage(id="previous", role="user", text="피해야 하는 성분 알려줘"),
        RecentChatMessage(id="error", role="assistant", text="지식 상담을 처리하지 못했어요."),
    ]
    req._server_history = True

    response = await service.answer(req, OWNER)

    assert response.answer == "어떤 성분을 제외하고 찾을까요?"
    assert response.products == []
    assert not catalog.mock_calls
    assert [event.phase for event in events] == ["semantic", "complete"]


@pytest.mark.parametrize("has_second_role", [True, False])
async def test_product_set_returns_one_verified_card_per_available_role_without_a_shade(
    has_second_role,
):
    catalog = AsyncMock()

    async def search(value):
        if value.category == "lip" and not has_second_role:
            return option_result(())
        rows = option_result((f"{value.category} first", f"{value.category} extra"))
        for item, candidate in zip(rows.items, rows.products, strict=True):
            candidate.id = item.product_id = f"{value.category}-{candidate.id}"
            candidate.category = value.category
            if value.category == "base":
                candidate.shades = product("shade-source", 12000).shades
                item.shade_id = candidate.shades[0].id
        return rows

    catalog.search_options.side_effect = search
    model = SemanticModel(
        SemanticProposal(
            mode="tasks",
            product_set_size=2,
            new_tasks=tuple(
                task("product", "search", tid, conditions=(condition("category", category),))
                for tid, category in (("T1", "base"), ("T2", "lip"))
            ),
        )
    )
    service, _, _ = connected(model, runtime=SpecialistRuntime(catalog=catalog))

    result = await service.answer(request(), OWNER)

    assert [p.id for p in result.products] == ["base-p1"] + (["lip-p1"] if has_second_role else [])
    assert f"2가지 중 {len(result.products)}가지" in result.answer
    assert "호수를 고르지 않았어요" in result.answer
    assert "Catalog Shade" not in result.answer
    if has_second_role:
        assert result.consultation.status == "completed"
        assert not result.consultation.has_pending_input
    assert result.option_search is None and result.chat_context is None
    assert catalog.search_options.await_count == 2 and len(model.calls) == 1


async def test_product_set_skips_a_candidate_from_a_different_category():
    catalog = AsyncMock()

    async def search(value):
        rows = option_result((f"{value.category} first", f"{value.category} second"))
        for item, candidate in zip(rows.items, rows.products, strict=True):
            candidate.id = item.product_id = f"{value.category}-{candidate.id}"
            candidate.category = value.category
        if value.category == "lip":
            rows.products[0].category = "skincare"
        return rows

    catalog.search_options.side_effect = search
    model = SemanticModel(
        SemanticProposal(
            mode="tasks",
            product_set_size=2,
            new_tasks=tuple(
                task("product", "search", tid, conditions=(condition("category", category),))
                for tid, category in (("T1", "base"), ("T2", "lip"))
            ),
        )
    )
    service, _, _ = connected(model, runtime=SpecialistRuntime(catalog=catalog))
    result = await service.answer(request(), OWNER)
    assert [p.id for p in result.products] == ["base-p1", "lip-p2"]


async def test_product_set_with_duplicate_role_is_rejected_before_catalog_reads():
    duplicate = SemanticProposal(
        mode="tasks",
        product_set_size=2,
        new_tasks=tuple(
            task("product", "search", tid, conditions=(condition("category", "lip"),))
            for tid in ("T1", "T2")
        ),
    )
    model = SemanticModel(duplicate, duplicate)
    catalog = AsyncMock()
    service, events, _ = connected(model, runtime=SpecialistRuntime(catalog=catalog))

    with pytest.raises(ApiError, match="Consultation plan could not be validated"):
        await service.answer(request(), OWNER)

    assert events[-1].rejection_code == "product_set_requires_distinct_roles"
    assert not catalog.mock_calls
    assert len(model.calls) == 2


@pytest.mark.parametrize("resolved", [True, False])
async def test_named_product_detail_uses_only_server_resolved_catalog_identity(resolved):
    from app.schemas.supervisor import ScreenContext

    name = "브랜드 치크밤"
    request_data = request().model_copy(update={"message": f"{name} 가격과 용량을 알려줘"})
    model = SemanticModel(
        proposed(
            task(
                "product",
                "detail",
                "T1",
                conditions=(
                    ConditionDelta(
                        field="product_requirement",
                        action="set",
                        value={"name_term": name},
                        quote=name,
                    ),
                ),
            ).model_copy(update={"source_quotes": (name,)})
        )
    )
    catalog = AsyncMock()
    catalog.get_product.return_value = product("confirmed", 12000)
    catalog.get_product.return_value.volume = "3.5 g"
    resolver = AsyncMock(return_value=ScreenContext(product_id="confirmed") if resolved else None)
    service, events, _ = connected(
        model,
        runtime=SpecialistRuntime(catalog=catalog),
        reads=READS | {("product", "detail")},
        mutate_packet=lambda packet: replace(packet, resolve_named_product=resolver),
    )

    response = await service.answer(request_data, OWNER)

    resolver.assert_awaited_once_with(name)
    if resolved:
        assert [item.id for item in response.products] == ["confirmed"]
        assert response.chat_context.selected_product_id == "confirmed"
        assert response.chat_context.shade_selections == {}
        assert [e.outcome for e in events if e.phase == "read"] == ["fulfilled"]
    else:
        assert response.result_type == "clarification" and response.products == []
        catalog.get_product.assert_not_awaited()


@pytest.mark.parametrize("duplicate_name", [False, True])
async def test_selected_product_shade_count_uses_registered_family_only(duplicate_name):
    catalog = AsyncMock()
    current = product("selected", 12000)
    shade = current.shades[0]
    current.shades = [
        shade.model_copy(update={"name": "이름만 코랄"}),
        shade.model_copy(update={"id": "verified", "name": "검증 색상", "color_family": "coral"}),
    ]
    if duplicate_name:
        current.shades.append(
            shade.model_copy(update={"id": "other-option", "name": "검증 색상", "hex": "#112233"})
        )
    catalog.get_product.return_value = current
    model = SemanticModel(
        SemanticProposal(
            mode="tasks",
            detail_shade_family="coral",
            new_tasks=(task("product", "detail", "T1", references=(ref(),)),),
        )
    )
    service, _, _ = connected(
        model,
        state=CanonicalRequestState(**selected_product("selected")),
        runtime=SpecialistRuntime(catalog=catalog),
        reads=READS | {("product", "detail")},
    )

    result = await service.answer(request(), OWNER)

    if duplicate_name:
        assert "색상 항목은 3개" in result.answer
        assert "중복을 제외한 표시 이름은 2개" in result.answer
        assert "실제 색상 수와 판매 옵션 전체 수는 확인되지 않았어요" in result.answer
        assert "계열 정보가 없는 등록 항목은 2개" in result.answer
    else:
        assert "등록된 색상은 2개" in result.answer
        assert "계열 정보가 없는 색상은 1개" in result.answer
    assert "검증 색상" in result.answer and "이름만 코랄" not in result.answer
    assert "판매 옵션 전체 수는 확인되지 않았어요" in result.answer
    assert len(model.calls) == 1


async def test_base_product_profile_uses_catalog_search_without_discarding_its_goals():
    catalog = AsyncMock()
    catalog.search_options.return_value = option_result(())
    model = SemanticModel(
        proposed(
            task(
                "product",
                "recommend_profile",
                "T1",
                conditions=(
                    condition("category", "base"),
                    condition("product_type", "cushion"),
                    condition("skin_type", "oily"),
                    condition("skin_goals", ["blemish"]),
                ),
            )
        )
    )
    service, events, _ = connected(model, runtime=SpecialistRuntime(catalog=catalog))

    result = await service.answer(request(), OWNER)

    catalog.search_options.assert_awaited_once()
    search_request = catalog.search_options.call_args.args[0]
    assert (search_request.category, search_request.product_type) == ("base", "cushion")
    assert result.products == []
    read = next(e.result.result for e in events if e.phase == "read")
    assert read.operation == "search"
    conditions = read.inputs["task"]["unresolved_requirements"]
    assert {c["text"] for c in conditions} == {
        "Personal suitability for the stated skin type (oily)",
        "Product support for the stated skin goals (blemish)",
    }


@pytest.mark.parametrize("fault", [None, "syntax", "authority", "mixed", "shape"])
async def test_json_semantics_are_typed_and_metered_before_any_read(fault):
    output = SemanticProposal(mode="direct", answer="General explanation")
    if fault == "syntax":
        output = "not json"
    elif fault == "authority":
        output = json.dumps({"mode": "direct", "answer": "x", "owner": "other"})
    elif fault == "mixed":
        output = json.dumps(
            {
                "mode": "direct",
                "answer": "Mixed output",
                "new_tasks": [
                    task("general", "explain", "T1").model_dump(mode="json"),
                ],
            }
        )
    elif fault == "shape":
        output = json.dumps(["not a proposal"])
    model = SemanticModel(output)
    catalog = AsyncMock()
    service, events, packets = connected(model, runtime=SpecialistRuntime(catalog=catalog))
    if fault:
        with pytest.raises(ApiError):
            await service.answer(request(), OWNER)
        assert events[-1].rejection_code == "invalid_semantic_output"
    else:
        assert (await service.answer(request(), OWNER)).answer == "General explanation"
    assert not catalog.mock_calls and len(model.calls) == 1
    assert model.calls[0][1] == {"max_output_tokens": 4096, "json_mode": True}
    budget = packets[0].budget.snapshot()
    assert budget.model_calls == 1 and budget.semantic_repairs == 0
    assert budget.cost_usd > 0 and budget.reserved_cost_usd == budget.unknown_cost_usd == 0


async def test_json_mode_uses_actual_client_without_changing_default_calls(monkeypatch):
    import httpx

    from app.clients.llm_client import LlmClient

    sent = []
    original = httpx.AsyncClient

    def receive(req):
        sent.append(json.loads(req.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": SemanticProposal(
                                mode="direct", answer="General"
                            ).model_dump_json(),
                        }
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 4},
            },
        )

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(receive), **kw)
    )
    model = LlmClient("https://fixture.test/v1", "synthetic-key", "gpt-6-luna", 2)
    _, usage = await model.complete_with_usage(
        [{"role": "user", "content": "fixture"}], max_output_tokens=20
    )
    assert usage == {"prompt_tokens": 10, "completion_tokens": 4}
    with pytest.raises(ValueError, match="JSON mode must be a boolean"):
        await model.complete_with_usage([], max_output_tokens=20, json_mode="true")
    service, _, packets = connected(model)
    assert (await service.answer(request(), OWNER)).answer == "General"
    assert len(sent) == 2 and "response_format" not in sent[0]
    payload = sent[1]
    assert payload["response_format"] == {"type": "json_object"}
    assert payload["store"] is False and payload["max_completion_tokens"] == 4096
    assert "tools" not in payload and "reasoning_effort" not in payload
    assert packets[0].budget.snapshot().model_calls == 1


@pytest.mark.parametrize(
    "repair", ["valid", "invalid", "direct", "disabled", "call_limit", "unauthorized"]
)
async def test_read_plan_repair_uses_canonical_state_once_before_specialist(repair):
    from decimal import Decimal

    missing = proposed(task("style", "registered_products", "T1"))
    corrected = proposed(task("style", "registered_products", "T1", references=(ref("look"),)))
    if repair == "invalid":
        corrected = missing
    elif repair == "direct":
        corrected = SemanticProposal(mode="direct", answer="unsupported shortcut")
    model = SemanticModel(missing, corrected)
    catalog = StyleCatalog()
    catalog.get_style_look = AsyncMock(wraps=catalog.get_style_look)
    state = CanonicalRequestState(**selected_look())
    before = state.model_dump_json()
    limits = BudgetLimits(
        60,
        100,
        1 if repair == "call_limit" else 20,
        200000,
        Decimal("10"),
        0 if repair == "disabled" else 1,
        1,
    )
    service, events, packets = connected(
        model,
        state=state,
        runtime=SpecialistRuntime(catalog=catalog),
        limits=limits,
        reads=frozenset({("general", "explain")}) if repair == "unauthorized" else READS,
    )
    if repair == "valid":
        result = await service.answer(request(), OWNER)
        assert result.style_recipe.look_id == "ST-A"
        catalog.get_style_look.assert_awaited_once()
        assert len([e for e in events if e.phase == "read"]) == 1
    else:
        with pytest.raises(ApiError):
            await service.answer(request(), OWNER)
        catalog.get_style_look.assert_not_awaited()
        assert not any(e.phase == "read" for e in events)
    assert state.model_dump_json() == before
    expected = 1 if repair in {"disabled", "call_limit", "unauthorized"} else 2
    assert len(model.calls) == expected
    budget = packets[0].budget.snapshot()
    assert budget.model_calls == expected and budget.semantic_repairs == expected - 1
    assert budget.reserved_cost_usd == 0 and budget.unknown_cost_usd == 0
    if expected == 2:
        first = json.loads(model.calls[0][0][-1]["content"])
        second = json.loads(model.calls[1][0][-1]["content"])
        feedback = second.pop("validation_feedback")
        assert first == second
        assert feedback["rejection_code"] == "look_reference_required"
        assert feedback["rejected_proposal"] == missing.model_dump(mode="json")


async def test_repaired_ownership_delta_preserves_pending_zone_and_prior_conditions():
    from app.services.consultation_request_contract import compile_request

    state, invalid = pending_owned_fixture(conflicting=True)
    corrected = invalid.model_copy(update={"question_changes": ()})
    model = SemanticModel(invalid, corrected)
    runtime = SpecialistRuntime(llm=model, model_accounting=accounting())
    base = preparation(request(), state=state, runtime=runtime)
    authority = replace(
        base.authority, allowed_reads=frozenset({("owned_look", "recommend_missing")})
    )
    packet = UnifiedRequest(base.envelope, authority, base.budget, runtime)
    controller = UnifiedConsultationService(lambda *args: packet)
    before = state.model_dump_json()
    result = await controller._checked_interpretation(packet, AsyncMock())
    checked = compile_request(result, packet.envelope)
    updated = checked.changes[0].task
    assert {c.field: c.value for c in updated.effective_conditions} == {
        "max_price_krw": 20000,
        "price_basis": "collected_snapshot",
    }
    assert updated.owned_changes[0].zone == "blush"
    assert state.pending_questions[0].zone == "eyeliner"
    assert state.model_dump_json() == before and len(model.calls) == 2


async def test_real_preparation_allows_one_repair_under_the_original_shared_budget():
    from app.core.config import Settings
    from app.services.unified_request_preparation import UnifiedRequestPreparation

    model = SemanticModel(
        proposed(task("style", "registered_products", "T1")),
        proposed(task("style", "registered_products", "T1", references=(ref("look"),))),
    )
    catalog = StyleCatalog()
    catalog.get_style_look = AsyncMock(wraps=catalog.get_style_look)
    runtime = SpecialistRuntime(llm=model, model_accounting=accounting(), catalog=catalog)
    preparer = UnifiedRequestPreparation(runtime, Settings(_env_file=None))
    packets, events = [], []

    async def prepare(req, owner):
        packet = await preparer(req, owner)
        packets.append(packet)
        return packet

    controller = UnifiedConsultationService(
        prepare, observe=events.append, compose=retain_read_response
    )
    response = await controller.answer(request(screen_context=selected_look()["selected"]), OWNER)
    assert response.style_recipe.look_id == "ST-A"
    assert len(packets) == 1 and len(model.calls) == 2
    assert catalog.get_style_look.await_count == 2  # Preparation plus one specialist read.
    budget = packets[0].budget.snapshot()
    assert budget.semantic_repairs == 1 and budget.model_calls == 2
    assert budget.cost_usd > 0 and budget.reserved_cost_usd == 0
    assert len([event for event in events if event.phase == "read"]) == 1


@pytest.mark.parametrize("stale_proposal", [False, True])
async def test_missing_current_candidates_do_not_revive_historical_task_references(stale_proposal):
    from app.schemas.consultation_request import BoundReference

    old = BoundReference(
        selector="result_set",
        entity=ProductReference(product_id="old"),
        snapshot_id="removed",
        revision=1,
        display_unit="product_card",
        position=1,
    )
    state = CanonicalRequestState(
        plan_id=uuid4(),
        version=2,
        tasks=(
            TaskSnapshot(
                task_id="P",
                capability="product",
                operation="search",
                conditions_known=True,
                conditions=tuple(
                    Condition(
                        field=f,
                        value=v,
                        origin="prior_user",
                        strength="required",
                        source_ref="prior",
                        source_quote="prior",
                    )
                    for f, v in (
                        ("category", "base"),
                        ("product_type", "cushion"),
                        ("max_price_krw", 30000),
                        ("texture", "matte"),
                    )
                ),
                references=(old,),
                unresolved_requirements=(
                    {"requirement_id": "coverage", "text": "coverage", "quote": "prior"},
                ),
            ),
        ),
    )
    proposal = (
        SemanticProposal(
            mode="tasks",
            plan_id=state.plan_id,
            version=2,
            changes=(
                TaskDelta(
                    task_id="P",
                    operation="update",
                    quote="fixture",
                    references=(
                        ResultSetReference(
                            snapshot_id="removed",
                            revision=1,
                            display_unit="product_card",
                            position=1,
                        ),
                    ),
                ),
            ),
        )
        if stale_proposal
        else SemanticProposal(mode="direct", answer="Which product?")
    )
    model, catalog = SemanticModel(proposal), AsyncMock()
    service, events, _ = connected(model, state=state, runtime=SpecialistRuntime(catalog=catalog))
    before = state.model_dump_json()
    if stale_proposal:
        with pytest.raises(ApiError):
            await service.answer(request(), OWNER)
        assert events[-1].rejection_code == "result_order_missing_or_stale"
    else:
        response = await service.answer(request(), OWNER)
        assert response.answer == "Which product?" and response.products == []
    assert not catalog.mock_calls and len(model.calls) == 1
    assert state.model_dump_json() == before
    material = json.loads(model.calls[0][0][1]["content"])
    assert material["canonical"]["result_snapshots"] == []
    assert material["canonical"]["tasks"][0]["references"][0]["snapshot_id"] == "removed"
    assert "Only active canonical.result_snapshots authorize" in model.calls[0][0][0]["content"]


async def test_ambiguous_pending_selection_keeps_question_and_does_not_start_specialist():
    from tests.test_consultation_request_contract import pending_selection_fixture

    env, proposal = pending_selection_fixture("ambiguous")
    resolver = AsyncMock(return_value=(None, ("Catalog Shade", "Another Shade")))
    catalog = AsyncMock()
    service, events, packets = connected(
        SemanticModel(proposal),
        state=env.state,
        runtime=SpecialistRuntime(catalog=catalog),
        mutate_packet=lambda packet: replace(packet, resolve_selection=resolver),
    )
    before = env.state.model_dump_json()
    response = await service.answer(env.request, OWNER)
    assert "Catalog Shade" in response.answer and "Another Shade" in response.answer
    assert len(packets[0].envelope.state.pending_questions) == 1
    assert env.state.model_dump_json() == before
    assert not any(event.phase == "read" for event in events)
    catalog.get_ingredients.assert_not_awaited()


async def test_pending_selection_cannot_rebind_to_a_different_product():
    from app.schemas.supervisor import ScreenContext
    from tests.test_consultation_request_contract import pending_selection_fixture

    env, proposal = pending_selection_fixture()
    resolver = AsyncMock(return_value=(ScreenContext(product_id="other", shade_id="s"), ()))
    service, _, _ = connected(
        SemanticModel(proposal),
        state=env.state,
        mutate_packet=lambda packet: replace(packet, resolve_selection=resolver),
    )
    with pytest.raises(ApiError) as caught:
        await service.answer(env.request, OWNER)
    assert caught.value.code == "consultation_plan_invalid"


async def test_ambiguous_alternative_returns_actual_choices_without_reusing_old_ingredient_result():
    from tests.test_consultation_request_contract import alternate_selection_fixture

    env, proposal = alternate_selection_fixture()
    resolver = AsyncMock(return_value=(None, ("Actual alternative A", "Actual alternative B")))
    catalog = AsyncMock()
    service, events, _ = connected(
        SemanticModel(proposal),
        state=env.state,
        runtime=SpecialistRuntime(catalog=catalog),
        mutate_packet=lambda packet: replace(packet, resolve_selection=resolver),
    )
    result = await service.answer(env.request, OWNER)
    assert result.result_type == "clarification" and "Actual alternative B" in result.answer
    assert not any(event.phase == "read" for event in events)
    catalog.get_ingredients.assert_not_awaited()


async def test_awaits_real_preparation_before_semantic_interpretation():
    model = SemanticModel(SemanticProposal(mode="direct", answer="General explanation"))
    service, _, _ = connected(model)
    synchronous = service._unified._prepare
    calls = []

    async def prepare(req, principal):
        calls.append("prepared")
        return synchronous(req, principal)

    service._unified._prepare = prepare
    response = await service.answer(request(), OWNER)
    assert calls == ["prepared"] and response.answer == "General explanation"
    assert len(model.calls) == 1


async def test_async_preparation_scope_conflict_is_a_controlled_response_without_model_call():
    model = SemanticModel(SemanticProposal(mode="direct", answer="unused"))
    service, _, _ = connected(model)

    async def prepare(req, principal):
        from app.services.consultation_request_contract import ContractViolation

        raise ContractViolation("unified_execution_receipt_mismatch")

    service._unified._prepare = prepare
    with pytest.raises(ApiError) as caught:
        await service.answer(request(), OWNER)
    assert caught.value.status == 409 and caught.value.code == "consultation_context_conflict"
    assert model.calls == []


@pytest.mark.parametrize(
    "reads,expected",
    [
        (
            frozenset(
                {
                    ("general", "explain"),
                    ("general", "guide"),
                    ("style", "guide"),
                    ("product", "price"),
                }
            ),
            [
                {"capability": "general", "operation": "explain"},
                {"capability": "product", "operation": "price"},
                {"capability": "style", "operation": "guide"},
            ],
        ),
        (
            frozenset({("knowledge", "consult")}),
            [{"capability": "knowledge", "operation": "consult"}],
        ),
        (frozenset({("general", "guide")}), []),
    ],
)
async def test_model_contract_exposes_only_server_supported_authorized_pairs(reads, expected):
    original_schema = SemanticProposal.model_json_schema()
    model = SemanticModel(SemanticProposal(mode="direct", answer="General explanation"))
    service, _, _ = connected(model, reads=reads)

    await service.answer(request(), OWNER)

    messages, kwargs = model.calls[0]
    assert READ_ROUTING_POLICY in messages[0]["content"]
    contract = json.loads(messages[0]["content"].splitlines()[-1])
    assert contract["allowedReadOperations"] == expected
    fields = contract["conditionValueSchemas"]
    assert fields["product_type"]["anyOf"][0]["enum"] == [
        "foundation",
        "cushion",
    ]
    assert set(fields["product_requirement"]["properties"]) == {"kind", "name_term"}
    assert fields["product_requirement"]["type"] == "object"
    assert "skin_goals" in fields and "max_price_krw" in fields
    assert fields["ingredient_conditions"]["type"] == "array"
    schema = contract["proposalSchema"]
    condition_schema = schema["$defs"]["ConditionDelta"]["properties"]
    assert "keep/clear/unknown must omit value" in condition_schema["action"]["description"]
    assert "price_basis=catalog_reference" in condition_schema["value"]["description"]
    assert schema["$defs"]["ConditionDelta"]["allOf"][0]["then"] == {
        "properties": {"value": {"type": "null"}},
    }
    if expected:
        assert schema["$defs"]["TaskProposal"]["oneOf"] == [
            {"properties": {key: {"const": value} for key, value in pair.items()}}
            for pair in expected
        ]
    else:
        assert schema["properties"]["new_tasks"]["maxItems"] == 0
    assert kwargs == {"max_output_tokens": 4096, "json_mode": True}
    # Per-request schema restrictions must not leak into another request or public types.
    assert SemanticProposal.model_json_schema() == original_schema


async def test_invalid_general_guide_is_rejected_without_repair_or_specialist_io(monkeypatch):
    catalog = AsyncMock()
    model = SemanticModel(proposed(task("general", "guide", "T1")))
    service, events, _ = connected(
        model, reads=frozenset({("general", "explain")}), runtime=SpecialistRuntime(catalog=catalog)
    )
    forbid_legacy(service, monkeypatch)

    with pytest.raises(ApiError) as caught:
        await service.answer(request(), OWNER)

    assert caught.value.status == 422 and caught.value.code == "consultation_plan_invalid"
    assert events[-1].rejection_code == "unsupported_capability_operation"
    assert len(model.calls) == 1 and catalog.mock_calls == []


async def test_reg_t02_single_selected_ingredient_read_never_reclassifies_the_request(monkeypatch):
    catalog = AsyncMock()
    p = product("a", 12000)
    p.shades[0].id = "a-03"
    catalog.get_product.return_value = p
    catalog.get_product_option.return_value = SimpleNamespace(
        product_id="a", option_id="option-a", ar_shade_id="a-03"
    )
    catalog.get_ingredients.return_value = CatalogIngredients.model_validate(evidence(name="향료"))
    model = SemanticModel(
        proposed(
            task(
                "product",
                "ingredient_check",
                "T1",
                references=(ref(),),
                conditions=(
                    condition(
                        "ingredient_conditions",
                        [{"ingredient_name": "향료", "operator": "includes"}],
                    ),
                ),
            )
        )
    )
    service, events, packets = connected(
        model,
        runtime=SpecialistRuntime(catalog=catalog),
        state=CanonicalRequestState(**selected_product("a", "a-03", "option-a")),
    )
    forbid_legacy(service, monkeypatch)
    response = await service.answer(request(), OWNER)
    assert response.ingredient_results[0].option_id == "option-a"
    assert catalog.get_ingredients.call_args.args == ("a", "a-03")
    assert [e.outcome for e in events if e.phase == "read"] == ["fulfilled"]
    assert dict(packets[0].budget.snapshot().calls_by_kind) == {
        "model": 1,
        "specialist": 1,
        "read": 4,
    }


async def test_final_generation_failure_preserves_read_data_and_reports_partial():
    catalog = AsyncMock()
    catalog.get_product.return_value = product("a", 12000)

    async def unavailable(*args, **kwargs):
        raise FinalResponseUnavailable("writer_unavailable")

    service, events, _ = connected(
        SemanticModel(proposed(task("product", "price", "T1", references=(ref(),)))),
        runtime=SpecialistRuntime(catalog=catalog),
        state=CanonicalRequestState(**selected_product("a", "real-shade")),
        compose=unavailable,
    )
    response = await service.answer(request(), OWNER)
    assert response.products[0].id == "a" and "12,000" in response.answer
    assert response.consultation.status == "partial"
    assert [(e.outcome, e.rejection_code) for e in events if e.phase == "final_answer"] == [
        ("fallback", "writer_unavailable")
    ]


def profile_memory(value="dry", *, display="private profile marker"):
    return ConsultationMemory(
        id=uuid4(),
        version=2,
        structured=StructuredMemoryValue(
            key="skin.type", kind="profile", value={"type": value}, display_value=display
        ),
    )


def profile_tools(goal="dryness", *, source="skinProfile"):
    catalog, skincare = AsyncMock(), AsyncMock()
    raw = option_result()
    row = match(goal, [source])
    row["product"].update(raw.products[0].model_dump(by_alias=True))
    row["optionId"] = "sale-1"
    skincare.recommend.return_value = SkincareRecommendation.model_validate(
        payload((goal,), matches=[row])
    )
    catalog.search_options.return_value = raw
    return catalog, skincare


async def test_v4_recommendation_keeps_evidence_only_for_shown_option():
    model = SemanticModel(
        proposed(
            task(
                "product",
                "recommend_profile",
                "T1",
                conditions=(condition("skin_goals", ["dryness"]),),
            )
        )
    )
    catalog, skincare = profile_tools(source="conversation")
    service, _, _ = connected(model, runtime=SpecialistRuntime(catalog=catalog, skincare=skincare))
    response = await service.answer(request(), OWNER)
    assert response.products and response._native_product_read is not None
    assert response._native_product_read.recommendation_evidence
    evidence = response._native_product_read.recommendation_evidence[0]
    assert evidence.product_id in {p.id for p in response.products}
    assert evidence.option_id == "sale-1" and evidence.reasons[0].goal == "dryness"


def repairable_profile_proposal(error, *, corrected=False):
    from app.schemas.consultation_request import TaskProposal

    req = request()
    req.message = "Profile segment. Explanation segment. Product segment."
    quotes = ("Profile segment.", "Product segment.")
    if error == "ungrounded_quote" and not corrected:
        quotes = ("Profile segment. Product segment.",)
    conditions = tuple(
        ConditionDelta(field=field, action="set", value=value, quote="Product segment.")
        for field, value in (
            ("category", "skincare"),
            ("product_requirement", {"kind": "cream"}),
            ("max_price_krw", 20000),
            ("price_basis", "catalog_reference"),
        )
    )
    if error != "recommendation_input_missing" or corrected:
        conditions += (
            ConditionDelta(
                field="skin_goals", action="set", value=["dryness"], quote="Profile segment."
            ),
        )
    return req, proposed(
        TaskProposal(
            task_id="G",
            capability="general",
            operation="explain",
            source_quotes=("Profile segment.", "Explanation segment."),
        ),
        TaskProposal(
            task_id="P",
            capability="product",
            operation="recommend_profile",
            source_quotes=quotes,
            conditions=conditions,
        ),
    )


@pytest.mark.parametrize("error", ["ungrounded_quote", "recommendation_input_missing"])
@pytest.mark.parametrize("twice_invalid", [False, True])
async def test_added_read_repairs_validate_once_before_each_specialist(error, twice_invalid):
    req, invalid = repairable_profile_proposal(error)
    _, corrected = repairable_profile_proposal(error, corrected=True)
    model = SemanticModel(invalid, invalid if twice_invalid else corrected, "General explanation")
    catalog, skincare = profile_tools(source="conversation")
    service, events, packets = connected(
        model, runtime=SpecialistRuntime(catalog=catalog, skincare=skincare)
    )
    if twice_invalid:
        with pytest.raises(ApiError):
            await service.answer(req, OWNER)
        assert events[-1].rejection_code == error
        assert len(model.calls) == 2 and not any(e.phase == "read" for e in events)
        skincare.recommend.assert_not_awaited()
        catalog.search_options.assert_not_awaited()
    else:
        response = await service.answer(req, OWNER)
        assert "General explanation" in response.answer
        assert len(model.calls) == 3
        assert len([e for e in events if e.phase == "read"]) == 2
        skincare.recommend.assert_awaited_once()
        sent = skincare.recommend.call_args.args[0]
        assert sent.goals == ["dryness"] and sent.skin_type is None
        assert catalog.search_options.call_args.args[0].max_price_krw == 20000
    budget = packets[0].budget.snapshot()
    assert budget.semantic_repairs == 1 and budget.reserved_cost_usd == 0
    assert (
        len([e for e in events if e.phase == "semantic_repair" and e.outcome == "requested"]) == 1
    )


@pytest.mark.parametrize(
    "error,change",
    [
        ("ungrounded_quote", "budget"),
        ("ungrounded_quote", "task"),
        ("recommendation_input_missing", "budget"),
        ("recommendation_input_missing", "task"),
        ("recommendation_input_missing", "memory"),
        ("recommendation_input_missing", "skin_type"),
        ("recommendation_input_missing", "hide_products"),
    ],
)
async def test_added_repairs_cannot_escape_existing_request_scope(error, change):
    req, invalid = repairable_profile_proposal(error)
    _, corrected = repairable_profile_proposal(error, corrected=True)
    general, product = corrected.new_tasks
    if change == "task":
        corrected = corrected.model_copy(update={"new_tasks": (product,)})
    else:
        if change == "budget":
            product = product.model_copy(
                update={
                    "conditions": tuple(
                        c.model_copy(update={"value": 30000}) if c.field == "max_price_krw" else c
                        for c in product.conditions
                    )
                }
            )
        elif change == "memory":
            product = product.model_copy(update={"memory_needs": (MemoryNeed(key="skin.type"),)})
        elif change == "skin_type":
            product = product.model_copy(
                update={
                    "conditions": (
                        *product.conditions,
                        ConditionDelta(
                            field="skin_type", action="set", value="dry", quote="Profile segment."
                        ),
                    )
                }
            )
        else:
            product = product.model_copy(
                update={
                    "requirements": (
                        RequirementDelta(
                            field="include_products", value=False, quote="Product segment."
                        ),
                    )
                }
            )
        corrected = corrected.model_copy(update={"new_tasks": (general, product)})
    model = SemanticModel(invalid, corrected)
    catalog, skincare = profile_tools()
    service, events, packets = connected(
        model, runtime=SpecialistRuntime(catalog=catalog, skincare=skincare)
    )
    with pytest.raises(ApiError):
        await service.answer(req, OWNER)
    assert events[-1].rejection_code == "semantic_repair_scope_changed"
    assert len(model.calls) == 2 and packets[0].budget.snapshot().semantic_repairs == 1
    assert not any(e.phase == "read" for e in events)
    skincare.recommend.assert_not_awaited()
    catalog.search_options.assert_not_awaited()


def test_added_repair_uses_existing_native_value_normalization_without_mutating_sources():
    from app.services.unified_consultation_service import _check_added_repair_scope

    _, original = repairable_profile_proposal("recommendation_input_missing")
    _, corrected = repairable_profile_proposal("recommendation_input_missing", corrected=True)
    general, product = corrected.new_tasks
    product = product.model_copy(
        update={
            "conditions": tuple(
                c.model_copy(update={"value": {"kind": "cream", "name_term": None}})
                if c.field == "product_requirement"
                else c
                for c in product.conditions
            )
        }
    )
    corrected = corrected.model_copy(update={"new_tasks": (general, product)})
    before = (original.model_dump_json(), corrected.model_dump_json())
    _check_added_repair_scope(original, corrected, "recommendation_input_missing", "P")
    assert before == (original.model_dump_json(), corrected.model_dump_json())


def test_missing_input_repair_can_choose_a_supported_read_without_dropping_the_goal():
    from app.schemas.consultation_request import RequestEnvelope
    from app.services.consultation_request_contract import compile_request
    from app.services.unified_consultation_service import _check_added_repair_scope

    req, original = repairable_profile_proposal("recommendation_input_missing")
    general, product = original.new_tasks
    product = type(product).model_validate(
        {
            **product.model_dump(),
            "operation": "search",
            "unresolved_requirements": (
                {
                    "requirement_id": "goal",
                    "text": "User requested property",
                    "quote": "Profile segment.",
                },
            ),
        }
    )
    corrected = SemanticProposal.model_validate(
        {
            **original.model_dump(),
            "new_tasks": [general.model_dump(), product.model_dump()],
        }
    )
    _check_added_repair_scope(original, corrected, "recommendation_input_missing", "P")
    decision = compile_request(corrected, RequestEnvelope(req, CanonicalRequestState()))
    task = decision.new_tasks[1]
    assert task.capability == "product" and task.operation == "search"
    assert task.unresolved_requirements[0].requirement_id == "goal"
    assert next(c.value for c in task.effective_conditions if c.field == "max_price_krw") == 20000


@pytest.mark.parametrize("field,value", [("skin_goals", ["dryness"]), ("skin_type", "dry")])
@pytest.mark.parametrize("top_level", [False, True])
async def test_profile_condition_location_is_validated_before_execution(field, value, top_level):
    req = request()
    req.message = "fixture"
    proposal = proposed(
        task("product", "recommend_profile", "T1", conditions=(condition(field, value),))
    ).model_dump(mode="json")
    if top_level:
        proposal["new_tasks"][0]["conditions"] = []
        proposal["new_tasks"][0][field] = value
    model = SemanticModel(json.dumps(proposal))
    catalog, skincare = profile_tools(
        source="conversation" if field == "skin_goals" else "skinProfile"
    )
    service, events, packets = connected(
        model,
        runtime=SpecialistRuntime(catalog=catalog, skincare=skincare),
    )
    if top_level:
        with pytest.raises(ApiError):
            await service.answer(req, OWNER)
        assert events[-1].rejection_code == "invalid_semantic_output"
        skincare.recommend.assert_not_awaited()
        catalog.search_options.assert_not_awaited()
    else:
        assert (await service.answer(req, OWNER)).products
        sent = skincare.recommend.call_args.args[0]
        assert sent.goals == (value if field == "skin_goals" else [])
        assert sent.skin_type == (value if field == "skin_type" else None)
    assert len(model.calls) == 1 and packets[0].budget.snapshot().semantic_repairs == 0


@pytest.mark.parametrize("skin,goal", [("dry", "dryness"), ("oily", "oiliness")])
async def test_explicit_profile_executes_without_optional_kind_budget_or_memory(skin, goal):
    model = SemanticModel(
        proposed(
            task(
                "product",
                "recommend_profile",
                "T1",
                conditions=(condition("skin_type", skin),),
            )
        )
    )
    catalog, skincare = profile_tools(goal)
    service, events, _ = connected(
        model,
        runtime=SpecialistRuntime(catalog=catalog, skincare=skincare),
    )
    response = await service.answer(request(), OWNER)
    sent = skincare.recommend.call_args.args[0]
    assert sent.skin_type == skin and sent.intent_mode == "profile_only"
    assert sent.goals == []
    assert response.products and response.applied_memories == []
    assert catalog.search_options.call_args.args[0].max_price_krw is None
    read = next(e.result.result for e in events if e.phase == "read")
    assert not read.memory_use
    fields = {c["field"] for c in read.inputs["task"]["effective_conditions"]}
    assert fields == {"skin_type"}


@pytest.mark.parametrize("deferred", [False, True])
async def test_reg_t04_semantic_memory_need_is_bound_after_planning_without_exposing_memory(
    monkeypatch,
    deferred,
):
    memory = profile_memory()
    req = request(conversation_id=uuid4(), expected_conversation_version=0)
    req._consultation_memories = (memory,)
    req._consented_memories = ["private legacy marker"]
    req._g7_execution = SimpleNamespace(
        owner_id="fixture",
        conversation_id=req.conversation_id,
        request_id=req.request_id,
        check_active=AsyncMock(),
    )
    if deferred:
        req._consultation_memories = None

        async def resolve(keys):
            assert keys == ("skin.type",) and len(model.calls) == 1
            return (memory,)

        req._g7_execution.resolve_memory_needs = AsyncMock(side_effect=resolve)
    # Public chat request IDs can be filtered; server preparation supplies the opaque ID.
    if req.request_id is None:
        req.request_id = uuid4()
        req._g7_execution.request_id = req.request_id
    model = SemanticModel(
        proposed(task("product", "recommend_profile", "T1", memory_needs=(MemoryNeed(),)))
    )
    catalog, skincare = profile_tools()
    service, events, _ = connected(
        model, runtime=SpecialistRuntime(catalog=catalog, skincare=skincare)
    )
    forbid_legacy(service, monkeypatch)
    response = await service.answer(req, "user:fixture")
    assert response.applied_memories[0].memory_id == memory.id
    sent = skincare.recommend.call_args.args[0]
    assert sent.intent_mode == "profile_only" and sent.skin_type == "dry" and sent.goals == []
    semantic_text = str(model.calls[0][0])
    assert (
        str(memory.id) not in semantic_text and memory.structured.display_value not in semantic_text
    )
    assert "private legacy marker" not in semantic_text
    read = next(e.result.result for e in events if e.phase == "read")
    assert read.memory_use[0].selection.memory_id == memory.id
    assert (
        next(c for c in read.inputs["task"]["effective_conditions"] if c["field"] == "skin_type")[
            "origin"
        ]
        == "approved_memory"
    )


@pytest.mark.parametrize("opt_out", [False, True])
async def test_current_user_profile_has_priority_and_does_not_apply_saved_profile(opt_out):
    model = SemanticModel(
        proposed(
            task(
                "product",
                "recommend_profile",
                "T1",
                memory_needs=(MemoryNeed(),),
                conditions=(condition("skin_type", "oily"),),
            )
        )
    )
    catalog, skincare = profile_tools("oiliness")
    req = request()
    if opt_out:
        req.message = "fixture 기억 쓰지 마"
    req._consultation_memories = (profile_memory("dry"),)
    service, events, _ = connected(
        model, runtime=SpecialistRuntime(catalog=catalog, skincare=skincare)
    )
    response = await service.answer(req, OWNER)
    assert skincare.recommend.call_args.args[0].skin_type == "oily"
    assert response.applied_memories == []
    assert next(e.result.result for e in events if e.phase == "read").memory_use == ()


@pytest.mark.parametrize("memories", [(), (profile_memory(), profile_memory("oily"))])
async def test_missing_or_ambiguous_profile_does_not_invent_a_value_or_call_catalog(memories):
    req = request()
    req._consultation_memories = memories
    catalog = AsyncMock()
    model = SemanticModel(
        proposed(task("product", "recommend_profile", "T1", memory_needs=(MemoryNeed(),)))
    )
    service, _, _ = connected(model, runtime=SpecialistRuntime(catalog=catalog))
    with pytest.raises(ApiError) as caught:
        await service.answer(req, OWNER)
    assert caught.value.code == "consultation_memory_input_required" and len(model.calls) == 1
    catalog.search_options.assert_not_awaited()


@pytest.mark.parametrize("duplicate_budget", [False, True])
async def test_reg_t05_budget_delta_and_explanation_withdrawal_keep_required_cream_and_evidence(
    duplicate_budget,
):
    values = (
        ("skin_goals", ["dryness"]),
        ("product_requirement", {"kind": "cream"}),
        ("max_price_krw", 20000),
        ("price_basis", "collected_snapshot"),
    )
    state = CanonicalRequestState(
        plan_id=uuid4(),
        tasks=(
            TaskSnapshot(
                task_id="T1",
                capability="skin",
                operation="consult",
                conditions_known=True,
                conditions=tuple(
                    Condition(
                        field=f,
                        value=v,
                        origin="prior_user",
                        strength="required",
                        source_ref="prior",
                        source_quote="prior",
                    )
                    for f, v in values
                ),
            ),
        ),
    )
    model = SemanticModel(
        SemanticProposal(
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
                    )
                    * (2 if duplicate_budget else 1),
                    requirement_changes=(
                        RequirementDelta(field="include_explanation", value=False, quote="fixture"),
                    ),
                ),
            ),
        )
    )
    catalog, skincare = profile_tools()
    service, events, _ = connected(
        model, state=state, runtime=SpecialistRuntime(catalog=catalog, skincare=skincare)
    )
    if duplicate_budget:
        model.outputs.append(model.outputs[0])
        before = state.model_dump(mode="json")
        with pytest.raises(ApiError) as caught:
            await service.answer(request(), OWNER)
        assert caught.value.code == "consultation_plan_invalid"
        assert any(e.rejection_code == "conflicting_field_changes" for e in events)
        catalog.search_options.assert_not_awaited()
        assert state.model_dump(mode="json") == before
        return
    response = await service.answer(request(), OWNER)
    assert response.knowledge is None
    assert catalog.search_options.call_args.args[0].max_price_krw == 30000
    read = next(e.result.result for e in events if e.phase == "read")
    assert read.inputs["task"]["recommendation_verification"] == "required"
    assert next(
        c["value"]
        for c in read.inputs["task"]["effective_conditions"]
        if c["field"] == "product_requirement"
    ) == {"kind": "cream"}


def displayed_products():
    return CanonicalRequestState(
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


async def test_u_s09_01_session_restore_replays_once_without_replanning_or_reordering(monkeypatch):
    monkeypatch.setattr("app.services.chat_service.legacy_owner_access", access)
    repo, catalog = Repository(), AsyncMock()
    _, bootstrap = await first_turn(repo)
    context = BeautyContext(
        issued_at=1,
        filters=BeautyFilters(),
        candidate_ids=["p1", "p2"],
        scope_ids=["p1", "p2"],
        selected_product_id="p1",
    )
    repo.state.context = context
    model = SemanticModel(
        proposed(
            task(
                "product",
                "price",
                "T1",
                references=(
                    ResultSetReference(
                        snapshot_id="R1", revision=1, display_unit="product_card", position=2
                    ),
                ),
            )
        )
    )
    catalog.get_product.return_value = option_result(("first", "second")).products[1]
    service, events, _ = connected(
        model,
        state=displayed_products(),
        runtime=SpecialistRuntime(catalog=catalog),
        sessions=repo,
        contexts=lambda req: {
            "T1": NativeReadContext(
                product=req.chat_context.model_copy(deep=True, update={"session": None})
            )
        },
    )
    req = request(
        request_type="beauty_consultation",
        chat_context=context.model_copy(
            deep=True, update={"session": bootstrap.chat_context.session}
        ),
    )
    result = await service.answer(req, OWNER)
    replay = await service.answer(req, OWNER)
    assert result.answer == replay.answer and len(repo.writes) == 2 and len(model.calls) == 1
    assert (
        result.chat_context.candidate_ids == ["p1", "p2"]
        and result.chat_context.selected_product_id == "p1"
    )
    catalog.get_product.assert_awaited_once_with("p2")
    assert (
        next(e.result.result for e in events if e.phase == "read").display.requested[0].product_id
        == "p2"
    )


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
async def test_look_operation_is_executed_without_owned_or_look_search_reclassification(
    operation, focus, monkeypatch
):
    model = SemanticModel(proposed(task("style", operation, "T1", references=(ref("look"),))))
    service, events, _ = connected(
        model,
        state=CanonicalRequestState(**selected_look()),
        runtime=SpecialistRuntime(catalog=StyleCatalog()),
        contexts={"T1": NativeReadContext(style_focus=focus)},
    )
    forbid_legacy(service, monkeypatch)
    result = await service.answer(request(), OWNER)
    assert result.style_recipe.look_id == "ST-A" and len(model.calls) == 1
    assert next(e.result.result for e in events if e.phase == "read").operation == operation


async def test_u_s09_04_multi_task_success_and_failure_use_one_semantic_plan_and_keep_success(
    monkeypatch,
):
    catalog = AsyncMock()
    products = option_result(("first", "second")).products
    catalog.get_product.side_effect = lambda pid: next(p for p in products if p.id == pid)
    catalog.get_style_look.side_effect = UpstreamError("synthetic look failure")
    state = displayed_products().model_copy(
        update={
            "selected": CanonicalRequestState(**selected_look()).selected,
            "selection_revision": 1,
        }
    )
    model = SemanticModel(
        proposed(
            task(
                "product",
                "compare",
                "C",
                references=tuple(
                    ResultSetReference(
                        snapshot_id="R1", revision=1, display_unit="product_card", position=i
                    )
                    for i in (1, 2)
                ),
            ),
            task("style", "registered_products", "S", references=(ref("look"),)),
        )
    )
    service, events, packets = connected(
        model, state=state, runtime=SpecialistRuntime(catalog=catalog)
    )
    forbid_legacy(service, monkeypatch)
    result = await service.answer(request(), OWNER)
    assert [p.id for p in result.products] == [
        "p1",
        "p2",
    ] and result.consultation.status == "partial"
    assert [(e.task_id, e.outcome) for e in events if e.phase == "read"] == [
        ("C", "fulfilled"),
        ("S", "error"),
    ]
    assert packets[0].budget.snapshot().model_calls == 1 and len(model.calls) == 1
    assert catalog.get_product.await_count == 2 and catalog.get_style_look.await_count == 1
    assert result._consultation_parent is None  # No implicit v2 or new legacy task persistence.


@pytest.mark.parametrize("failed_source", [False, True])
async def test_dependency_order_binding_and_failure_blocking_reuse_g8_executor(failed_source):
    catalog = StyleCatalog()
    if failed_source:
        catalog.get_style_look = AsyncMock(side_effect=UpstreamError("synthetic failure"))
    knowledge = KnowledgeService(Retrieval(), Model())
    model = SemanticModel(
        proposed(
            task("knowledge", "consult", "K", depends_on=("S",)),
            task("style", "registered_products", "S", references=(ref("look"),)),
        )
    )
    service, events, packets = connected(
        model,
        state=CanonicalRequestState(**selected_look()),
        runtime=SpecialistRuntime(
            catalog=catalog,
            knowledge=knowledge,
            knowledge_accounting=accounting(),
            embedding_accounting=accounting(),
        ),
    )
    await service.answer(request(), OWNER)
    reads = [e for e in events if e.phase == "read"]
    assert [e.task_id for e in reads] == ["S", "K"]
    if failed_source:
        assert reads[1].outcome == "not_run" and reads[1].rejection_code == "dependency_unavailable"
        assert packets[0].budget.snapshot().model_calls == 1
    else:
        assert reads[1].result.result.inputs["bound_values"]["recipe"] == reads[
            0
        ].result.result.payload.style_recipe.model_dump(mode="json")
        assert packets[0].budget.snapshot().model_calls == 5  # Semantic + embedding + 3 RAG stages.


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        '{"mode":"direct","answer":"x","owner":"other"}',
        json.dumps(
            {
                "mode": "tasks",
                "new_tasks": [
                    {
                        "task_id": "P",
                        "capability": "product",
                        "operation": "search",
                        "source_quotes": ["fixture"],
                        "conditions": [
                            {
                                "field": "max_price_krw",
                                "action": "keep",
                                "value": 30000,
                                "quote": "fixture",
                            }
                        ],
                    }
                ],
            }
        ),
    ],
)
async def test_invalid_model_output_is_terminal_and_never_enters_legacy_or_tools(
    content, monkeypatch
):
    catalog = AsyncMock()
    model = SemanticModel(content)
    service, events, _ = connected(model, runtime=SpecialistRuntime(catalog=catalog))
    forbid_legacy(service, monkeypatch)
    with pytest.raises(ApiError) as caught:
        await service.answer(request(), OWNER)
    assert caught.value.code == "consultation_plan_invalid" and len(model.calls) == 1
    assert events[-1].rejection_code == "invalid_semantic_output"
    catalog.search_options.assert_not_awaited()


async def test_all_task_permissions_are_checked_before_any_specialist_runs():
    model = SemanticModel(
        proposed(task("product", "search", "P"), task("knowledge", "consult", "K"))
    )
    catalog = AsyncMock()
    service, events, _ = connected(
        model, reads=frozenset({("product", "search")}), runtime=SpecialistRuntime(catalog=catalog)
    )
    with pytest.raises(ApiError):
        await service.answer(request(), OWNER)
    assert events[-1].rejection_code == "read_not_authorized"
    catalog.search_options.assert_not_awaited()


async def test_wrong_principal_is_rejected_before_semantic_model_call():
    model = SemanticModel(SemanticProposal(mode="direct", answer="x"))
    service, events, _ = connected(
        model,
        mutate_packet=lambda p: replace(
            p,
            authority=replace(
                p.authority, scope=replace(p.authority.scope, principal_key="guest:other")
            ),
        ),
    )
    with pytest.raises(ApiError):
        await service.answer(request(), OWNER)
    assert model.calls == [] and events[-1].rejection_code == "unified_request_scope_mismatch"


async def test_semantic_and_specialist_models_share_one_budget_and_cannot_reset_the_cap():
    from decimal import Decimal

    model = SemanticModel(proposed(task("general", "explain", "G")), "unused")
    service, events, _ = connected(
        model, limits=BudgetLimits(60, 100, 1, 200000, Decimal("10"), 1, 1)
    )
    with pytest.raises(ApiError) as caught:
        await service.answer(request(), OWNER)
    assert caught.value.code == "consultation_budget_exceeded" and len(model.calls) == 1
    assert events[-1].rejection_code == "model_call_limit"


async def test_both_arms_cannot_be_enabled_at_the_same_time():
    unified = UnifiedConsultationService(lambda *args: None)
    with pytest.raises(ValueError, match="exactly one"):
        ChatService(
            None,
            SimpleNamespace(configured=True),
            ab_reads=ABReadConnector(lambda *args: None),
            unified=unified,
        )


@pytest.mark.parametrize("protected", ["ar", "memory", "mixed_ar"])
async def test_protected_routes_keep_existing_owner_without_entering_unified(
    protected, monkeypatch
):
    model = SemanticModel()
    service, _, packets = connected(model)
    req = request()
    if protected == "ar":
        req.request_type = "ar_command"
    else:
        req.message = "내 피부가 건성인 것을 기억해줘" if protected == "memory" else "AR에 적용해줘"
    legacy = AsyncMock(return_value=ChatResponse(answer="Protected handler", products=[]))
    monkeypatch.setattr(service, "_answer", legacy)
    assert (await service.answer(req, OWNER)).answer == "Protected handler"
    assert packets == [] and model.calls == []
    legacy.assert_awaited_once()


@pytest.mark.parametrize("storage_failure", [False, True])
async def test_first_shade_requirement_commits_and_replays_guarded_question(
    monkeypatch, storage_failure
):
    from contextlib import aclosing

    import httpx

    from app.clients.input_guard_client import InputGuardClient
    from app.repositories.chat_session_repository import ChatSessionRepository
    from app.repositories.session_input_guard_repository import SessionInputGuardRepository
    from app.services.input_guard_gateway_service import InputGuardGateway
    from app.services.input_guard_runtime_service import _contracts
    from app.services.input_guard_service import InputGuardService
    from tests.test_chat_sessions import RedisDouble
    from tests.test_input_guard_unified_wiring import GuardPipeline, scripted_provider

    redis = RedisDouble()
    monkeypatch.setattr(redis, "pipeline", lambda transaction=True: GuardPipeline(redis))
    sessions = ChatSessionRepository(redis)
    if storage_failure:
        monkeypatch.setattr(
            sessions,
            "prepare_commit",
            AsyncMock(
                side_effect=ApiError(503, "Synthetic storage failure", "chat_session_unavailable")
            ),
        )
    context = BeautyContext(
        issued_at=1,
        filters=BeautyFilters(),
        candidate_ids=["a"],
        scope_ids=["a"],
        selected_product_id="a",
    )
    catalog = AsyncMock()
    catalog.get_product.return_value = product("a", 12000)
    model = SemanticModel(
        proposed(
            task(
                "product",
                "ingredient_check",
                "T1",
                references=(ref(),),
                conditions=(
                    condition(
                        "ingredient_conditions",
                        [{"ingredient_name": "향료", "operator": "includes"}],
                    ),
                ),
            )
        )
    )
    connected_service, _, _ = connected(
        model,
        sessions=sessions,
        runtime=SpecialistRuntime(catalog=catalog),
        state=CanonicalRequestState(**selected_product("a")),
        contexts={"T1": NativeReadContext(product=context)},
    )
    events = []
    main, auxiliary = _contracts()
    transport = httpx.MockTransport(scripted_provider(events))
    async with aclosing(
        InputGuardClient("synthetic", timeout_seconds=3, transport=transport)
    ) as provider:
        gateway = InputGuardGateway(
            InputGuardService(provider, main, policy_version="synthetic", contract_version=3),
            auxiliary,
            inspection_seconds=5,
            parent_seconds=10,
        )
        service = ChatService(
            None,
            None,
            catalog=catalog,
            sessions=sessions,
            unified=connected_service._unified,
            input_guard=gateway,
        )
        guard_ref = await SessionInputGuardRepository(redis).create_scope(OWNER)
        initial = request(
            request_type="beauty_consultation",
            guard_context=guard_ref,
            screen_context={"screenId": "product-detail", "productId": "a"},
        )
        if storage_failure:
            with pytest.raises(ApiError) as failed:
                await service.answer(initial, OWNER)
            assert failed.value.code == "chat_session_unavailable"
            with pytest.raises(ApiError) as replay:
                await service.answer(initial, OWNER)
            assert replay.value.code == "guard_request_in_progress"
        else:
            response = await service.answer(initial, OWNER)
            assert response.input_guard.decision == "ALLOW"
            assert response.ingredient_results[0].reason == "shade_required"
            pending = response.pending_clarification
            assert pending is not None
            stored = await sessions.load(OWNER, response.chat_context.session)
            assert stored.pending_clarification == pending
            assert pending.created_request_id == initial.request_id
            assert pending.result_set_id == stored.result_set_id
            assert pending.created_state_version == stored.state_version
            assert pending.expires_at == stored.expires_at
            assert pending.product_id == "a" and pending.missing_slot == "shade"
            assert [(c.ingredient_name, c.operator) for c in pending.ingredient_conditions] == [
                ("향료", "includes")
            ]
            assert await service.answer(initial, OWNER) == response
        assert events == ["main", "moderation", "qualification"]
        assert len(model.calls) == 1
        catalog.get_ingredients.assert_not_awaited()


async def test_u_s04_01_pending_question_survives_topic_change_and_resumes_exactly(monkeypatch):
    monkeypatch.setattr(get_settings(), "g1_supervisor_enabled", True)
    monkeypatch.setattr("app.services.chat_service.legacy_owner_access", access)
    repo, pending, context = await pending_session()
    catalog = AsyncMock()
    p = product("a", 12000)
    p.shades[0].id = "a-03"
    catalog.get_product.return_value = p
    catalog.get_product_option.return_value = SimpleNamespace(
        product_id="a", option_id="option-a", ar_shade_id="a-03"
    )
    catalog.get_ingredients.return_value = CatalogIngredients.model_validate(evidence(name="향료"))
    model = SemanticModel(
        SemanticProposal(mode="direct", answer="Other topic"),
        proposed(
            task(
                "product",
                "ingredient_check",
                "T1",
                references=(ref(),),
                conditions=(
                    condition(
                        "ingredient_conditions",
                        [{"ingredient_name": "향료", "operator": "includes"}],
                    ),
                ),
            )
        ),
    )
    service, events, _ = connected(
        model,
        sessions=repo,
        runtime=SpecialistRuntime(catalog=catalog),
        state=CanonicalRequestState(**selected_product("a", "a-03", "option-a")),
        contexts=lambda req: {
            "T1": NativeReadContext(
                product=req.chat_context.model_copy(deep=True, update={"session": None})
            )
        },
    )
    first = await service.answer(
        request(request_type="beauty_consultation", chat_context=context), OWNER
    )
    assert first.pending_clarification == pending and repo.state.pending_clarification == pending
    resumed = await service.answer(
        request(
            request_type="beauty_consultation",
            chat_context=first.chat_context,
            clarification_id=pending.id,
        ),
        OWNER,
    )
    assert resumed.pending_clarification is None and resumed.ingredient_results[0].verified
    assert len(repo.writes) == 3 and len(model.calls) == 2
    read = next(e.result for e in events if e.phase == "read")
    assert read.result_fingerprint == fingerprint(read.result)


async def test_unknown_semantic_cost_blocks_before_provider_call():
    model = SemanticModel(SemanticProposal(mode="direct", answer="unused"))
    service, events, _ = connected(
        model, mutate_packet=lambda p: replace(p, runtime=replace(p.runtime, model_accounting=None))
    )
    with pytest.raises(ApiError) as caught:
        await service.answer(request(), OWNER)
    assert caught.value.code == "consultation_budget_exceeded" and model.calls == []
    assert events[-1].rejection_code == "cost_unknown"


async def test_unavailable_memory_snapshot_is_distinct_from_an_authorized_empty_selection():
    model = SemanticModel(
        proposed(task("product", "recommend_profile", "T1", memory_needs=(MemoryNeed(),)))
    )
    catalog = AsyncMock()
    service, _, _ = connected(model, runtime=SpecialistRuntime(catalog=catalog))
    with pytest.raises(ApiError) as caught:
        await service.answer(request(), OWNER)
    assert caught.value.code == "consultation_memory_unavailable"
    catalog.search_options.assert_not_awaited()


async def test_g7_revocation_after_semantic_output_prevents_every_specialist_call():
    model = SemanticModel(proposed(task("product", "search", "P")))
    req = request(conversation_id=uuid4(), expected_conversation_version=0)
    req.request_id = uuid4()
    alive = [True]

    async def active():
        if not alive[0]:
            raise ApiError(409, "revoked", "request_interrupted")

    req._g7_execution = SimpleNamespace(
        owner_id="fixture",
        conversation_id=req.conversation_id,
        request_id=req.request_id,
        check_active=active,
    )
    original = model.complete_with_usage

    async def revoke(*args, **kwargs):
        result = await original(*args, **kwargs)
        alive[0] = False
        return result

    model.complete_with_usage = revoke
    catalog = AsyncMock()
    service, _, packets = connected(model, runtime=SpecialistRuntime(catalog=catalog))
    with pytest.raises(ApiError) as caught:
        await service.answer(req, "user:fixture")
    assert caught.value.code == "request_interrupted" and len(model.calls) == 1
    assert packets[0].budget.snapshot().usage_complete
    catalog.search_options.assert_not_awaited()


async def test_g7_owns_the_only_final_store_and_no_redis_copy_is_written():
    req = request(
        request_type="beauty_consultation", conversation_id=uuid4(), expected_conversation_version=0
    )
    req._g7_execution = SimpleNamespace(
        owner_id="fixture",
        conversation_id=req.conversation_id,
        request_id=req.request_id,
        check_active=AsyncMock(),
    )
    repo, catalog = Repository(), AsyncMock()
    catalog.search_options.return_value = option_result()
    model = SemanticModel(
        proposed(task("product", "search", "T1", conditions=(condition("category", "skincare"),)))
    )
    service, _, _ = connected(model, sessions=repo, runtime=SpecialistRuntime(catalog=catalog))
    response = await service.answer(req, "user:fixture")
    assert response.products and response.conversation is None and repo.writes == []


async def test_cyclic_dependencies_are_rejected_before_any_tool_or_second_model_call():
    model = SemanticModel(
        proposed(
            task("product", "search", "P", depends_on=("K",)),
            task("knowledge", "consult", "K", depends_on=("P",)),
        )
    )
    catalog = AsyncMock()
    service, events, _ = connected(model, runtime=SpecialistRuntime(catalog=catalog))
    with pytest.raises(ApiError):
        await service.answer(request(), OWNER)
    assert events[-1].rejection_code == "dependency_cycle" and len(model.calls) == 1
    catalog.search_options.assert_not_awaited()


async def test_legacy_state_unknown_operation_is_not_guessed_by_unified():
    state = CanonicalRequestState(
        plan_id=uuid4(), tasks=(TaskSnapshot(task_id="P", capability="product"),)
    )
    model = SemanticModel(
        SemanticProposal(
            mode="tasks",
            plan_id=state.plan_id,
            version=1,
            changes=(TaskDelta(task_id="P", operation="update", quote="fixture"),),
        )
    )
    catalog = AsyncMock()
    service, events, _ = connected(model, state=state, runtime=SpecialistRuntime(catalog=catalog))
    with pytest.raises(ApiError):
        await service.answer(request(), OWNER)
    assert events[-1].rejection_code == "legacy_operation_unknown"
    catalog.search_options.assert_not_awaited()


async def test_whole_task_withdrawal_does_not_claim_saved_state_changed_before_v2_gate():
    state = CanonicalRequestState(
        plan_id=uuid4(),
        tasks=(
            TaskSnapshot(
                task_id="P", capability="product", operation="search", conditions_known=True
            ),
        ),
    )
    model = SemanticModel(
        SemanticProposal(
            mode="tasks",
            plan_id=state.plan_id,
            version=1,
            changes=(TaskDelta(task_id="P", operation="withdraw", quote="fixture"),),
        )
    )
    before = fingerprint(state)
    service, _, _ = connected(model, state=state)
    with pytest.raises(ApiError) as caught:
        await service.answer(request(), OWNER)
    assert caught.value.code == "consultation_state_transition_required"
    assert fingerprint(state) == before


async def test_server_must_provide_context_and_unified_never_falls_back(monkeypatch):
    service = ChatService(
        None,
        SimpleNamespace(configured=True),
        unified=UnifiedConsultationService(lambda *args: None),
    )
    forbid_legacy(service, monkeypatch)
    with pytest.raises(ApiError) as caught:
        await service.answer(request(), OWNER)
    assert caught.value.code == "consultation_context_unavailable"


@pytest.mark.parametrize("explanation", ["knowledge", "general"])
async def test_new_persistent_multi_task_state_is_blocked_before_reads_until_compatibility_gate(
    explanation,
):
    req = request(
        request_type="beauty_consultation", conversation_id=uuid4(), expected_conversation_version=0
    )
    req._g7_execution = SimpleNamespace(
        owner_id="fixture",
        conversation_id=req.conversation_id,
        request_id=req.request_id,
        check_active=AsyncMock(),
    )
    model = SemanticModel(
        proposed(
            task("product", "search", "P"),
            task(
                explanation,
                "consult" if explanation == "knowledge" else "explain",
                "K",
            ),
        )
    )
    catalog = AsyncMock()
    service, _, _ = connected(model, runtime=SpecialistRuntime(catalog=catalog))
    with pytest.raises(ApiError) as caught:
        await service.answer(req, "user:fixture")
    assert caught.value.code == "consultation_state_transition_required"
    catalog.search_options.assert_not_awaited()


@pytest.mark.parametrize("failed_part", [None, "general", "product", "writer"])
async def test_combined_general_and_product_keep_success_and_one_shared_budget(
    monkeypatch,
    failed_part,
):
    class Model(SemanticModel):
        async def complete_with_usage(self, messages, **kwargs):
            if len(self.calls) == 1 and failed_part == "general":
                self.calls.append((messages, kwargs))
                raise UpstreamError("synthetic explanation failure")
            return await super().complete_with_usage(messages, **kwargs)

    model = Model(
        proposed(
            task("general", "explain", "G"),
            task(
                "product",
                "price",
                "P",
                references=(ref(),),
            ),
        ),
        "General explanation",
    )
    catalog = AsyncMock()
    if failed_part == "product":
        catalog.get_product.side_effect = UpstreamError("synthetic product failure")
    else:
        catalog.get_product.return_value = product("a", 12000)
    captured = {}

    async def compose(packet, response, results, active, **kwargs):
        captured.update(results={r.result.task_id: r.result for r in results})
        if failed_part == "writer":
            raise FinalResponseUnavailable("synthetic writer failure")
        return response

    service, events, packets = connected(
        model,
        runtime=SpecialistRuntime(catalog=catalog),
        state=CanonicalRequestState(**selected_product("a", "real-shade")),
        compose=compose,
    )
    forbid_legacy(service, monkeypatch)
    result = await service.answer(request(), OWNER)
    assert set(captured["results"]) == {"G", "P"}
    assert [e.task_id for e in events if e.phase == "read"] == ["G", "P"]
    assert len(model.calls) == 2 and packets[0].budget.snapshot().model_calls == 2
    assert result._consultation_parent is None and result.conversation is None
    if failed_part != "general":
        assert "General explanation" in result.answer
    if failed_part != "product":
        assert result.products[0].id == "a" and "12,000" in result.answer
    assert result.consultation.status == ("partial" if failed_part else "completed")


async def test_combined_search_context_with_empty_query_round_trips():
    model = SemanticModel(
        proposed(
            task("general", "explain", "G"),
            task("product", "search", "P", conditions=(condition("category", "skincare"),)),
        ),
        "General explanation",
    )
    catalog = AsyncMock()
    catalog.search_options.return_value = option_result()
    service, _, _ = connected(model, runtime=SpecialistRuntime(catalog=catalog))

    response = await service.answer(request(), OWNER)

    assert response.products and response.chat_context is not None
    restored = BeautyContext.model_validate_json(response.chat_context.model_dump_json())
    assert restored.filters.query == ""
    assert restored.candidate_ids == [product.id for product in response.products]


async def test_session_candidates_match_only_displayed_product_cards():
    async def show_two(packet, response, results, check_active, **kwargs):
        assert response.chat_context is not None
        assert len(response.chat_context.candidate_ids) == 5
        response.products = response.products[:2]
        return response

    model = SemanticModel(
        proposed(task("product", "search", "P", conditions=(condition("category", "skincare"),)))
    )
    catalog = AsyncMock()
    catalog.search_options.return_value = option_result(
        ("one", "two", "hidden1", "hidden2", "hidden3")
    )
    service, _, _ = connected(model, runtime=SpecialistRuntime(catalog=catalog), compose=show_two)

    response = await service.answer(request(), OWNER)

    assert [product.id for product in response.products] == ["p1", "p2"]
    assert response.chat_context.candidate_ids == ["p1", "p2"]
    assert response.chat_context.scope_ids == ["p1", "p2"]
    assert {item.product_id for item in response.chat_context.option_scope} == {"p1", "p2"}


async def test_general_explanation_does_not_delay_independent_product_read():
    product_started = asyncio.Event()

    class DelayedGeneral(SemanticModel):
        async def complete_with_usage(self, messages, **kwargs):
            if messages[0]["content"].startswith("You are VISHUE"):
                await asyncio.wait_for(product_started.wait(), timeout=1)
            return await super().complete_with_usage(messages, **kwargs)

    model = DelayedGeneral(
        proposed(
            task("general", "explain", "G"),
            task("product", "price", "P", references=(ref(),)),
        ),
        "General explanation",
    )
    catalog = AsyncMock()

    async def read_product(_product_id):
        product_started.set()
        return product("a", 12000)

    catalog.get_product.side_effect = read_product
    service, _, packets = connected(
        model,
        runtime=SpecialistRuntime(catalog=catalog),
        state=CanonicalRequestState(**selected_product("a", "real-shade")),
    )
    response = await service.answer(request(), OWNER)
    assert product_started.is_set()
    assert "General explanation" in response.answer
    assert [item.id for item in response.products] == ["a"]
    assert packets[0].budget.snapshot().model_calls == 2


@pytest.mark.parametrize("invalid", ["dependent_general", "dependent_product", "two_general"])
async def test_mixed_general_cannot_be_a_dependency_or_duplicate_execution(invalid):
    general = task(
        "general", "explain", "G", depends_on=("P",) if invalid == "dependent_general" else ()
    )
    product_task = task(
        "product",
        "price",
        "P",
        references=(ref(),),
        depends_on=("G",) if invalid == "dependent_product" else (),
    )
    tasks = [general, product_task]
    if invalid == "two_general":
        tasks.append(task("general", "explain", "G2"))
    model, catalog = SemanticModel(proposed(*tasks)), AsyncMock()
    service, events, _ = connected(
        model,
        runtime=SpecialistRuntime(catalog=catalog),
        state=CanonicalRequestState(**selected_product("a")),
    )
    with pytest.raises(ApiError):
        await service.answer(request(), OWNER)
    assert events[-1].rejection_code == "unsupported_multi_task_boundary"
    assert len(model.calls) == 1 and not catalog.mock_calls


@pytest.mark.parametrize("count", [2, 3])
async def test_reference_followup_keeps_actual_prior_candidates_scope_and_budget(count):
    plan = uuid4()
    state = CanonicalRequestState(
        plan_id=plan,
        version=2,
        tasks=(
            TaskSnapshot(
                task_id="P",
                capability="product",
                operation="search",
                conditions_known=True,
                conditions=tuple(
                    Condition(
                        field=field,
                        value=value,
                        origin="prior_user",
                        strength="required",
                        source_ref="previous",
                        source_quote="previous",
                    )
                    for field, value in (("category", "skincare"), ("max_price_krw", 20000))
                ),
                unresolved_requirements=(
                    {"requirement_id": "R1", "text": "old quality", "quote": "previous"},
                ),
            ),
        ),
        result_snapshots=(
            ResultSnapshot(
                snapshot_id="shown",
                revision=1,
                display_unit="product_card",
                source_task_id="P",
                entities=tuple(ProductReference(product_id=f"p{i}") for i in range(1, count + 1)),
            ),
        ),
    )
    proposal = SemanticProposal(
        mode="tasks",
        plan_id=plan,
        version=2,
        changes=(
            TaskDelta(
                task_id="P",
                operation="update",
                quote="fixture",
                references=tuple(
                    ResultSetReference(
                        snapshot_id="shown",
                        revision=1,
                        display_unit="product_card",
                        position=i,
                    )
                    for i in range(1, count + 1)
                ),
                unresolved_changes=(
                    {
                        "requirement_id": "R1",
                        "action": "set",
                        "text": "fixture",
                        "quote": "fixture",
                    },
                ),
            ),
        ),
    )
    catalog, skincare = AsyncMock(), AsyncMock()
    catalog.search_options.return_value = option_result(tuple(f"item {i}" for i in range(count)))
    service, events, _ = connected(
        SemanticModel(proposal),
        state=state,
        runtime=SpecialistRuntime(catalog=catalog, skincare=skincare),
    )
    await service.answer(request(), OWNER)
    sent = catalog.search_options.call_args.args[0]
    assert sent.product_ids == [f"p{i}" for i in range(1, count + 1)]
    assert sent.category == "skincare" and sent.max_price_krw == 20000
    skincare.recommend.assert_not_awaited()
    read = next(e.result.result for e in events if e.phase == "read")
    assert read.operation == "search" and not read.memory_use
    assert read.inputs["task"]["unresolved_requirements"][0]["text"] == "fixture"


@pytest.mark.parametrize("count", [2, 3])
async def test_comparison_cardinality_remains_exactly_two_without_semantic_retry(count):
    from app.schemas.consultation_request import RequestEnvelope
    from app.services.consultation_request_contract import ContractViolation, compile_request

    state = CanonicalRequestState(
        result_snapshots=(
            ResultSnapshot(
                snapshot_id="shown",
                revision=1,
                display_unit="product_card",
                source_task_id="P",
                entities=tuple(ProductReference(product_id=f"p{i}") for i in range(1, count + 1)),
            ),
        )
    )
    proposal = proposed(
        task(
            "product",
            "compare",
            "C",
            references=tuple(
                ResultSetReference(
                    snapshot_id="shown", revision=1, display_unit="product_card", position=i
                )
                for i in range(1, count + 1)
            ),
        )
    )
    if count == 2:
        compiled = compile_request(proposal, RequestEnvelope(request(), state))
        assert [r.entity.product_id for r in compiled.new_tasks[0].references] == ["p1", "p2"]
    else:
        model = SemanticModel(proposal)
        service, events, _ = connected(model, state=state)
        packet = service._unified._prepare(request(), OWNER)
        with pytest.raises(ContractViolation, match="product_reference_required"):
            await service._unified._checked_interpretation(packet, AsyncMock())
        assert len(model.calls) == 1 and not events


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("wrong_version", [False, True])
async def test_plan_metadata_does_not_use_selection_or_conversation_revision(
    existing,
    wrong_version,
):
    from app.services.consultation_request_contract import ContractViolation

    state = CanonicalRequestState(
        **selected_look(), **({"plan_id": uuid4(), "version": 2} if existing else {})
    )
    proposal = SemanticProposal(
        mode="tasks",
        plan_id=state.plan_id,
        version=1 if wrong_version else state.version if existing else None,
        new_tasks=(task("style", "registered_products", "S", references=(ref("look"),)),),
    )
    model = SemanticModel(proposal)
    service, events, _ = connected(model, state=state)
    packet = service._unified._prepare(request(), OWNER)
    before = state.model_dump_json()
    if wrong_version:
        with pytest.raises(ContractViolation, match="stale_plan" if existing else "unknown_plan"):
            await service._unified._checked_interpretation(packet, AsyncMock())
    else:
        accepted = await service._unified._checked_interpretation(packet, AsyncMock())
        assert accepted.plan_id == state.plan_id
        assert accepted.version == (state.version if existing else None)
    assert len(model.calls) == 1 and not events and state.model_dump_json() == before


async def test_mixed_answer_and_tasks_remain_invalid_before_specialist_io():
    raw = proposed(task("product", "search", "P")).model_dump()
    raw["answer"] = "This cannot be a direct answer and a task plan"
    model, catalog = SemanticModel(json.dumps(raw)), AsyncMock()
    service, events, _ = connected(model, runtime=SpecialistRuntime(catalog=catalog))
    with pytest.raises(ApiError):
        await service.answer(request(), OWNER)
    assert events[-1].rejection_code == "invalid_semantic_output"
    assert len(model.calls) == 1 and not catalog.mock_calls


@pytest.mark.parametrize("used", [(), ("T1", "T3"), ("T1", "T2", "T3", "T4", "T5")])
async def test_semantic_input_lists_unused_task_ids_without_rewriting_canonical(used):
    state = CanonicalRequestState(
        plan_id=uuid4() if used else None,
        tasks=tuple(
            TaskSnapshot(
                task_id=i, capability="general", operation="explain", conditions_known=True
            )
            for i in used
        ),
    )
    model = SemanticModel(SemanticProposal(mode="direct", answer="Fixture explanation"))
    service, _, _ = connected(model, state=state)
    before = state.model_dump_json()
    await service.answer(request(), OWNER)
    material = json.loads(model.calls[0][0][1]["content"])
    assert material["available_new_task_ids"] == [
        f"T{i}" for i in range(1, 6) if f"T{i}" not in used
    ]
    assert material["remaining_task_slots"] == 5 - len(used)
    assert state.model_dump_json() == before


@pytest.mark.parametrize("conflict", [False, True])
async def test_budget_and_output_update_keeps_profile_operation_and_all_prior_conditions(conflict):
    from app.services.consultation_request_contract import ContractViolation, compile_request

    state = CanonicalRequestState(
        plan_id=uuid4(),
        version=2,
        tasks=(
            TaskSnapshot(
                task_id="T2",
                capability="product",
                operation="recommend_profile",
                conditions_known=True,
                conditions=tuple(
                    Condition(
                        field=f,
                        value=v,
                        origin="prior_user",
                        strength="required",
                        source_ref="previous",
                        source_quote="previous",
                    )
                    for f, v in (
                        ("category", "skincare"),
                        ("product_requirement", {"kind": "cream"}),
                        ("skin_goals", ["dryness"]),
                        ("max_price_krw", 20000),
                        (
                            "ingredient_conditions",
                            [{"ingredient_name": "Panthenol", "operator": "includes"}],
                        ),
                    )
                ),
            ),
        ),
    )
    delta = TaskDelta(
        task_id="T2",
        operation="update",
        quote="fixture",
        condition_changes=(condition("max_price_krw", 30000),),
        requirement_changes=(
            RequirementDelta(field="include_explanation", value=False, quote="fixture"),
        ),
        **(
            {"product_operation": "search", "read_operation": "recommend_profile"}
            if conflict
            else {}
        ),
    )
    model = SemanticModel(
        SemanticProposal(mode="tasks", plan_id=state.plan_id, version=2, changes=(delta,))
    )
    service, events, _ = connected(model, state=state)
    packet = service._unified._prepare(request(), OWNER)
    before = state.model_dump_json()
    if conflict:
        with pytest.raises(ContractViolation, match="legacy_operation_conflict"):
            await service._unified._checked_interpretation(packet, AsyncMock())
    else:
        accepted = await service._unified._checked_interpretation(packet, AsyncMock())
        changed = compile_request(accepted, packet.envelope).changes[0].task
        values = {c.field: c.value for c in changed.effective_conditions}
        assert changed.operation == "recommend_profile"
        assert not changed.requirements.include_explanation
        assert values == {
            **{c.field: c.value for c in state.tasks[0].conditions},
            "max_price_krw": 30000,
        }
    assert len(model.calls) == 1 and not events and state.model_dump_json() == before


@pytest.mark.parametrize("duplicate", [False, True])
async def test_new_look_work_uses_a_free_id_while_duplicate_remains_rejected(duplicate):
    from app.services.consultation_request_contract import ContractViolation

    state = CanonicalRequestState(
        plan_id=uuid4(),
        **selected_look(),
        tasks=(
            TaskSnapshot(
                task_id="T1",
                capability="style",
                operation="registered_products",
                conditions_known=True,
            ),
        ),
    )
    proposal = SemanticProposal(
        mode="tasks",
        plan_id=state.plan_id,
        version=1,
        new_tasks=(task("style", "guide", "T1" if duplicate else "T2", references=(ref("look"),)),),
    )
    model = SemanticModel(proposal)
    service, events, _ = connected(model, state=state)
    packet = service._unified._prepare(request(), OWNER)
    if duplicate:
        with pytest.raises(ContractViolation, match="duplicate_task"):
            await service._unified._checked_interpretation(packet, AsyncMock())
    else:
        accepted = await service._unified._checked_interpretation(packet, AsyncMock())
        assert accepted.new_tasks[0].task_id == "T2"
    assert len(model.calls) == 1 and not events


async def test_structured_mixed_request_keeps_kind_budget_ingredients_and_goal_in_profile_task():
    from app.services.consultation_request_contract import compile_request

    model = SemanticModel(
        proposed(
            task("general", "explain", "T1"),
            task(
                "product",
                "recommend_profile",
                "T2",
                conditions=(
                    condition("category", "skincare"),
                    condition("product_requirement", {"kind": "cream"}),
                    condition("max_price_krw", 20000),
                    condition("price_basis", "catalog_reference"),
                    condition("skin_goals", ["dryness"]),
                    condition(
                        "ingredient_conditions",
                        [{"ingredient_name": "Panthenol", "operator": "includes"}],
                    ),
                ),
            ),
        )
    )
    service, events, _ = connected(model)
    packet = service._unified._prepare(request(), OWNER)
    accepted = await service._unified._checked_interpretation(packet, AsyncMock())
    profile = compile_request(accepted, packet.envelope).new_tasks[1]
    values = {c.field: c.value for c in profile.effective_conditions}
    assert values["product_requirement"] == {"kind": "cream"}
    assert values["max_price_krw"] == 20000 and values["skin_goals"] == ["dryness"]
    assert values["ingredient_conditions"][0]["ingredient_name"] == "Panthenol"
    assert profile.recommendation_input.product_requirement.kind == "cream"
    system = model.calls[0][0][0]["content"]
    assert "A source quote alone does" in system
    assert "Legacy compatibility field. Omit" in system
    assert len(model.calls) == 1 and not events


async def test_profile_suitability_followup_retains_operation_three_targets_and_all_constraints():
    from app.services.consultation_request_contract import compile_request

    state = CanonicalRequestState(
        plan_id=uuid4(),
        version=2,
        tasks=(
            TaskSnapshot(
                task_id="T1",
                capability="product",
                operation="recommend_profile",
                conditions_known=True,
                conditions=tuple(
                    Condition(
                        field=f,
                        value=v,
                        origin="prior_user",
                        strength="required",
                        source_ref="previous",
                        source_quote="previous",
                    )
                    for f, v in (
                        ("category", "skincare"),
                        ("product_requirement", {"kind": "cream"}),
                        ("max_price_krw", 20000),
                        ("skin_goals", ["dryness"]),
                        ("moisturizing", True),
                        (
                            "ingredient_conditions",
                            [{"ingredient_name": "Panthenol", "operator": "includes"}],
                        ),
                    )
                ),
            ),
        ),
        result_snapshots=(
            ResultSnapshot(
                snapshot_id="shown",
                revision=1,
                display_unit="product_card",
                source_task_id="T1",
                entities=tuple(ProductReference(product_id=f"p{i}") for i in range(1, 4)),
            ),
        ),
    )
    model = SemanticModel(
        SemanticProposal(
            mode="tasks",
            plan_id=state.plan_id,
            version=2,
            changes=(
                TaskDelta(
                    task_id="T1",
                    operation="update",
                    quote="fixture",
                    references=tuple(
                        ResultSetReference(
                            snapshot_id="shown", revision=1, display_unit="product_card", position=i
                        )
                        for i in range(1, 4)
                    ),
                    unresolved_changes=(
                        {
                            "requirement_id": "R1",
                            "action": "set",
                            "text": "conditional suitability",
                            "quote": "fixture",
                        },
                    ),
                ),
            ),
        )
    )
    service, events, _ = connected(model, state=state)
    packet = service._unified._prepare(request(), OWNER)
    before = state.model_dump_json()
    accepted = await service._unified._checked_interpretation(packet, AsyncMock())
    compiled = compile_request(accepted, packet.envelope).changes[0].task
    assert compiled.operation == "recommend_profile"
    assert [(r.entity.product_id, r.position) for r in compiled.references] == [
        (f"p{i}", i) for i in range(1, 4)
    ]
    assert compiled.conditions == state.tasks[0].conditions
    assert compiled.recommendation_input.goals == ("dryness",)
    assert compiled.unresolved_requirements[0].text == "conditional suitability"
    assert "update that same recommend_profile task" in model.calls[0][0][0]["content"]
    assert state.model_dump_json() == before and not events


@pytest.mark.parametrize("kind,word", [("position", "바깥쪽"), ("tool", "브러시")])
async def test_model_typed_style_advice_reaches_existing_leaf_without_native_focus_injection(
    monkeypatch,
    kind,
    word,
):
    model = SemanticModel(
        proposed(
            task(
                "style",
                "advice",
                "T1",
                references=(ref("look"),),
                style_focus={
                    "operation": "advice",
                    "zone": "blush",
                    "advice_kind": kind,
                    "allow_general": True,
                },
            )
        )
    )
    service, events, _ = connected(
        model,
        runtime=SpecialistRuntime(catalog=StyleCatalog()),
        state=CanonicalRequestState(**selected_look()),
    )
    forbid_legacy(service, monkeypatch)
    result = await service.answer(request(), OWNER)
    assert word in result.answer and result.style_recipe.look_id == "ST-A"
    read = next(e.result for e in events if e.phase == "read")
    assert read.result.inputs["native_context"]["style_focus"]["advice_kind"] == kind
    assert len(model.calls) == 1


def color_memory(family="coral", *, area="lip", version=1, memory_id=None):
    from app.services.memory_registry import build_value

    return ConsultationMemory(
        id=memory_id or uuid4(),
        version=version,
        structured=build_value("makeup.color", {"area": area, "family": family}, "ko"),
    )


def color_tools(*, wrong_shade=False):
    from app.schemas.catalog import OptionSearchResponse

    raw = option_result(("pink tint", "coral tint")).model_dump(by_alias=True, mode="json")
    for index, family in enumerate(("pink", "coral"), 1):
        item = product(f"p{index}", 18000)
        item.shades[0] = item.shades[0].model_copy(
            update={
                "id": f"s{index}",
                "name": family,
                "color_family": family,
                "measure_method": "user_verified",
            }
        )
        raw["products"][index - 1] = item.model_dump(by_alias=True, mode="json")
        raw["items"][index - 1]["shadeId"] = f"s{index}"
        raw["items"][index - 1]["price"].update(
            requestedBasis="catalog_reference",
            observedBasis="catalog_reference",
        )
    if wrong_shade:
        raw["items"][1]["shadeId"] = "unrelated-option-shade"
    catalog = AsyncMock()
    catalog.search_options.return_value = OptionSearchResponse.model_validate(raw)
    catalog.search_products.return_value = list(catalog.search_options.return_value.products)

    async def search(value):
        result = catalog.search_options.return_value
        if value.product_ids is not None:
            return result.model_copy(
                update={
                    "products": [p for p in result.products if p.id in value.product_ids],
                    "items": [i for i in result.items if i.product_id in value.product_ids],
                }
            )
        return result

    catalog.search_options.side_effect = search
    return catalog


def color_proposal():
    return proposed(
        task(
            "product",
            "search",
            "T1",
            conditions=(condition("category", "lip"),),
            memory_needs=(MemoryNeed(key="makeup.color", area="lip"),),
        )
    )


@pytest.mark.parametrize(
    "policy",
    [
        "coral",
        "pink",
        "missing",
        "wrong_area",
        "optout",
        "duplicate",
    ],
)
async def test_color_memory_semantic_need_uses_only_server_snapshot(policy):
    req = request(conversation_id=uuid4(), expected_conversation_version=0)
    req.request_id = uuid4()
    req.message = "fixture 내 취향에 맞는 립 제품 추천해줘"
    memory = color_memory(
        "pink" if policy == "pink" else "coral", area="cheek" if policy == "wrong_area" else "lip"
    )
    pool = () if policy == "missing" else (memory,)
    if policy == "duplicate":
        pool = (memory, color_memory())
    if policy == "optout":
        req.message += " 기억 쓰지 마"
    req._consultation_memories = None
    resolver = AsyncMock(return_value=pool)
    req._g7_execution = SimpleNamespace(
        check_active=AsyncMock(),
        resolve_memory_needs=resolver,
        owner_id="fixture",
        conversation_id=req.conversation_id,
        request_id=req.request_id,
    )
    model, catalog = SemanticModel(color_proposal()), color_tools()
    service, events, _ = connected(model, runtime=SpecialistRuntime(catalog=catalog))
    if policy == "duplicate":
        with pytest.raises(ApiError) as caught:
            await service.answer(req, "user:fixture")
        assert caught.value.code == "consultation_memory_input_required"
        catalog.search_options.assert_not_awaited()
        return
    response = await service.answer(req, "user:fixture")
    if policy == "optout":
        resolver.assert_not_awaited()
        assert not response.applied_memories
    elif policy in {"missing", "wrong_area"}:
        assert response.result_type == "clarification" and not response.products
        catalog.search_options.assert_not_awaited()
    else:
        resolver.assert_awaited_once_with(("makeup.color",))
        assert response.products[0].id == ("p2" if policy == "coral" else "p1")
        read = next(e.result.result for e in events if e.phase == "read")
        assert read.memory_use[0].selection.memory_id == memory.id
        assert read.memory_use[0].selection.family == policy
        assert str(memory.id) not in json.dumps(model.calls[0], ensure_ascii=False)
        if policy == "coral":
            assert response.applied_memories[0].matches[0].shade_id == "s2"
        assert read.memory_use[0].selection.version == memory.version


async def test_color_preference_falls_back_without_relaxing_required_budget():
    req = request()
    req.message = "fixture 내 취향에 맞는 립 제품 추천해줘"
    req._consultation_memories = (color_memory(),)
    catalog = color_tools()
    original = catalog.search_options.return_value.model_dump_json()

    async def options(value):
        result = catalog.search_options.return_value.model_copy(deep=True)
        result.items[1].checks[1].verdict = "NOT_MATCH"
        result.items[1].group = "EXCLUDED"
        if value.product_ids:
            result = result.model_copy(
                update={
                    "products": [p for p in result.products if p.id in value.product_ids],
                    "items": [i for i in result.items if i.product_id in value.product_ids],
                }
            )
        return result

    catalog.search_options.side_effect = options
    proposal = proposed(
        task(
            "product",
            "search",
            "P",
            conditions=(condition("category", "lip"), condition("max_price_krw", 20000)),
            memory_needs=(MemoryNeed(key="makeup.color", area="lip"),),
        )
    )
    service, _, _ = connected(SemanticModel(proposal), runtime=SpecialistRuntime(catalog=catalog))
    response = await service.answer(req, OWNER)
    assert [p.id for p in response.products] == ["p1"]
    assert not response.applied_memories
    assert catalog.search_options.await_count == 2
    calls = [c.args[0] for c in catalog.search_options.call_args_list]
    assert calls[0].product_ids == ["p2"] and calls[1].product_ids is None
    assert all(c.category == "lip" and c.max_price_krw == 20000 for c in calls)
    assert catalog.search_options.return_value.model_dump_json() == original


@pytest.mark.parametrize("value", [{}, {"kind": None, "name_term": None}])
async def test_empty_product_identity_stays_invalid_before_memory_or_catalog_reads(value):
    raw = {
        "mode": "tasks",
        "new_tasks": [
            {
                "task_id": "P",
                "capability": "product",
                "operation": "search",
                "source_quotes": ["fixture"],
                "conditions": [
                    {"field": "category", "action": "set", "value": "lip", "quote": "fixture"},
                    {
                        "field": "product_requirement",
                        "action": "set",
                        "value": value,
                        "quote": "fixture",
                    },
                ],
                "memory_needs": [{"key": "makeup.color", "area": "lip"}],
            }
        ],
    }
    model, catalog = SemanticModel(json.dumps(raw)), AsyncMock()
    service, events, _ = connected(model, runtime=SpecialistRuntime(catalog=catalog))
    with pytest.raises(ApiError) as caught:
        await service.answer(request(), OWNER)
    assert caught.value.code == "consultation_plan_invalid"
    assert events[-1].rejection_code == "invalid_semantic_output"
    assert len(model.calls) == 1 and not catalog.mock_calls
