"""Separated G2 lifecycle over a local repository double; no Redis/DB/model calls."""

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.core.errors import ApiError
from app.schemas.chat import (
    BeautyContext,
    BeautyFilters,
    ChatRequest,
    ChatResponse,
    ChatSessionState,
    NativeProductRead,
)
from app.schemas.supervisor import ToolResult
from app.services.chat_session_service import load_session_scope, store_session_reply
from tests.test_consultation_execution_contract import no_network as no_network

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("no_network")]


@pytest.fixture
def anyio_backend():
    return "asyncio"


@asynccontextmanager
async def access(owner_id, *, conversation_id=None):
    assert owner_id is None
    yield


class Repository:
    ttl_seconds = 600

    def __init__(self):
        self.state = None
        self.writes = []
        self.check_new_request = AsyncMock()

    async def load(self, owner, ref, *, conversation_id=None):
        assert owner == self.state.owner
        if ref.session_id != self.state.session_id:
            raise ApiError(410, "expired", "chat_session_expired")
        return self.state.model_copy(deep=True)

    async def commit(self, state, previous):
        assert previous == (self.state.state_version if self.state else None)
        self.writes.append((state, previous))
        self.state = state.model_copy(deep=True)


def response():
    result = ChatResponse(
        answer="Synthetic product read",
        products=[],
        chat_context=BeautyContext(issued_at=0, filters=BeautyFilters(category="lip")),
    )
    result.tool_result = ToolResult(tool="beauty", status="success")
    return result


async def first_turn(repo, native_read=None):
    request = ChatRequest(message="fixture", request_id=uuid4())
    loaded = await load_session_scope(request, "guest:fixture", repo, owner_access=access)
    answer = response()
    answer._native_product_read = native_read
    reply = await store_session_reply(
        request,
        "guest:fixture",
        repo,
        loaded.state,
        loaded.ref,
        answer,
        loaded.request_id,
        loaded.fingerprint,
        loaded.conversation_id,
        next_pending=None,
        renewed=True,
        owner_access=access,
    )
    return request, reply


async def test_displayed_product_scope_survives_session_storage(monkeypatch):
    from app.core.config import get_settings
    from app.schemas.catalog import IngredientSelection

    monkeypatch.setattr(get_settings(), "g1_supervisor_enabled", True)
    repo = Repository()
    request = ChatRequest(message="추천", locale="ko", request_id=uuid4())
    loaded = await load_session_scope(request, "guest:fixture", repo, owner_access=access)
    answer = ChatResponse(
        answer="추천 후보",
        products=[
            {"id": pid, "brand": "Brand", "name": pid, "category": "skincare"}
            for pid in ("p1", "p2")
        ],
        chat_context=BeautyContext(
            issued_at=0,
            filters=BeautyFilters(category="skincare"),
            candidate_ids=["p1", "p2"],
            scope_ids=["p1", "p2"],
            option_scope=[
                IngredientSelection(product_id=pid, option_id=f"{pid}-option")
                for pid in ("p1", "p2")
            ],
        ),
    )
    saved = await store_session_reply(
        request,
        "guest:fixture",
        repo,
        loaded.state,
        loaded.ref,
        answer,
        loaded.request_id,
        loaded.fingerprint,
        loaded.conversation_id,
        next_pending=None,
        renewed=True,
        owner_access=access,
    )
    followup = ChatRequest(
        message="그중 토너", locale="ko", request_id=uuid4(), chat_context=saved.chat_context
    )
    restored = await load_session_scope(followup, "guest:fixture", repo, owner_access=access)

    assert restored.state.context.candidate_ids == ["p1", "p2"]
    assert restored.state.context.scope_ids == ["p1", "p2"]
    assert {item.product_id for item in restored.state.context.option_scope} == {"p1", "p2"}


def profile_read(**changes):
    return NativeProductRead(
        operation="recommend_profile",
        product_requirement={"kind": "cream"},
        recommendation_input={
            "goals": ["dryness"],
            "skinType": "dry",
            "irritationSignal": "caution",
        },
        **changes,
    )


def profile_evidence(product_id="shown", option_id="option-a"):
    return {
        "product_id": product_id,
        "option_id": option_id,
        "data_version": "fixture-v4",
        "reasons": [
            {
                "goal": "dryness",
                "sources": ["conversation"],
                "ingredientCodes": ["cosing:mfds:1", "cosing:mfds:2"],
                "evidenceLevel": "ingredient_presence",
                "evidenceSources": ["cosing_function"],
            }
        ],
    }


