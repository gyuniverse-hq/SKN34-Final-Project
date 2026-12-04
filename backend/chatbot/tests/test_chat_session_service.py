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