@pytest.mark.parametrize(
    "message,previous,unsupported,expected,blocked",
    [
        ("그중에서 3만 원 이하인 크림 두 개만 보여줘", True, [], 30000, False),
        ("그중 3만 원 이하", True, ["3만 원 이하"], 30000, False),
        ("그중 2만원 미만", True, [], 19999, False),
        ("그중 3만원 이하이고 지속력 좋아야 해", True, ["지속력"], 30000, True),
        ("3만 원 이하", False, [], None, True),
    ],
)
async def test_budget_normalized_without_discarding_unsupported_conditions(
    message, previous, unsupported, expected, blocked
):
    from app.schemas.supervisor import SearchPlan
    from app.services.chat_service import _normalize_previous_budget, _unsupported_g2_change

    plan = SearchPlan(intent="refine", scope="previous", unsupported_conditions=unsupported)
    _normalize_previous_budget(message, plan, has_previous=previous)
    assert plan.max_price_krw == expected
    assert _unsupported_g2_change(message, plan) is blocked


@pytest.mark.parametrize(
    ("message", "unsupported", "model_count", "can_limit", "expected", "remaining"),
    [
        ("그중 3만 원 이하인 크림 두 개만 보여줘", ["두 개만 보여줘"], None, True, 2, []),
        ("그중 2만원 이하 1개만 보여줘", [], 1, True, 1, []),
        ("그중 세 가지 추천해줘", [], 3, True, 3, []),
        ("그중 8개만 보여줘", [], 8, True, 8, []),
        (
            "그중 두 개만 보여줘 지속력 좋은 걸로",
            ["두 개만 보여줘", "지속력"],
            None,
            True,
            2,
            ["지속력"],
        ),
        ("그중 두 개만 보여줘", ["두 개만 보여줘"], None, False, None, ["두 개만 보여줘"]),
        ("그중 2만원 이하", [], 2, True, None, ["요청 상품 개수 확인 필요"]),
        ("그중 두 개만 보여주지 마", [], 2, True, None, ["요청 상품 개수 확인 필요"]),
        (
            "그중 두 개만 보여줘",
            ["두 개만 보여줘 지속력"],
            None,
            True,
            2,
            ["두 개만 보여줘 지속력"],
        ),
    ],
)
async def test_previous_product_count_is_grounded_without_dropping_other_conditions(
    message, unsupported, model_count, can_limit, expected, remaining
):
    from app.schemas.supervisor import SearchPlan
    from app.services.chat_service import _normalize_previous_product_count

    plan = SearchPlan(
        intent="refine",
        scope="previous",
        requested_count=model_count,
        unsupported_conditions=unsupported,
    )
    _normalize_previous_product_count(message, plan, can_limit=can_limit)
    assert plan.requested_count == expected
    assert plan.unsupported_conditions == remaining


async def test_rejected_followup_logs_model_and_normalized_conditions_without_extra_model_call(
    monkeypatch, caplog
):
    import logging

    from app.core.config import get_settings
    from app.services import beauty_consultation_service as beauty
    from app.services.chat_service import ChatService
    from tests.test_beauty_consultation import Catalog, PlanLlm

    settings = get_settings()
    monkeypatch.setattr(settings, "env", "local")
    monkeypatch.setattr(settings, "local_plan_diagnostics_enabled", True)
    monkeypatch.setattr(settings, "g1_supervisor_enabled", True)
    repo = Repository()
    _, first = await first_turn(repo)
    request = ChatRequest(
        message="그중에서 3만 원 이하인 크림 두 개만 보여줘",
        locale="ko",
        request_type="beauty_consultation",
        request_id=uuid4(),
        chat_context=first.chat_context,
    )
    llm = PlanLlm(intent="refine", scope="previous", unsupportedConditions=["3만 원 이하인 크림"])
    service = ChatService(None, llm, Catalog(), sessions=repo)
    with caplog.at_level(logging.INFO, logger=beauty.__name__):
        result = await service._answer_session(request, "guest:fixture")
    records = [r for r in caplog.records if r.msg == "local_plan_rejection_diagnostic"]
    assert len(records) == 1
    record = records[0]
    assert record.model_plan["unsupported_conditions"] == ["3만 원 이하인 크림"]
    assert record.before_normalization["max_price_krw"] is None
    assert record.after_normalization["max_price_krw"] == 30000
    assert record.after_normalization["unsupported_conditions"] == ["3만 원 이하인 크림"]
    assert request.message not in str(record.__dict__)
    assert "현재 확인하거나 적용할 수 없는 조건" in result.answer
    assert llm.calls == 1


async def test_budget_refines_only_previous_v4_options_without_new_ranking(monkeypatch):
    import time

    from app.core.config import get_settings
    from app.schemas.catalog import IngredientSelection
    from app.schemas.supervisor import SearchPlan
    from app.services import beauty_consultation_service as beauty
    from app.services.chat_service import _normalize_previous_budget

    monkeypatch.setattr(get_settings(), "g1_supervisor_enabled", True)
    request = ChatRequest(
        message="그중에서 3만 원 이하인 크림 두 개만 보여줘",
        locale="ko",
        request_type="beauty_consultation",
        request_id=uuid4(),
    )
    selected = IngredientSelection(product_id="shown", option_id="option-a")
    request.chat_context = BeautyContext(
        issued_at=int(time.time()),
        filters=BeautyFilters(category="skincare", option_search=True),
        candidate_ids=["shown"],
        scope_ids=["shown"],
        option_scope=[selected],
    )
    request._native_product_read = profile_read(recommendation_evidence=[profile_evidence()])
    request._product_requirement = request._native_product_read.product_requirement
    request._product_contract_required = True
    plan = SearchPlan(intent="refine", scope="previous", product_requirement={"operation": "keep"})
    _normalize_previous_budget(request.message, plan, has_previous=True)
    option_search = AsyncMock(return_value=response())
    new_ranking = AsyncMock(side_effect=AssertionError("must keep previous V4 candidates"))
    monkeypatch.setattr(beauty, "_option_search", option_search)
    monkeypatch.setattr(beauty, "_recommend_with_skin_type", new_ranking)
    result = await beauty.execute_beauty(request, plan, AsyncMock(), skincare=AsyncMock())
    assert option_search.await_count == 1, result.answer
    assert option_search.await_args.args[3].max_price_krw == 30000
    assert option_search.await_args.kwargs["candidate_scope"] == [selected]
    assert result._native_product_read.recommendation_evidence[0].product_id == "shown"
    new_ranking.assert_not_awaited()


async def test_v4_price_count_continues_previous_candidates_and_preserves_reason_evidence(
    monkeypatch,
):
    import time
    from types import SimpleNamespace

    from app.core.config import get_settings
    from app.services.chat_service import ChatService
    from tests.test_beauty_consultation import PlanLlm, counted_previous_options, product

    monkeypatch.setattr(get_settings(), "g1_supervisor_enabled", True)
    options, scope = counted_previous_options()
    repo = Repository()
    first_request = ChatRequest(message="recommend", locale="ko", request_id=uuid4())
    loaded = await load_session_scope(first_request, "guest:fixture", repo, owner_access=access)
    candidate_ids = ["e", "d", "a", "b", "c"]
    products = [
        product(pid, 15000, category="skincare").model_copy(update={"shades": []})
        for pid in candidate_ids
    ]
    first_response = ChatResponse(
        answer="initial recommendations",
        products=[
            {"id": p.id, "brand": p.brand, "name": p.name, "category": p.category} for p in products
        ],
        chat_context=BeautyContext(
            issued_at=int(time.time()),
            filters=BeautyFilters(category="skincare", option_search=True),
            candidate_ids=candidate_ids,
            scope_ids=candidate_ids,
            option_scope=scope,
        ),
    )
    first_response._native_product_read = profile_read(
        recommendation_evidence=[
            profile_evidence(item.product_id, item.option_id) for item in scope
        ]
    ).model_copy(update={"product_requirement": None})
    first = await store_session_reply(
        first_request,
        "guest:fixture",
        repo,
        loaded.state,
        loaded.ref,
        first_response,
        loaded.request_id,
        loaded.fingerprint,
        loaded.conversation_id,
        next_pending=None,
        renewed=True,
        owner_access=access,
    )
    catalog = AsyncMock()
    catalog.search_products.return_value = products
    catalog.search_options.return_value = options
    llm = PlanLlm(
        intent="refine",
        scope="previous",
        maxPriceKRW=30000,
        optionSearch=True,
        category="skincare",
        unsupportedConditions=["두 개만 보여줘"],
    )
    skincare = AsyncMock()
    service = ChatService(None, llm, catalog, sessions=repo, skincare=skincare)
    followup = ChatRequest(
        message="그중에서 3만 원 이하인 크림 두 개만 보여줘",
        locale="ko",
        request_type="beauty_consultation",
        request_id=uuid4(),
        chat_context=first.chat_context,
    )
    result = await service._answer_session(followup, "guest:fixture")
    assert [p.id for p in result.products] == ["a", "b"]
    assert result.chat_context.candidate_ids == ["a", "b"]
    assert [(item.product_id, item.option_id) for item in result.chat_context.option_scope] == [
        ("a", "a-1"),
        ("a", "a-2"),
        ("b", "b-1"),
    ]
    assert {
        (item.product_id, item.option_id)
        for item in repo.state.native_product_read.recommendation_evidence
    } == {("a", "a-1"), ("a", "a-2"), ("b", "b-1")}
    checked = catalog.search_options.await_args.args[0]
    assert checked.max_price_krw == 30000
    assert checked.option_scope == scope
    assert llm.calls == 1
    skincare.recommend.assert_not_awaited()

    catalog.get_product.side_effect = lambda pid: next((p for p in products if p.id == pid), None)
    catalog.get_product_option.side_effect = lambda pid, oid: SimpleNamespace(
        product_id=pid, option_id=oid, ar_shade_id=None
    )
    llm.plan = {"intent": "detail", "scope": "previous", "selection": "recommendation_reason"}
    why = ChatRequest(
        message="이 제품들을 보습 관리에 추천한 이유를 알려줘",
        locale="ko",
        request_type="beauty_consultation",
        request_id=uuid4(),
        chat_context=result.chat_context,
    )
    explanation = await service._answer_session(why, "guest:fixture")
    assert "- a:" in explanation.answer and "- b:" in explanation.answer
    assert "- c:" not in explanation.answer and "- d:" not in explanation.answer


async def test_v4_reason_is_server_owned_and_limited_to_displayed_option():
    repo = Repository()
    request = ChatRequest(message="fixture", request_id=uuid4())
    loaded = await load_session_scope(request, "guest:fixture", repo, owner_access=access)
    answer = response()
    answer.chat_context.candidate_ids = ["shown"]
    answer.chat_context.scope_ids = ["shown"]
    from app.schemas.catalog import IngredientSelection

    answer.chat_context.option_scope = [
        IngredientSelection(product_id="shown", option_id="option-a")
    ]
    answer._native_product_read = profile_read(
        recommendation_evidence=[profile_evidence(), profile_evidence("not-shown", "option-b")]
    )
    first = await store_session_reply(
        request,
        "guest:fixture",
        repo,
        loaded.state,
        loaded.ref,
        answer,
        loaded.request_id,
        loaded.fingerprint,
        None,
        next_pending=None,
        renewed=True,
        owner_access=access,
    )
    saved = repo.state.native_product_read.recommendation_evidence
    assert [(e.product_id, e.option_id) for e in saved] == [("shown", "option-a")]
    assert "recommendationEvidence" not in first.model_dump_json()
    followup = ChatRequest(
        message="why",
        locale="ko",
        request_type="beauty_consultation",
        request_id=uuid4(),
        chat_context=first.chat_context,
    )
    await load_session_scope(followup, "guest:fixture", repo, owner_access=access)
    assert followup._native_product_read.recommendation_evidence == saved


@pytest.mark.parametrize("case", ["valid", "missing", "wrong_option", "out_of_scope", "memory"])
async def test_v4_reason_revalidates_current_product_and_option(case):
    from types import SimpleNamespace

    from app.schemas.catalog import IngredientSelection
    from app.services.beauty_consultation_service import (
        skincare_reason_answer,
        validated_skincare_reason_rows,
    )

    native = profile_read(
        recommendation_evidence=[profile_evidence()], requires_memory=case == "memory"
    )
    context = BeautyContext(
        issued_at=0,
        filters=BeautyFilters(),
        candidate_ids=["shown"],
        option_scope=[
            IngredientSelection(
                product_id="shown", option_id="different" if case == "out_of_scope" else "option-a"
            )
        ],
    )

    async def read(method, *args):
        if method == "get_product":
            return (
                None
                if case == "missing"
                else SimpleNamespace(id="shown", name="cream", name_ko="크림")
            )
        return SimpleNamespace(
            product_id="shown",
            option_id="different" if case == "wrong_option" else "option-a",
            ar_shade_id=None,
        )

    rows = await validated_skincare_reason_rows(native, context, read)
    if case != "valid":
        assert rows == []
        return
    answer = skincare_reason_answer(rows, "ko")
    assert "크림" in answer and "보습" in answer and "성분 2개" in answer
    assert "보장하지" in answer


async def test_exact_recommendation_roundtrips_only_in_internal_session_json():
    repo = Repository()
    native = profile_read()
    _, first = await first_turn(repo, native)
    repo.state = ChatSessionState.model_validate_json(repo.state.model_dump_json())
    assert repo.state.native_product_read == native
    assert "nativeProductRead" not in first.model_dump_json()
    assert "nativeProductRead" not in str(repo.state.last_response)
    request = ChatRequest(
        message="change budget",
        request_type="beauty_consultation",
        locale="ko",
        request_id=uuid4(),
        chat_context=first.chat_context,
    )
    loaded = await load_session_scope(request, "guest:fixture", repo, owner_access=access)
    assert request._native_product_read == native and loaded.replayed is None
    assert request._native_product_read is not repo.state.native_product_read
    assert "NativeProductRead" not in str(ChatRequest.model_json_schema())
    assert "NativeProductRead" not in str(ChatResponse.model_json_schema())
    injected = ChatRequest.model_validate(
        {"message": "fixture", "nativeProductRead": native.model_dump()}
    )
    assert injected._native_product_read is None


async def test_old_session_without_recommendation_input_stays_readable_without_inference():
    repo = Repository()
    _, first = await first_turn(repo)
    raw = repo.state.model_dump(mode="json")
    assert "nativeProductRead" not in raw
    repo.state = ChatSessionState.model_validate(raw)
    request = ChatRequest(
        message="change budget",
        request_type="beauty_consultation",
        locale="ko",
        request_id=uuid4(),
        chat_context=first.chat_context,
    )
    await load_session_scope(request, "guest:fixture", repo, owner_access=access)
    assert request._native_product_read is None


async def test_native_recommendation_does_not_bypass_memory_revalidation():
    repo = Repository()
    _, first = await first_turn(repo, profile_read(requires_memory=True))
    request = ChatRequest(
        message="change budget",
        request_type="beauty_consultation",
        locale="ko",
        request_id=uuid4(),
        chat_context=first.chat_context,
    )
    with pytest.raises(ApiError) as caught:
        await load_session_scope(request, "guest:fixture", repo, owner_access=access)
    assert caught.value.code == "consultation_state_transition_required"
    assert request._native_product_read is None and len(repo.writes) == 1


@pytest.mark.parametrize("failure", ["no_candidates", "no_tool", "unsupported_requirement"])
async def test_required_native_recommendation_never_falls_back_to_generic_search(
    failure, monkeypatch
):
    from app.core.config import get_settings
    from app.schemas.skincare_recommendation import SkincareRecommendation
    from app.schemas.supervisor import SearchPlan
    from app.services.beauty_consultation_service import execute_beauty
    from tests.test_skincare_recommendation_tool import payload

    monkeypatch.setattr(get_settings(), "g1_supervisor_enabled", True)
    request = ChatRequest(message="change budget", locale="ko", request_type="beauty_consultation")
    request.chat_context = BeautyContext(
        issued_at=0,
        filters=BeautyFilters(category="skincare", option_search=True, query="크림"),
    )
    request._native_product_read = profile_read(
        unsupported_requirements=("extra quality",) if failure == "unsupported_requirement" else (),
    )
    request._product_requirement = request._native_product_read.product_requirement
    catalog, skincare = AsyncMock(), AsyncMock()
    skincare.recommend.return_value = SkincareRecommendation.model_validate(
        payload(("dryness",), matches=[])
    )
    with pytest.raises(ApiError) as caught:
        await execute_beauty(
            request,
            SearchPlan(intent="refine", maxPriceKRW=30000),
            catalog,
            skincare=None if failure == "no_tool" else skincare,
        )
    assert (
        caught.value.code
        == {
            "no_candidates": "recommendation_unavailable",
            "no_tool": "chatbot_unavailable",
            "unsupported_requirement": "consultation_state_transition_required",
        }[failure]
    )
    catalog.search_options.assert_not_awaited()
    catalog.search_products.assert_not_awaited()
    if failure == "no_candidates":
        assert (
            skincare.recommend.call_args.args[0]
            == request._native_product_read.recommendation_input
        )


async def test_profile_type_refinement_keeps_the_previous_option_scope(monkeypatch):
    import time

    from app.core.config import get_settings
    from app.schemas.catalog import IngredientSelection
    from app.services import beauty_consultation_service as beauty
    from app.services.chat_service import _unsupported_g2_change

    monkeypatch.setattr(get_settings(), "g1_supervisor_enabled", True)
    retained = IngredientSelection(product_id="shown", option_id="shown-option")
    request = ChatRequest(message="그중 토너 타입 제품은?", locale="ko")
    request.chat_context = BeautyContext(
        issued_at=int(time.time()),
        filters=BeautyFilters(category="skincare", option_search=True),
        candidate_ids=["shown"],
        option_scope=[retained, IngredientSelection(product_id="not-shown", option_id="other")],
    )
    request._native_product_read = profile_read().model_copy(update={"product_requirement": None})
    llm = AsyncMock(configured=True)
    llm.complete.return_value = (
        '{"intent":"refine","scope":"previous","product_requirement":'
        '{"operation":"set","kind":"toner","quote":"토너"}}'
    )
    plan = await beauty.interpret_beauty(request, llm)
    assert beauty.PRODUCT_REQUIREMENT_PROMPT in llm.complete.await_args.args[0][0]["content"]
    assert not _unsupported_g2_change(request.message, plan)
    recommend = AsyncMock(return_value=response())
    monkeypatch.setattr(beauty, "_recommend_with_skin_type", recommend)
    await beauty.execute_beauty(request, plan, AsyncMock(), skincare=AsyncMock())
    assert request._product_requirement.kind == "toner"
    assert recommend.await_args.kwargs["candidate_references"] == [retained]


async def test_skincare_option_followup_exposes_the_product_kind_field():
    request = ChatRequest(message="그중 토너 타입 제품은?", locale="ko")
    request.chat_context = BeautyContext(
        issued_at=1,
        filters=BeautyFilters(category="skincare", option_search=True),
        candidate_ids=["shown"],
    )
    from app.services import beauty_consultation_service as beauty

    llm = AsyncMock(configured=True)
    llm.complete.return_value = '{"intent":"refine","scope":"previous"}'
    await beauty.interpret_beauty(request, llm)
    assert beauty.PRODUCT_REQUIREMENT_PROMPT in llm.complete.await_args.args[0][0]["content"]


@pytest.mark.parametrize("request_type", ["chat", "beauty_consultation", "style_consultation"])
async def test_unified_product_reply_stores_native_context_independent_of_ui_hint(
    request_type,
    monkeypatch,
):
    from app.core.config import get_settings
    from app.services.unified_consultation_service import UnifiedConsultationService

    monkeypatch.setattr(get_settings(), "g1_supervisor_enabled", True)
    repo = Repository()
    service = UnifiedConsultationService(AsyncMock())
    request = ChatRequest(
        message="fixture", locale="ko", request_id=uuid4(), request_type=request_type
    )
    answer = response()
    monkeypatch.setattr(service, "_answer", AsyncMock(return_value=answer))
    result = await service.answer(request, "guest:fixture", sessions=repo, owner_access=access)
    assert result.session_status == "stored" and result.chat_context.session is not None
    assert len(repo.writes) == 1
    assert repo.state.context.filters == answer.chat_context.filters
    assert request.request_id is not None
    assert repo.state.last_request_id == request.request_id


async def test_unified_general_reply_does_not_create_a_product_session(monkeypatch):
    from app.services.unified_consultation_service import UnifiedConsultationService

    repo = Repository()
    service = UnifiedConsultationService(AsyncMock())
    monkeypatch.setattr(
        service,
        "_answer",
        AsyncMock(
            return_value=ChatResponse(answer="Ordinary explanation", products=[]),
        ),
    )
    result = await service.answer(
        ChatRequest(message="fixture"), "guest:fixture", sessions=repo, owner_access=access
    )
    assert result.chat_context is None and repo.writes == []


async def test_unified_native_store_failure_is_explicit_without_reexecuting(monkeypatch):
    from app.services.unified_consultation_service import UnifiedConsultationService

    repo = Repository()
    repo.commit = AsyncMock(side_effect=ApiError(503, "offline", "chat_session_unavailable"))
    service = UnifiedConsultationService(AsyncMock())
    execution = AsyncMock(return_value=response())
    monkeypatch.setattr(service, "_answer", execution)
    result = await service.answer(
        ChatRequest(message="fixture"), "guest:fixture", sessions=repo, owner_access=access
    )
    assert result.session_status == "unavailable" and result.chat_context.session is None
    assert execution.await_count == repo.commit.await_count == 1


async def test_loading_never_stores_or_calls_a_model_and_writer_commits_once():
    repo = Repository()
    request = ChatRequest(message="fixture", request_id=uuid4())
    loaded = await load_session_scope(request, "guest:fixture", repo, owner_access=access)
    assert loaded.state is None and loaded.replayed is None and repo.writes == []
    assert request.chat_context is None
    reply = await store_session_reply(
        request,
        "guest:fixture",
        repo,
        None,
        None,
        response(),
        loaded.request_id,
        loaded.fingerprint,
        None,
        next_pending=None,
        renewed=True,
        owner_access=access,
    )
    assert reply.session_status == "stored" and len(repo.writes) == 1
    assert repo.state.context.session is None
    assert repo.state.last_response["chatContext"][
        "session"
    ] == reply.chat_context.session.model_dump(mode="json", by_alias=True)


@pytest.mark.parametrize("owner", [None, "", "unscoped-owner"])
async def test_invalid_owner_is_rejected_before_any_read_or_store(owner):
    repo = Repository()
    request = ChatRequest(message="fixture")
    with pytest.raises(ApiError) as caught:
        await load_session_scope(request, owner, repo, owner_access=access)
    assert caught.value.code == "chat_session_owner_required"
    with pytest.raises(ApiError):
        await store_session_reply(
            request,
            owner,
            repo,
            None,
            None,
            response(),
            uuid4(),
            "fixture",
            None,
            next_pending=None,
            renewed=True,
            owner_access=access,
        )
    repo.check_new_request.assert_not_awaited()
    assert repo.writes == []


async def test_same_request_replays_saved_result_without_another_commit():
    repo = Repository()
    _, first = await first_turn(repo)
    request = ChatRequest(
        message="second turn",
        request_id=uuid4(),
        chat_context=first.chat_context,
        request_type="beauty_consultation",
        locale="ko",
    )
    loaded = await load_session_scope(request, "guest:fixture", repo, owner_access=access)
    await store_session_reply(
        request,
        "guest:fixture",
        repo,
        loaded.state,
        loaded.ref,
        response(),
        loaded.request_id,
        loaded.fingerprint,
        None,
        next_pending=None,
        renewed=False,
        owner_access=access,
    )
    replay = await load_session_scope(request, "guest:fixture", repo, owner_access=access)
    assert replay.replayed is not None and replay.replayed.answer == "Synthetic product read"
    assert len(repo.writes) == 2
    changed = request.model_copy(update={"message": "different content"})
    with pytest.raises(ApiError) as caught:
        await load_session_scope(changed, "guest:fixture", repo, owner_access=access)
    assert caught.value.code == "chat_request_conflict" and len(repo.writes) == 2


async def test_changed_result_set_does_not_load_as_a_fresh_read():
    repo = Repository()
    _, first = await first_turn(repo)
    context = first.chat_context.model_copy(deep=True)
    context.session.result_set_id = uuid4()
    request = ChatRequest(
        message="new turn",
        request_id=uuid4(),
        chat_context=context,
        request_type="beauty_consultation",
        locale="ko",
    )
    with pytest.raises(ApiError) as caught:
        await load_session_scope(request, "guest:fixture", repo, owner_access=access)
    assert caught.value.code == "chat_session_conflict" and len(repo.writes) == 1
