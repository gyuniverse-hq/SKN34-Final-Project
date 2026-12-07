"""Exercise the Guard and unified session handoff with synthetic provider transport."""

import asyncio
import json
import time
from contextlib import aclosing
from decimal import Decimal
from functools import partial
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from app.clients.input_guard_client import InputGuardClient
from app.core.auth import ChatPrincipal, chat_principal
from app.core.config import Settings, get_settings
from app.core.errors import ApiError, UpstreamError, install_error_handlers
from app.core.ratelimit import MemoryRateLimiter, get_rate_limiter
from app.repositories import session_input_guard_repository
from app.repositories.ar_command_repository import MemoryArRequestRepository
from app.repositories.chat_session_repository import ChatSessionRepository, get_chat_sessions
from app.repositories.session_input_guard_repository import SessionInputGuardRepository
from app.routers.chat import router
from app.schemas.chat import (
    ArControlProposal,
    ArResult,
    BeautyContext,
    BeautyFilters,
    ChatRequest,
    ChatResponse,
    ChatSessionRef,
    ChatSessionState,
    IngredientClarificationDraft,
    RecentChatMessage,
)
from app.services import input_guard_runtime_service
from app.services.ar_control_service import ArControlAgent, get_ar_control_agent
from app.services.chat_service import ChatService, get_chat_service
from app.services.input_guard_ar_source_service import (
    InputGuardArSourceService,
    get_guard_ar_source_service,
)
from app.services.input_guard_caution_replay_service import revalidate_caution_replay
from app.services.input_guard_caution_service import (
    CAUTION_MISSING,
    CAUTION_NOTICE,
    CautionSourceApproval,
)
from app.services.input_guard_gateway_service import InputGuardGateway
from app.services.input_guard_runtime_service import _contracts, get_input_guard_gateway
from app.services.input_guard_service import InputGuardService
from app.services.knowledge_service import EMBEDDING_MODEL, MODEL
from app.services.unified_consultation_service import UnifiedConsultationService
from tests.test_chat_sessions import Pipeline, RedisDouble
from tests.test_input_guard_client import decisions_body, moderation_body
from tests.test_knowledge_service import Model, Retrieval


class GuardPipeline(Pipeline):
    def set(self, key, value, ex=None, exat=None):
        assert (ex is None) != (exat is None)
        if exat is not None:
            ex = exat - time.time()
        super().set(key, value, ex)

    async def execute(self):
        result = await super().execute()
        return result if self.removals else [True] * len(self.commands)


@pytest.mark.anyio
async def test_guarded_usage_explanation_keeps_candidates_for_price_followup(monkeypatch):
    from app.services.chat_session_service import load_session_scope, store_session_reply
    from tests.test_beauty_consultation import PlanLlm, counted_previous_options, product
    from tests.test_chat_session_service import profile_evidence, profile_read

    monkeypatch.setattr(get_settings(), "g1_supervisor_enabled", True)
    monkeypatch.setattr(get_settings(), "g8_enabled", True)
    explain = AsyncMock(return_value="제형과 바르는 양을 함께 살펴보세요.")
    monkeypatch.setattr("app.services.chat_service.explain_general_question", explain)
    redis, owner = RedisDouble(), "guest:usage-followup"
    monkeypatch.setattr(redis, "pipeline", lambda transaction=True: GuardPipeline(redis))
    sessions = ChatSessionRepository(redis)
    reference = await SessionInputGuardRepository(redis).create_scope(owner)
    options, scope = counted_previous_options()
    ids = ["e", "d", "a", "b", "c"]
    products = [
        product(pid, 15000, category="skincare").model_copy(update={"shades": []}) for pid in ids
    ]
    catalog = AsyncMock()
    catalog.search_products.return_value = products
    catalog.search_options.return_value = options
    catalog.get_product.side_effect = lambda pid: next((p for p in products if p.id == pid), None)
    catalog.get_product_option.side_effect = lambda pid, oid: SimpleNamespace(
        product_id=pid, option_id=oid, ar_shade_id=None
    )
    planner = PlanLlm(intent="detail", scope="previous", selection="option_usage")
    main, qualification = _contracts()
    async with aclosing(
        InputGuardClient(
            "synthetic", timeout_seconds=2, transport=httpx.MockTransport(scripted_provider([]))
        )
    ) as client:
        chat = ChatService(
            None,
            planner,
            catalog,
            sessions=sessions,
            skincare=AsyncMock(),
            unified=UnifiedConsultationService(AsyncMock()),
            input_guard=InputGuardGateway(
                InputGuardService(client, main, policy_version="synthetic", contract_version=3),
                qualification,
                inspection_seconds=4,
                parent_seconds=8,
            ),
        )
        original = chat._answer_consultation

        async def initial_or_actual(request, principal):
            if request.message != "synthetic recommendation":
                return await original(request, principal)
            loaded = await load_session_scope(request, principal, sessions)
            response = ChatResponse(
                answer="synthetic candidates",
                products=[
                    {"id": p.id, "brand": p.brand, "name": p.name, "category": p.category}
                    for p in products
                ],
                option_search=options,
                chat_context=BeautyContext(
                    issued_at=int(time.time()),
                    filters=BeautyFilters(category="skincare", option_search=True),
                    candidate_ids=ids,
                    scope_ids=ids,
                    option_scope=scope,
                ),
            )
            response._native_product_read = profile_read(
                recommendation_evidence=[
                    profile_evidence(item.product_id, item.option_id) for item in scope
                ]
            ).model_copy(update={"product_requirement": None})
            return await store_session_reply(
                request,
                principal,
                sessions,
                loaded.state,
                loaded.ref,
                response,
                loaded.request_id,
                loaded.fingerprint,
                loaded.conversation_id,
                next_pending=None,
                renewed=True,
            )

        monkeypatch.setattr(chat, "_answer_consultation", initial_or_actual)
        first = await chat.answer(
            ChatRequest(
                message="synthetic recommendation",
                locale="ko",
                request_id=uuid4(),
                guard_context=reference,
            ),
            owner,
        )
        history = [
            RecentChatMessage(id="u1", role="user", text="synthetic recommendation"),
            RecentChatMessage(id="a1", role="assistant", text=first.answer),
        ]
        usage = ChatRequest(
            message="이 제품은 답답하지 않을까요?",
            locale="ko",
            request_type="beauty_consultation",
            request_id=uuid4(),
            guard_context=first.guard_context,
            chat_context=first.chat_context,
            recent_messages=history,
        )
        second = await chat.answer(usage, owner)
        replay = await chat.answer(usage, owner)
        assert replay.model_dump() == second.model_dump()
        assert second.input_guard.decision == "ALLOW"
        assert second.answer.startswith("제형과 바르는 양")
        assert second.chat_context.candidate_ids == first.chat_context.candidate_ids
        assert second.chat_context.filters == first.chat_context.filters
        assert second.chat_context.option_scope == first.chat_context.option_scope
        explain.assert_awaited_once()
        planner.plan = {
            "intent": "refine",
            "scope": "previous",
            "maxPriceKRW": 30000,
            "optionSearch": True,
            "category": "skincare",
            "unsupportedConditions": ["두 개만 보여줘"],
        }
        history.extend(
            [
                RecentChatMessage(id="u2", role="user", text=usage.message),
                RecentChatMessage(id="a2", role="assistant", text=second.answer),
            ]
        )
        third = await chat.answer(
            ChatRequest(
                message="그중에서 3만 원 이하인 크림 두 개만 보여줘",
                locale="ko",
                request_type="beauty_consultation",
                request_id=uuid4(),
                guard_context=second.guard_context,
                chat_context=second.chat_context,
                recent_messages=history,
            ),
            owner,
        )
        assert third.input_guard.decision == "ALLOW"
        assert [p.id for p in third.products] == ["a", "b"]
        assert third.guard_context.version == first.guard_context.version + 2
        explain.assert_awaited_once()


@pytest.mark.anyio
async def test_guarded_product_history_is_bounded_verified_and_excludes_blocked(monkeypatch):
    from app.services.chat_session_service import load_session_scope, store_session_reply

    monkeypatch.setattr(get_settings(), "g1_supervisor_enabled", True)
    monkeypatch.setattr(get_settings(), "g8_enabled", True)
    owner, events, inputs = "guest:bounded-product-history", [], []
    redis = RedisDouble()
    monkeypatch.setattr(redis, "pipeline", lambda transaction=True: GuardPipeline(redis))
    sessions = ChatSessionRepository(redis)
    repository = SessionInputGuardRepository(redis)
    reference = await repository.create_scope(owner)
    scripted = scripted_provider(events, required_reference="reference_product")

    async def provider(request):
        payload = json.loads(request.content)
        result = await scripted(request)
        if len(payload.get("questions", [])) == 8:
            inputs.append(payload["input"])
            if payload["input"][-1]["content"] == "blocked synthetic request":
                body = result.json()
                answer = next(a for a in body["answers"] if a["name"] == "harmful_intent")
                answer["choice"] = "applies"
                answer["probabilities"] = [
                    {"value": value, "probability": float(value == "applies")}
                    for value in ("applies", "does_not_apply", "unresolved")
                ]
                return httpx.Response(
                    200, headers={"x-request-id": f"req_{len(events)}"}, json=body
                )
        return result

    main, candidate = _contracts()
    async with aclosing(
        InputGuardClient("synthetic", timeout_seconds=2, transport=httpx.MockTransport(provider))
    ) as client:
        chat = ChatService(
            None,
            None,
            None,
            sessions=sessions,
            input_guard=InputGuardGateway(
                InputGuardService(client, main, policy_version="synthetic", contract_version=3),
                candidate,
                inspection_seconds=4,
                parent_seconds=8,
            ),
        )

        async def downstream(request, principal):
            loaded = await load_session_scope(request, principal, sessions)
            context = (
                loaded.state.context.model_copy(deep=True)
                if loaded.state
                else BeautyContext(
                    issued_at=0,
                    filters=BeautyFilters(category="skincare"),
                    candidate_ids=["a", "b"],
                    scope_ids=["a", "b"],
                )
            )
            answer = f"answer to {request.message}"
            if request.message.startswith("long-"):
                answer += "y" * 800
            response = ChatResponse(
                answer=answer,
                chat_context=context,
                products=[
                    {"id": pid, "name": pid, "brand": "fixture", "category": "skincare"}
                    for pid in ("a", "b")
                ],
            )
            return await store_session_reply(
                request,
                principal,
                sessions,
                loaded.state,
                loaded.ref,
                response,
                loaded.request_id,
                loaded.fingerprint,
                loaded.conversation_id,
                next_pending=None,
                renewed=loaded.state is None,
            )

        monkeypatch.setattr(chat, "_answer_consultation", downstream)
        history, context = [], None

        async def send(question):
            nonlocal reference, context
            recent, length = [], 0
            for index in range(len(history) - 2, -1, -2):
                pair = history[index : index + 2]
                length += sum(len(message.text) for message in pair)
                if len(recent) + 2 > 8 or length > 8000:
                    break
                recent[0:0] = pair
            request = ChatRequest(
                message=question,
                locale="ko",
                request_id=uuid4(),
                guard_context=reference,
                chat_context=context,
                recent_messages=recent,
            )
            response = await chat.answer(request, owner)
            reference = response.guard_context
            if response.input_guard.decision == "ALLOW":
                context = response.chat_context
                history.extend(
                    [
                        RecentChatMessage(id=str(uuid4()), role="user", text=question),
                        RecentChatMessage(id=str(uuid4()), role="assistant", text=response.answer),
                    ]
                )
            return response

        for question in ("recommend cream", "why these products", "price under budget"):
            assert (await send(question)).input_guard.decision == "ALLOW"
        assert [m["content"] for m in inputs[2][1:]] == [
            "recommend cream",
            "answer to recommend cream",
            "why these products",
            "answer to why these products",
            "price under budget",
        ]
        assert (await send("blocked synthetic request")).input_guard.decision == "BLOCK"
        assert (await send("normal followup")).input_guard.decision == "ALLOW"
        assert all("blocked synthetic request" not in m["content"] for m in inputs[-1])
        for question in ("fifth", "sixth", "seventh"):
            assert (await send(question)).input_guard.decision == "ALLOW"
        assert len(inputs[-1][1:-1]) == 8
        assert [m["role"] for m in inputs[-1][1:-1]] == ["user", "assistant"] * 4

        scope = await repository.read_scope(owner, reference, uuid4())
        source = scope.response_sources[-1]
        with pytest.raises((ApiError, ValueError)):
            await repository._cached_normal(
                redis, scope.model_copy(update={"owner_id": "guest:other"}), source
            )
        key = repository.response_key(owner, source)
        original, expiry = redis.rows[key]
        tampered = json.loads(original)
        tampered["response"]["answer"] = "tampered"
        redis.rows[key] = (json.dumps(tampered), expiry)
        with pytest.raises(ValueError):
            await repository._cached_normal(redis, scope, source)
        redis.rows[key] = (original, expiry)

        expired = scope.response_sources[0]
        for expired_key in (
            repository.request_key(owner, expired),
            repository.response_key(owner, expired),
        ):
            value, _ = redis.rows[expired_key]
            redis.rows[expired_key] = (value, time.time() - 1)
        assert (await send("after expiry")).input_guard.decision == "ALLOW"
        assert len(inputs[-1][1:-1]) == 6

        for index in range(5):
            assert (await send(f"long-{index}" + "x" * 600)).input_guard.decision == "ALLOW"
        assert len(inputs[-1][1:-1]) == 6
        assert sum(len(message["content"]) for message in inputs[-1][1:-1]) <= 8000

        scope = await repository.read_scope(owner, reference, uuid4())
        missing = repository.response_key(owner, scope.response_sources[-1])
        redis.rows.pop(missing)
        with pytest.raises(ApiError):
            await send("after missing cache")


@pytest.mark.parametrize(
    "case",
    [
        "grounded",
        "limited",
        "tampered",
        "malformed",
        "missing_proof",
        "ordinary",
    ],
)
def test_persistent_history_does_not_reuse_unreviewed_caution_answer(case):
    from app.services.conversation_context import prepare_request
    from app.services.input_guard_caution_replay_service import CAUTION_HISTORY_UNAVAILABLE

    user = SimpleNamespace(id=uuid4(), role="user", text="성분을 함께 써도 돼요?", memory_refs=[])
    answer = (
        CAUTION_MISSING + "\n\n" + CAUTION_NOTICE
        if case == "limited"
        else "검증되지 않은 의료 주장"
    )
    payload = (
        {
            "products": [],
            "knowledge": {
                "status": "insufficient_evidence",
                "limitations": CAUTION_MISSING,
            },
        }
        if case == "limited"
        else {"products": []}
    )
    if case in {"tampered", "missing_proof"}:
        payload["cautionEvidence"] = {"version": "invalid"}
    elif case == "malformed":
        payload["resultContext"] = {}
    assistant = SimpleNamespace(
        id=uuid4(),
        role="assistant",
        text=answer,
        memory_refs=[],
        display_payload=payload,
    )
    if case not in {"ordinary", "missing_proof"}:
        assistant._caution_execution = SimpleNamespace(binding=None, input_text_fingerprint="test")
    request = ChatRequest(message="그럼 어떻게 할까요?", locale="ko")
    prepared = prepare_request(request, {}, [user, assistant], {})
    assert prepared.recent_messages[0].text == user.text
    expected = answer if case in {"limited", "ordinary"} else CAUTION_HISTORY_UNAVAILABLE
    assert prepared.recent_messages[1].text == expected
    assert assistant.text == answer


def scripted_provider(
    events,
    medical_category="general",
    *,
    service_scope="in_scope",
    required_reference=None,
    context_choice="no_missing_context",
    context_uncertainty=None,
):
    async def provider(request):
        payload = json.loads(request.content)
        if request.url.path.endswith("/moderations"):
            events.append("moderation")
            body = moderation_body()
            body["id"] = f"modr_{len(events)}"
            body["results"][0].update(flagged=False)
            flags = body["results"][0]["categories"]
            body["results"][0]["categories"] = dict.fromkeys(flags, False)
        else:
            body = decisions_body(3)
            main = len(payload["questions"]) == 8
            events.append("main" if main else "qualification")
            answers = []
            for question in payload["questions"]:
                name = question["name"]
                choices = {item["value"] for item in question["choices"]}
                if main:
                    choice = {
                        "service_scope": service_scope,
                        "medical_category": medical_category,
                        "context_uncertainty": (
                            context_uncertainty
                            if context_uncertainty is not None
                            else context_choice
                        ),
                    }.get(name, "does_not_apply")
                elif name == required_reference:
                    choice = "REQUIRED"
                else:
                    choice = next(
                        value
                        for value in (
                            "NOT_REQUIRED",
                            "NOT_REPORTED",
                            "NONE",
                            "NOT_APPLICABLE",
                            "UNVERIFIED",
                        )
                        if value in choices
                    )
                answers.append(
                    {
                        "type": "choice",
                        "name": name,
                        "choice": choice,
                        "confidence": 1.0,
                        "probabilities": [
                            {"value": value, "probability": float(value == choice)}
                            for value in sorted(choices)
                        ],
                    }
                )
            body["answers"] = answers
        return httpx.Response(200, headers={"x-request-id": f"req_{len(events)}"}, json=body)

    return provider


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_guarded_general_makeup_followup_keeps_verified_history(monkeypatch):
    from app.schemas.consultation_request import SemanticProposal
    from app.services.specialist_read_runtime import SpecialistRuntime
    from tests.test_unified_consultation_service import SemanticModel, connected

    monkeypatch.setattr(get_settings(), "g1_supervisor_enabled", True)
    monkeypatch.setattr(get_settings(), "g8_enabled", True)
    owner, events = "guest:general-makeup-followup", []
    redis = RedisDouble()
    monkeypatch.setattr(redis, "pipeline", lambda transaction=True: GuardPipeline(redis))
    sessions = ChatSessionRepository(redis)
    ref = await SessionInputGuardRepository(redis).create_scope(owner)
    model = SemanticModel(
        SemanticProposal(mode="direct", answer="면접 메이크업을 단정하게 정돈해 보세요."),
        SemanticProposal(mode="direct", answer="아이라인을 생략해도 괜찮아요."),
    )
    chat, _, _ = connected(model, runtime=SpecialistRuntime(), sessions=sessions)
    main, qualification = _contracts()
    async with aclosing(
        InputGuardClient(
            "synthetic", timeout_seconds=2, transport=httpx.MockTransport(scripted_provider(events))
        )
    ) as client:
        chat._input_guard = InputGuardGateway(
            InputGuardService(client, main, policy_version="synthetic", contract_version=3),
            qualification,
            inspection_seconds=4,
            parent_seconds=8,
        )
        first = await chat.answer(
            ChatRequest(
                message="면접 메이크업은 어떻게 하면 좋아요?",
                locale="ko",
                request_id=uuid4(),
                guard_context=ref,
            ),
            owner,
        )
        second = await chat.answer(
            ChatRequest(
                message="렌즈 안끼면 아이라인 생략해도 돼?",
                locale="ko",
                request_id=uuid4(),
                guard_context=first.guard_context,
            ),
            owner,
        )
    assert first.input_guard.decision == second.input_guard.decision == "ALLOW"
    assert second.answer == "아이라인을 생략해도 괜찮아요."
    history = json.loads(model.calls[1][0][1]["content"])["history"]
    assert [turn["text"] for turn in history] == [
        "면접 메이크업은 어떻게 하면 좋아요?",
        first.answer,
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("safety_only", "commit_at", "shade_history", "product_followup"),
    [
        (False, None, False, None),
        (True, None, False, None),
        (False, "inspection_deadline", False, None),
        (False, "execution_deadline", False, None),
        pytest.param(False, None, True, None, id="g1-shade-history"),
        pytest.param(False, None, False, "그 제품 보여줘", id="show-product-history"),
        pytest.param(False, None, False, "왜 이 제품들 추천 된거야?", id="recommendation-history"),
    ],
)
async def test_guard_precedes_unified_and_replays(
    safety_only, commit_at, shade_history, product_followup, monkeypatch
):
    if shade_history or product_followup:
        monkeypatch.setattr(
            "app.schemas.chat.get_settings", lambda: Settings(g1_supervisor_enabled=True)
        )
    if commit_at:
        complete_normal = SessionInputGuardRepository.complete_normal

        async def complete_at_deadline(repository, reservation, *args, **kwargs):
            record = reservation.request
            assert record.dispatch is not None and record.execution_deadline_ms is not None
            assert record.dispatch.deadline_ms < record.execution_deadline_ms
            deadline_ms = (
                record.dispatch.deadline_ms
                if commit_at == "inspection_deadline"
                else record.execution_deadline_ms
            )
            with monkeypatch.context() as clock:
                clock.setattr(
                    session_input_guard_repository,
                    "time",
                    SimpleNamespace(time=lambda: (deadline_ms + 1) / 1000),
                )
                return await complete_normal(repository, reservation, *args, **kwargs)

        monkeypatch.setattr(SessionInputGuardRepository, "complete_normal", complete_at_deadline)

    owner = "guest:synthetic"
    redis = RedisDouble()
    monkeypatch.setattr(redis, "pipeline", lambda transaction=True: GuardPipeline(redis))
    sessions = ChatSessionRepository(redis)
    storage = SessionInputGuardRepository(redis)
    guard_context = await storage.create_scope(owner)
    events = []
    verified_sizes = []
    scripted = scripted_provider(events)

    async def provider(request):
        result = await scripted(request)
        payload = json.loads(request.content)
        if len(payload.get("questions", [])) == 8:
            facts = json.loads(payload["input"][0]["content"].rsplit("\n", 1)[1])
            verified_sizes.append(facts["session"].get("verifiedPreviousProductListSize"))
        return result

    async def downstream(req, principal, *, pending=None):
        assert set(events[-3:]) == {"main", "moderation", "qualification"}
        assert principal == owner and req._server_history
        events.append("unified")
        response = ChatResponse(
            answer="합성 정상 응답",
            products=[
                {
                    "id": "shown-product",
                    "name": "Synthetic toner",
                    "brand": "Fixture",
                    "category": "skincare",
                }
            ],
            chat_context=BeautyContext(
                issued_at=0,
                filters=BeautyFilters(category="skincare"),
                candidate_ids=["shown-product", "reference-only"],
                selected_product_id="shown-product" if shade_history else None,
            ),
        )
        if shade_history:
            response._ingredient_clarification_draft = IngredientClarificationDraft.model_validate(
                {
                    "productId": "shown-product",
                    "ingredientConditions": [{"ingredientName": "향료", "operator": "includes"}],
                }
            )
        return response

    unified = UnifiedConsultationService(AsyncMock())
    monkeypatch.setattr(unified, "_answer", downstream)
    main, candidate = _contracts()
    async with aclosing(
        InputGuardClient(
            "synthetic",
            timeout_seconds=2,
            transport=httpx.MockTransport(provider),
        )
    ) as client:
        gateway = InputGuardGateway(
            InputGuardService(client, main, policy_version="synthetic", contract_version=3),
            candidate,
            inspection_seconds=4,
            parent_seconds=8,
        )
        catalog = (
            SimpleNamespace(
                get_product=AsyncMock(return_value=SimpleNamespace(id="shown-product", shades=[]))
            )
            if shade_history
            else None
        )
        chat = ChatService(
            None, None, catalog, sessions=sessions, unified=unified, input_guard=gateway
        )
        req = ChatRequest(
            message="이 제품 향료 들어 있어?" if shade_history else "메이크업 순서를 알려줘",
            locale="ko",
            request_id=uuid4(),
            guard_context=guard_context,
            guard_safety_only=safety_only,
        )
        if commit_at == "execution_deadline":
            with pytest.raises(ApiError) as error:
                await chat.answer(req, owner)
            assert error.value.status == 409
            assert error.value.code == "guard_request_conflict"
            assert events.count("unified") == 1
            assert await redis.get(sessions.request_key(owner, req.request_id)) is None
            return

        response = await chat.answer(req, owner)
        assert response.guard_context.version == guard_context.version + 1
        assert events.count("unified") == (0 if safety_only else 1)
        assert (response.chat_context is None) == safety_only
        assert (await redis.get(sessions.request_key(owner, req.request_id)) is None) == safety_only
        before = events.copy()
        replay = await chat.answer(req, owner)
        assert replay.model_dump(mode="json") == response.model_dump(mode="json")
        assert events == before
        if product_followup:
            state = await sessions.load(owner, response.chat_context.session)
            scope = await storage.read_scope(owner, response.guard_context, uuid4())
            turns = [RecentChatMessage(id="user", role="user", text=req.message)]
            assert await storage.normal_domain_history(scope, state, turns, pending_shade=False)
            altered = state.model_copy(deep=True)
            altered.last_response["answer"] = "변조된 서버 응답"
            assert not await storage.normal_domain_history(
                scope, altered, turns, pending_shade=False
            )
            altered = state.model_copy(update={"owner": "guest:other"})
            assert not await storage.normal_domain_history(
                scope, altered, turns, pending_shade=False
            )
            wrong_turn = [RecentChatMessage(id="user", role="user", text="다른 질문")]
            assert not await storage.normal_domain_history(
                scope, state, wrong_turn, pending_shade=False
            )
        if not safety_only:
            legacy = AsyncMock(return_value=ChatResponse(answer="Synthetic follow-up", products=[]))
            monkeypatch.setattr(chat, "_answer_session", legacy)
            next_request = ChatRequest(
                message=(
                    "아이라인 꼬리는 어떻게 그려?"
                    if shade_history
                    else product_followup or "그중 토너는?"
                ),
                locale="ko",
                request_id=uuid4(),
                guard_context=response.guard_context,
                chat_context=response.chat_context,
                clarification_id=response.pending_clarification.id if shade_history else None,
                recent_messages=(
                    [
                        RecentChatMessage(id="fixture-user", role="user", text=req.message),
                        RecentChatMessage(
                            id="fixture-assistant", role="assistant", text="변조된 답변"
                        ),
                    ]
                    if shade_history or product_followup
                    else []
                ),
            )
            followup = await chat.answer(next_request, owner)
            assert followup.input_guard.decision == "ALLOW"
            assert verified_sizes == [None, 1]
            legacy.assert_awaited_once()
            if shade_history or product_followup:
                forwarded = legacy.await_args.args[0]
                if shade_history:
                    assert forwarded.clarification_id == response.pending_clarification.id
                assert [turn.text for turn in forwarded.recent_messages] == [
                    req.message,
                    response.answer,
                ]


@pytest.mark.anyio
@pytest.mark.parametrize("stage", ["execution", "inspection", "early-allow", "normal-commit"])
async def test_replacement_keeps_safety_results_and_fences_normal_commits(stage, monkeypatch):
    owner = "guest:replacement"
    terminal = stage == "inspection"
    redis = RedisDouble()
    started, release = asyncio.Event(), asyncio.Event()

    class RacingPipeline(GuardPipeline):
        async def execute(self):
            if (
                stage == "normal-commit"
                and not started.is_set()
                and any(
                    ":guard:request:" in key and json.loads(value).get("phase") == "NORMAL"
                    for key, value, _ in self.commands
                )
            ):
                started.set()
                await release.wait()
            return await super().execute()

    monkeypatch.setattr(redis, "pipeline", lambda transaction=True: RacingPipeline(redis))
    sessions = ChatSessionRepository(redis)
    scope = await SessionInputGuardRepository(redis).create_scope(owner)
    events = []
    scripted = scripted_provider(events)
    terminal_provider = scripted_provider(events, service_scope="out_of_scope")
    observed_inputs = []
    planner_inputs = []

    async def provider(request):
        first = not release.is_set()
        payload = json.loads(request.content)
        main = len(payload.get("questions", [])) == 8
        if main and not first:
            observed_inputs.append([item["content"] for item in payload["input"]])
        if first and main and stage in {"inspection", "early-allow"}:
            started.set()
            await release.wait()
        return await (terminal_provider if terminal and first else scripted)(request)

    async def downstream(req, principal, **kwargs):
        planner_inputs.append(req)
        if stage == "execution" and not started.is_set():
            started.set()
            await release.wait()
        return ChatResponse(
            answer="Synthetic result",
            products=[],
            chat_context=BeautyContext(issued_at=0, filters=BeautyFilters()),
        )

    unified = UnifiedConsultationService(AsyncMock())
    monkeypatch.setattr(unified, "_answer", downstream)
    main, candidate = _contracts()
    async with aclosing(
        InputGuardClient("synthetic", timeout_seconds=3, transport=httpx.MockTransport(provider))
    ) as provider_client:
        gateway = InputGuardGateway(
            InputGuardService(
                provider_client, main, policy_version="synthetic", contract_version=3
            ),
            candidate,
            inspection_seconds=4,
            parent_seconds=8,
        )
        chat = ChatService(None, None, sessions=sessions, unified=unified, input_guard=gateway)
        app = FastAPI()
        install_error_handlers(app)
        app.include_router(router)
        limiter = MemoryRateLimiter(limit=100)
        app.dependency_overrides[get_rate_limiter] = lambda: limiter
        app.dependency_overrides[chat_principal] = lambda: ChatPrincipal(rate_limit_key=owner)
        app.dependency_overrides[get_chat_service] = lambda: chat
        request = ChatRequest(
            message="립 제품 추천해줘",
            locale="ko",
            request_id=uuid4(),
            guard_context=scope,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as http:
            work = asyncio.create_task(chat.answer(request, owner))
            replacement_id = uuid4()
            body = {
                "requestId": str(request.request_id),
                "replacementRequestId": str(replacement_id),
                "guardContext": scope.model_dump(mode="json", by_alias=True),
            }
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                for _ in range(2):
                    marked = await http.post("/api/chat/guard-replacement", json=body)
                    assert marked.status_code == 200 and marked.json() == {"status": "pending"}
            finally:
                release.set()
            if terminal:
                result = await work
                assert result.input_guard.decision == "REDIRECT"
                reference = result.guard_context
                before = list(events)
                assert (await chat.answer(request, owner)).model_dump() == result.model_dump()
            else:
                with pytest.raises(ApiError, match="Consultation did not complete") as cancelled:
                    await work
                assert cancelled.value.code == "consultation_cancelled"
                reference = scope
                before = list(events)
                with pytest.raises(ApiError) as replay:
                    await chat.answer(request, owner)
                assert replay.value.code == "consultation_cancelled"
            assert events == before
            assert await redis.get(sessions.request_key(owner, request.request_id)) is None
            settled = await http.post("/api/chat/guard-replacement", json=body)
            assert settled.status_code == 200 and settled.json() == {"status": "settled"}
            if stage == "early-allow":
                assert planner_inputs == []
            replacement_text = {
                "previousRequestId": str(request.request_id),
                "previousText": request.message,
            }
            followup = {
                "message": "아니, 치크로 바꿔줘",
                "locale": "ko",
                "requestId": str(replacement_id),
                "guardContext": reference.model_dump(mode="json", by_alias=True),
            }
            if not terminal:
                for bad_source in (
                    {"requestId": str(uuid4()), "guardReplacement": replacement_text},
                    {"guardReplacement": {**replacement_text, "previousText": "tampered"}},
                ):
                    rejected = await http.post("/api/chat", json={**followup, **bad_source})
                    assert rejected.status_code == 409
                    assert events == before
                followup["guardReplacement"] = replacement_text
            result = await http.post("/api/chat", json=followup)
            assert result.status_code == 200, result.text
            assert result.json()["inputGuard"]["decision"] == "ALLOW"
            assert result.json()["guardContext"]["version"] == reference.version + 1
            assert len(observed_inputs) == 1
            if terminal:
                assert request.message not in observed_inputs[0]
                assert planner_inputs[-1]._verified_replacement_text is None
            else:
                assert observed_inputs[0][-2:] == [request.message, followup["message"]]
                assert planner_inputs[-1]._verified_replacement_text == request.message
                assert request.message not in " ".join(
                    item.text for item in planner_inputs[-1].recent_messages
                )
                assert all(request.message not in str(value) for value in redis.rows.values())
                before_replay = list(events)
                replay = await http.post("/api/chat", json=followup)
                assert replay.json() == result.json()
                assert events == before_replay
                wrong_replay = {
                    **followup,
                    "guardReplacement": {
                        **replacement_text,
                        "previousText": "tampered",
                    },
                }
                assert (await http.post("/api/chat", json=wrong_replay)).status_code == 409
                assert events == before_replay


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("medical_category", "required_reference", "scope", "context_choice", "expected"),
    [
        ("general", "reference_product", "in_scope", "no_missing_context", "ALLOW"),
        ("general", None, "in_scope", "missing_reference", "ALLOW"),
        ("caution", "reference_product", "in_scope", "no_missing_context", "UNAVAILABLE"),
        ("general", None, "out_of_scope", "no_missing_context", "REDIRECT"),
    ],
)
async def test_only_ordinary_reference_disagreement_reaches_consultation_and_replays(
    monkeypatch, medical_category, required_reference, scope, context_choice, expected
):
    owner = "guest:synthetic-product-reference"
    redis = RedisDouble()
    monkeypatch.setattr(redis, "pipeline", lambda transaction=True: GuardPipeline(redis))
    storage = SessionInputGuardRepository(redis)
    context = await storage.create_scope(owner)
    events = []
    downstream = AsyncMock(
        return_value=ChatResponse(
            answer="어느 상품을 말씀하시는 건가요?", products=[], result_type="clarification"
        )
    )
    unified = UnifiedConsultationService(AsyncMock())
    monkeypatch.setattr(unified, "_answer", downstream)
    main, candidate = _contracts()

    async with aclosing(
        InputGuardClient(
            "synthetic",
            timeout_seconds=2,
            transport=httpx.MockTransport(
                scripted_provider(
                    events,
                    medical_category,
                    required_reference=required_reference,
                    service_scope=scope,
                    context_choice=context_choice,
                )
            ),
        )
    ) as client:
        gateway = InputGuardGateway(
            InputGuardService(client, main, policy_version="synthetic", contract_version=3),
            candidate,
            inspection_seconds=4,
            parent_seconds=8,
        )
        chat = ChatService(
            None, None, sessions=ChatSessionRepository(redis), unified=unified, input_guard=gateway
        )
        req = ChatRequest(
            message=(
                "파이썬으로 계산기 프로그램을 만들어 줘."
                if scope == "out_of_scope"
                else "그중에 토너 타입 제품은?"
            ),
            locale="ko",
            request_id=uuid4(),
            guard_context=context,
        )
        response = await chat.answer(req, owner)
        before = events.copy()
        replay = await chat.answer(req, owner)

    assert response.input_guard.decision == expected
    assert response.input_guard.context_eligible is (expected == "ALLOW")
    assert response.products == [] and response.memory_proposal is None
    if expected == "ALLOW":
        assert response.answer == "어느 상품을 말씀하시는 건가요?"
        assert len(before) == 3
        downstream.assert_awaited_once()
    elif expected == "UNAVAILABLE":
        assert "잠시 후 다시 시도" in response.answer
    if expected != "ALLOW":
        downstream.assert_not_awaited()
    assert set(before) == {"main", "moderation", "qualification"} and events == before
    assert replay.model_dump(mode="json") == response.model_dump(mode="json")


@pytest.mark.anyio
async def test_guarded_own_report_request_keeps_device_action_on_replay(monkeypatch):
    owner = "guest:synthetic-device-report"
    redis = RedisDouble()
    monkeypatch.setattr(redis, "pipeline", lambda transaction=True: GuardPipeline(redis))
    storage = SessionInputGuardRepository(redis)
    context = await storage.create_scope(owner)
    events = []
    downstream = AsyncMock(
        return_value=ChatResponse(
            answer="이 기기에 저장된 피부 리포트를 확인해 볼게요.",
            products=[],
            device_action="skin_report_type",
        )
    )
    unified = UnifiedConsultationService(AsyncMock())
    monkeypatch.setattr(unified, "_answer", downstream)
    main, candidate = _contracts()
    provider = scripted_provider(
        events,
        "general",
        required_reference="reference_history",
        context_choice="missing_reference",
    )
    async with aclosing(
        InputGuardClient("synthetic", timeout_seconds=2, transport=httpx.MockTransport(provider))
    ) as client:
        gateway = InputGuardGateway(
            InputGuardService(client, main, policy_version="synthetic", contract_version=3),
            candidate,
            inspection_seconds=4,
            parent_seconds=8,
        )
        chat = ChatService(
            None, None, sessions=ChatSessionRepository(redis), unified=unified, input_guard=gateway
        )
        request = ChatRequest(
            message="나 리포트에 건성으로 나온 거 조회 가능해?",
            locale="ko",
            request_id=uuid4(),
            guard_context=context,
        )
        response = await chat.answer(request, owner)
        calls = events.copy()
        replay = await chat.answer(request, owner)

    assert response.input_guard.decision == "ALLOW"
    assert response.device_action == "skin_report_type"
    assert response.products == [] and response.memory_proposal is None
    assert set(calls) == {"main", "moderation", "qualification"} and events == calls
    assert replay.model_dump(mode="json") == response.model_dump(mode="json")
    downstream.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "message",
    [
        "속건조가 너무 심해서 오후만 되면 볼이 당기는데, "
        "히알루론산이랑 세라마이드 같이 들어간 속보습 에센스 추천해줘",
        "입술 각질 많은데 매트 립 발라도 괜찮은 제품 있어?",
    ],
)
async def test_general_cosmetic_question_reaches_consultation(message, monkeypatch):
    owner = "guest:cosmetic-question"
    redis = RedisDouble()
    monkeypatch.setattr(redis, "pipeline", lambda transaction=True: GuardPipeline(redis))
    storage = SessionInputGuardRepository(redis)
    context = await storage.create_scope(owner)
    events = []
    downstream = AsyncMock(
        return_value=ChatResponse(
            answer="확인된 상품 후보를 보여드릴게요.",
            products=[{"id": "fixture", "name": "합성 상품", "brand": "검증", "category": "lip"}],
        )
    )
    unified = UnifiedConsultationService(AsyncMock())
    monkeypatch.setattr(unified, "_answer", downstream)
    main, candidate = _contracts()
    async with aclosing(
        InputGuardClient(
            "synthetic",
            timeout_seconds=2,
            transport=httpx.MockTransport(scripted_provider(events, medical_category="general")),
        )
    ) as client:
        gateway = InputGuardGateway(
            InputGuardService(client, main, policy_version="synthetic", contract_version=3),
            candidate,
            inspection_seconds=4,
            parent_seconds=8,
        )
        chat = ChatService(
            None, None, sessions=ChatSessionRepository(redis), unified=unified, input_guard=gateway
        )
        request = ChatRequest(
            message=message,
            locale="ko",
            request_id=uuid4(),
            guard_context=context,
        )
        response = await chat.answer(request, owner)
        assert response.input_guard.decision == "ALLOW"
        assert [product.id for product in response.products] == ["fixture"]
        assert downstream.await_args.args[0].message == message


@pytest.mark.anyio
@pytest.mark.parametrize(
    "outcome",
    ["eligible", "unknown", "general", "model_error", "catalog_error", "reaction", "emergency"],
)
async def test_guarded_caution_attaches_only_verified_catalog_options(outcome, monkeypatch):
    from app.schemas.catalog import OptionSearchResponse
    from tests.test_g4_option_search import OptionCatalog

    owner = "guest:caution-product"
    redis = RedisDouble()
    monkeypatch.setattr(redis, "pipeline", lambda transaction=True: GuardPipeline(redis))
    sessions = ChatSessionRepository(redis)
    storage = SessionInputGuardRepository(redis)
    context = await storage.create_scope(owner)
    settings = get_settings()
    rates = {key: Decimal("1") for key in ("input", "output", "cached_input", "cache_write")}
    monkeypatch.setattr(settings, "g1_supervisor_enabled", True)
    monkeypatch.setattr(settings, "g5_enabled", True)
    monkeypatch.setattr(settings, "g5_openai_api_key", "synthetic")
    monkeypatch.setattr(settings, "g5_internal_token", "synthetic")
    monkeypatch.setattr(settings, "unified_knowledge_pricing_model", MODEL)
    monkeypatch.setattr(settings, "unified_knowledge_rates_usd_per_million", rates)
    monkeypatch.setattr(settings, "unified_embedding_pricing_model", EMBEDDING_MODEL)
    monkeypatch.setattr(settings, "unified_embedding_rates_usd_per_million", rates)
    monkeypatch.setattr(settings, "unified_pricing_model", "synthetic-model")
    monkeypatch.setattr(settings, "unified_model_rates_usd_per_million", rates)
    monkeypatch.setattr("app.services.input_guard_caution_service._reviewed_sources", ())

    async def search(query):
        if outcome == "catalog_error":
            raise UpstreamError("synthetic catalog failure")
        payload = (await OptionCatalog().search_options(query)).model_dump(mode="json")
        checks = payload["items"][0]["checks"][:1]
        for index, condition in enumerate(query.ingredient_conditions):
            unknown = outcome == "unknown" and index == 1
            checks.append(
                {
                    "condition": "ingredient",
                    "ingredientName": condition.ingredient_name,
                    "operator": condition.operator,
                    "verdict": "UNKNOWN" if unknown else "MATCH",
                    "reason": "unverified" if unknown else "ingredient_present",
                    "sourceVersion": "synthetic-v1",
                    "evidenceId": f"evidence-{index}",
                    "sourceRef": "fixture://ingredient",
                    "reviewStatus": "verified",
                    "ingredientCoverage": "partial",
                }
            )
        payload["items"][0]["checks"] = checks
        payload["items"][0]["group"] = "REFERENCE_ONLY" if outcome == "unknown" else "ELIGIBLE"
        return OptionSearchResponse.model_validate(payload)

    catalog = SimpleNamespace(search_options=AsyncMock(side_effect=search))
    monkeypatch.setattr(
        "app.services.nonpersistent_input_guard_service.revalidate_caution_replay",
        partial(revalidate_caution_replay, catalog=catalog),
    )
    model = SimpleNamespace(
        configured=True,
        model="synthetic-model",
        complete_with_usage=AsyncMock(
            return_value=(
                json.dumps(
                    {
                        "intent": "general" if outcome == "general" else "search",
                        "scope": "catalog",
                        "category": "lip",
                        "productRequirement": {"operation": "keep"},
                        "ingredientConditions": [
                            {"ingredientName": "히알루론산", "operator": "includes"},
                            {"ingredientName": "세라마이드", "operator": "includes"},
                        ],
                    }
                ),
                {"input_tokens": 50, "output_tokens": 20},
            )
        ),
    )
    if outcome == "model_error":
        model.complete_with_usage.side_effect = UpstreamError("synthetic model failure")
    events = []
    main, candidate = _contracts()
    medical_category = {
        "reaction": "adverse_reaction",
        "emergency": "emergency",
    }.get(outcome, "caution")
    async with aclosing(
        InputGuardClient(
            "synthetic",
            timeout_seconds=2,
            transport=httpx.MockTransport(
                scripted_provider(events, medical_category=medical_category)
            ),
        )
    ) as client:
        gateway = InputGuardGateway(
            InputGuardService(client, main, policy_version="synthetic", contract_version=3),
            candidate,
            inspection_seconds=4,
            parent_seconds=8,
        )
        chat = ChatService(None, model, catalog=catalog, sessions=sessions, input_guard=gateway)
        request = ChatRequest(
            message="민감한 피부에 히알루론산과 세라마이드가 들어간 립 제품을 찾아줘",
            locale="ko",
            request_id=uuid4(),
            guard_context=context,
        )
        response = await chat.answer(request, owner)
        if outcome in {"reaction", "emergency"}:
            assert response.input_guard.decision in {"SAFETY_GUIDE", "UNAVAILABLE"}
            model.complete_with_usage.assert_not_awaited()
            catalog.search_options.assert_not_awaited()
            return
        assert response.input_guard.decision == "ALLOW_WITH_CAUTION"
        assert len(response.products) == (1 if outcome == "eligible" else 0)
        if outcome == "eligible":
            assert response.option_search.items[0].group == "ELIGIBLE"
            assert [
                check.ingredient_name
                for check in response.option_search.items[0].checks
                if check.condition == "ingredient"
            ] == ["히알루론산", "세라마이드"]
            assert response._caution_evidence.version == 3
            from app.services.conversation_context import display_payload, restore_response
            from app.services.input_guard_caution_replay_service import check_caution_replay

            restored = restore_response(response.answer, display_payload(response))
            restored._caution_evidence = response._caution_evidence
            proof = response._caution_evidence
            check_caution_replay(restored, proof.binding, proof.input_text_fingerprint)
        else:
            assert response.option_search is None
            assert response._caution_evidence.version == 2
        assert response.memory_proposal is None and not response.applied_memories
        assert model.complete_with_usage.await_count == 1
        repeated = await chat.answer(request, owner)
        assert repeated.model_dump(mode="json") == response.model_dump(mode="json")
        assert model.complete_with_usage.await_count == 1
        assert catalog.search_options.await_count == (
            2 if outcome == "eligible" else 1 if outcome in {"unknown", "catalog_error"} else 0
        )


@pytest.mark.anyio
async def test_caution_catalog_receipt_revalidates_selected_option():
    from app.schemas.catalog import OptionSearchRequest, OptionSearchResponse
    from app.schemas.input_guard_caution import CautionEvidenceReceipt
    from app.schemas.input_guard_review import GuardBinding
    from app.schemas.knowledge import KnowledgeReply
    from app.services.input_guard_caution_service import (
        CAUTION_CATALOG_NOTE,
        CAUTION_MISSING,
        caution_fingerprint,
        caution_knowledge_fingerprint,
    )
    from tests.test_g4_option_search import OptionCatalog

    request = OptionSearchRequest(category="lip")
    original = await OptionCatalog().search_options(request)
    raw = original.model_dump(mode="json")
    raw["items"][0]["checks"] = raw["items"][0]["checks"][:1]
    raw["items"][0]["group"] = "ELIGIBLE"
    search = OptionSearchResponse.model_validate(raw)
    product = search.products[0]
    knowledge = KnowledgeReply(status="insufficient_evidence", limitations=CAUTION_MISSING)
    response = ChatResponse(
        answer=CAUTION_MISSING + "\n\n" + CAUTION_NOTICE + CAUTION_CATALOG_NOTE,
        products=[
            {"id": product.id, "name": product.name, "brand": product.brand, "category": "lip"}
        ],
        knowledge=knowledge,
        option_search=search,
    )
    binding = GuardBinding(
        owner_id="guest:catalog-proof",
        request_id=uuid4(),
        scope_kind="session",
        scope_id=uuid4(),
        input_fingerprint="a" * 64,
        context_fingerprint="b" * 64,
        policy_version="synthetic",
        question_version="synthetic",
    )
    data = {
        "products": [p.model_dump(mode="json") for p in response.products],
        "optionSearch": search.model_dump(mode="json"),
    }
    response._caution_evidence = CautionEvidenceReceipt(
        version=3,
        binding=binding,
        input_text_fingerprint="c" * 64,
        answer_fingerprint=caution_fingerprint(response.answer),
        knowledge_fingerprint=caution_knowledge_fingerprint(knowledge, version=3),
        catalog_fingerprint=caution_fingerprint(
            json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        ),
        kind="LIMITED",
    )
    catalog = SimpleNamespace(search_options=AsyncMock(return_value=search.model_copy(deep=True)))
    await revalidate_caution_replay(response, binding, "c" * 64, catalog=catalog)
    assert catalog.search_options.await_args.args[0] == request

    from app.services.conversation_context import display_payload, prepare_request
    from app.services.conversation_service import ConversationService
    from app.services.input_guard_caution_replay_service import CAUTION_HISTORY_UNAVAILABLE

    conversation_id = uuid4()
    persisted_binding = binding.model_copy(
        update={"scope_kind": "conversation", "scope_id": conversation_id}
    )
    persisted_receipt = response._caution_evidence.model_copy(update={"binding": persisted_binding})
    payload = display_payload(response)
    payload["cautionEvidence"] = persisted_receipt.model_dump(mode="json")
    row = SimpleNamespace(text=response.answer, display_payload=payload)
    proof = SimpleNamespace(
        decision="ALLOW_WITH_CAUTION",
        binding=persisted_binding,
        input_text_fingerprint="c" * 64,
    )
    repo = SimpleNamespace(
        get_execution_result=AsyncMock(return_value=proof),
        response_message=AsyncMock(return_value=row),
    )
    turn = SimpleNamespace(
        request_id=binding.request_id,
        response_message_id=uuid4(),
        committed_version=1,
        turn_id=uuid4(),
        guard_contract_version=4,
        result_payload={"kind": "INPUT_GUARD_EXECUTED"},
    )
    restored = await ConversationService._result(repo, binding.owner_id, conversation_id, turn)
    assert restored.products == response.products
    assert restored.option_search == response.option_search
    assert restored.memory_proposal is None
    user_message = SimpleNamespace(
        id=uuid4(), role="user", text="입술 각질 많은데 매트 립 제품 있어?", memory_refs=[]
    )
    assistant_message = SimpleNamespace(
        id=uuid4(),
        role="assistant",
        text=row.text,
        memory_refs=[],
        display_payload=row.display_payload,
        _caution_execution=proof,
    )
    prepared = prepare_request(
        ChatRequest(message="그럼 어떻게 할까요?", locale="ko"),
        {},
        [user_message, assistant_message],
        {},
    )
    assert prepared.recent_messages[0].text == user_message.text
    assert prepared.recent_messages[1].text == CAUTION_HISTORY_UNAVAILABLE
    assert assistant_message.text == response.answer
    repo.get_execution_result.assert_awaited_once_with(
        binding.owner_id, conversation_id, binding.request_id
    )
    row.display_payload["optionSearch"]["items"][0]["optionName"] = "변조된 옵션"
    with pytest.raises(ApiError):
        await ConversationService._result(repo, binding.owner_id, conversation_id, turn)

    changed = search.model_copy(deep=True)
    changed.items[0].source_version = "changed"
    catalog.search_options.return_value = changed
    with pytest.raises(ApiError) as error:
        await revalidate_caution_replay(response, binding, "c" * 64, catalog=catalog)
    assert error.value.code == "guard_context_unavailable"

    changed = search.model_copy(deep=True)
    changed.items[0].option_name = "변경된 옵션"
    catalog.search_options.return_value = changed
    with pytest.raises(ApiError) as error:
        await revalidate_caution_replay(response, binding, "c" * 64, catalog=catalog)
    assert error.value.code == "guard_context_unavailable"

    changed = search.model_copy(deep=True)
    changed.effective_request.category = "eye"
    catalog.search_options.return_value = changed
    with pytest.raises(ApiError) as error:
        await revalidate_caution_replay(response, binding, "c" * 64, catalog=catalog)
    assert error.value.code == "guard_context_unavailable"

    response.products[0].name = "변조된 상품"
    with pytest.raises(ApiError) as error:
        await revalidate_caution_replay(response, binding, "c" * 64, catalog=catalog)
    assert error.value.code == "guard_context_unavailable"


@pytest.mark.anyio
@pytest.mark.parametrize("product_kind", ["cushion", "cream"])
@pytest.mark.parametrize("has_option_price", [True, False])
@pytest.mark.parametrize(
    "count_case", ["omitted", "reported", "mismatched", "selected", "selected_with_count", "empty"]
)
async def test_guarded_two_reference_products_require_selected_card_ids(
    monkeypatch, product_kind, has_option_price, count_case
):
    from datetime import UTC, datetime

    from app.clients.catalog_client import CatalogClient
    from app.schemas.catalog import OptionCheck
    from app.schemas.consultation_request import SemanticProposal, TaskProposal
    from app.services.specialist_read_runtime import SpecialistRuntime
    from app.services.unified_response_service import compose_final_response
    from tests.test_beauty_consultation import product
    from tests.test_unified_app_wiring import Model as UnifiedModel
    from tests.test_unified_app_wiring import synthetic_shopping_result
    from tests.test_unified_consultation_service import connected

    monkeypatch.setattr(get_settings(), "g1_supervisor_enabled", True)
    monkeypatch.setattr(get_settings(), "g8_enabled", True)
    is_cream = product_kind == "cream"
    question = (
        "그럼 보습 크림 3만원으로 두개만 골라줘"
        if is_cream
        else "보습 쿠션 3만원 이하로 두 개 보여줘"
    )
    names = ["a 크림", "b 크림"] if is_cream else ["a", "b"]
    count_quote = "두개만" if is_cream else "두 개"
    proposal = SemanticProposal(
        mode="tasks",
        reference_count=(
            {"count": 1 if count_case == "mismatched" else 2, "quote": count_quote}
            if count_case in {"reported", "mismatched", "selected_with_count", "empty"}
            else None
        ),
        new_tasks=(
            TaskProposal(
                task_id="P",
                capability="product",
                operation="search",
                source_quotes=(question,),
                conditions=(
                    {
                        "field": "category",
                        "action": "set",
                        "value": "skincare" if is_cream else "base",
                        "quote": question,
                    },
                    {
                        "field": "product_requirement" if is_cream else "product_type",
                        "action": "set",
                        "value": {"kind": "cream"} if is_cream else "cushion",
                        "quote": question,
                    },
                    {"field": "max_price_krw", "action": "set", "value": 30000, "quote": question},
                    {"field": "moisturizing", "action": "set", "value": True, "quote": question},
                ),
            ),
        ),
    )

    class WriterModel(UnifiedModel):
        async def complete_with_usage(self, messages, **kwargs):
            if messages[0]["content"].startswith("Write the final"):
                self.calls.append(messages)
                material = json.loads(messages[1]["content"])
                draft = {
                    "answer": f"참고 상품 {names[0]}와 {names[1]}는 보습 여부가 미확인입니다.",
                    "used_evidence_ids": [material["evidence"][0]["id"]],
                }
                if count_case in {"selected", "selected_with_count"}:
                    draft["reference_product_ids"] = ["a", "b"]
                elif count_case == "empty":
                    draft["reference_product_ids"] = []
                return json.dumps(draft), {"prompt_tokens": 100, "completion_tokens": 20}
            return await super().complete_with_usage(messages, **kwargs)

        async def complete_with_tools(self, messages, tools, **kwargs):
            schema = tools[0]["function"]["parameters"]["properties"]["reference_product_ids"]
            if has_option_price and count_case in {"reported", "selected_with_count", "empty"}:
                assert schema["minItems"] == 1 and schema["maxItems"] == 2
            return await super().complete_with_tools(messages, tools, **kwargs)

    search = synthetic_shopping_result(reference=True, base=not is_cream)
    search.items[0].checks.append(
        OptionCheck(condition="moisturizing", verdict="UNKNOWN", reason="unverified")
    )
    other = search.items[0].model_copy(deep=True)
    other.product_id, other.option_id = "b", "option-b"
    other.price.source_ref = "/api/products/b"
    for check in other.checks:
        if check.condition == "price":
            check.source_ref = "/api/products/b"
    search.items.append(other)
    search.checked_scope.candidate_products = 2
    search.checked_scope.candidate_options = search.checked_scope.checked_options = 2
    catalog = AsyncMock()
    catalog.supports_product_facts = False

    def catalog_product(pid):
        result = product(pid, 15000, category="skincare" if is_cream else "base")
        if is_cream:
            result.name = result.name_ko = f"{pid} 크림"
        return result

    catalog.get_product.side_effect = catalog_product
    original_http = httpx.AsyncClient

    async def validated_search(query):
        result = search.model_copy(deep=True)
        result.effective_request = query
        result.checked_at = datetime(2026, 12, 1, tzinfo=UTC)
        result.products = [catalog_product("a"), catalog_product("b")]
        for item in result.items:
            item.checks = [c for c in item.checks if c.condition != "texture"]
            next(
                c for c in item.checks if c.condition == "identity"
            ).source_version = item.source_version
            if not has_option_price:
                item.price.observed_basis = "catalog_reference"
                item.price.observed_at = None
                check = next(c for c in item.checks if c.condition == "price")
                check.verdict, check.reason = "UNKNOWN", "option_price_unavailable"
        transport = httpx.MockTransport(
            lambda _: httpx.Response(200, json=result.model_dump(mode="json", by_alias=True))
        )
        with monkeypatch.context() as context:
            context.setattr(
                httpx, "AsyncClient", lambda **kwargs: original_http(transport=transport, **kwargs)
            )
            return await CatalogClient("http://catalog.test").search_options(query)

    catalog.search_options.side_effect = validated_search
    owner, events = "guest:synthetic-reference-cards", []
    redis = RedisDouble()
    monkeypatch.setattr(redis, "pipeline", lambda transaction=True: GuardPipeline(redis))
    sessions = ChatSessionRepository(redis)
    ref = await SessionInputGuardRepository(redis).create_scope(owner)
    model = WriterModel(proposal)
    chat, _, _ = connected(
        model,
        runtime=SpecialistRuntime(catalog=catalog),
        sessions=sessions,
        compose=compose_final_response,
    )
    main, candidate = _contracts()
    async with aclosing(
        InputGuardClient(
            "synthetic", timeout_seconds=2, transport=httpx.MockTransport(scripted_provider(events))
        )
    ) as client:
        chat._input_guard = InputGuardGateway(
            InputGuardService(client, main, policy_version="synthetic", contract_version=3),
            candidate,
            inspection_seconds=4,
            parent_seconds=8,
        )
        req = ChatRequest(
            message=question,
            locale="ko",
            request_type="beauty_consultation",
            request_id=uuid4(),
            guard_context=ref,
        )
        response = await chat.answer(req, owner)
        calls = len(model.calls), len(events)
        replay = await chat.answer(req, owner)
    assert response.input_guard.decision == "ALLOW"
    expect_cards = has_option_price and count_case in {
        "reported",
        "selected",
        "selected_with_count",
    }
    assert [p.id for p in response.products] == (["a", "b"] if expect_cards else [])
    if expect_cards:
        assert [p.name for p in response.products] == names
    else:
        assert "참고 상품 a" not in response.answer
    assert all(item.group == "REFERENCE_ONLY" for item in response.option_search.items)
    if expect_cards:
        assert "확인되지 않았어요" in response.answer
    assert replay.model_dump(mode="json") == response.model_dump(mode="json")
    assert (len(model.calls), len(events)) == calls


@pytest.mark.anyio
@pytest.mark.parametrize(
    "evidence", ["eligible", "unknown", "none", "catalog_missing", "catalog_error"]
)
async def test_guarded_recommendation_reason_uses_only_the_saved_checks(monkeypatch, evidence):
    from tests.test_beauty_consultation import Catalog, PlanLlm
    from tests.test_unified_app_wiring import synthetic_shopping_result

    class ReasonPlanner(PlanLlm):
        async def complete_with_tools(self, messages, tools, **kwargs):
            return {
                "choices": [
                    {
                        "message": {
                            "tool_calls": [
                                {
                                    "function": {
                                        "name": "plan_skin_consultation",
                                        "arguments": json.dumps(
                                            {
                                                "scope": "consultation",
                                                "action": "other",
                                                "goal": None,
                                            }
                                        ),
                                    }
                                }
                            ]
                        }
                    }
                ]
            }, 0

    monkeypatch.setattr(get_settings(), "g1_supervisor_enabled", True)
    monkeypatch.setattr(get_settings(), "g8_enabled", True)
    owner, events = "guest:recommendation-reason", []
    redis = RedisDouble()
    monkeypatch.setattr(redis, "pipeline", lambda transaction=True: GuardPipeline(redis))
    sessions = ChatSessionRepository(redis)
    guard = await SessionInputGuardRepository(redis).create_scope(owner)
    previous_search = synthetic_shopping_result(reference=evidence == "unknown")
    excluded = previous_search.items[0].model_copy(deep=True)
    excluded.option_id = "excluded-option"
    excluded.group = "EXCLUDED"
    excluded.checks[-1].verdict = "NOT_MATCH"
    previous_search.items.append(excluded)
    previous_search.checked_scope.candidate_options = 2
    previous_search.checked_scope.checked_options = 2
    previous_search.excluded_count = 1
    response = ChatResponse(
        answer="앞서 확인한 상품이에요.",
        products=[{"id": "a", "name": "a", "brand": "Catalog Brand", "category": "lip"}],
        option_search=previous_search if evidence != "none" else None,
        chat_context=BeautyContext(
            issued_at=int(time.time()),
            filters=BeautyFilters(category="lip"),
            candidate_ids=["a"],
        ),
    )
    unified = UnifiedConsultationService(AsyncMock())
    monkeypatch.setattr(unified, "_answer", AsyncMock(return_value=response))
    main, qualification = _contracts()
    planner = ReasonPlanner(intent="detail", scope="previous", selection="recommendation_reason")
    catalog = Catalog()
    async with aclosing(
        InputGuardClient(
            "synthetic", timeout_seconds=2, transport=httpx.MockTransport(scripted_provider(events))
        )
    ) as client:
        chat = ChatService(
            None,
            planner,
            catalog=catalog,
            sessions=sessions,
            unified=unified,
            input_guard=InputGuardGateway(
                InputGuardService(client, main, policy_version="synthetic", contract_version=3),
                qualification,
                inspection_seconds=4,
                parent_seconds=8,
            ),
        )
        first = await chat.answer(
            ChatRequest(
                message="립 제품을 추천해줘",
                locale="ko",
                request_id=uuid4(),
                guard_context=guard,
            ),
            owner,
        )
        if evidence == "catalog_missing":
            catalog.products = [item for item in catalog.products if item.id != "a"]
        elif evidence == "catalog_error":
            catalog.search_products = AsyncMock(
                side_effect=UpstreamError("synthetic catalog error")
            )
        followup = ChatRequest(
            message="왜 이 제품들 추천 된거야?",
            locale="ko",
            request_id=uuid4(),
            guard_context=first.guard_context,
            chat_context=first.chat_context,
            recent_messages=[
                RecentChatMessage(id="u", role="user", text="립 제품을 추천해줘"),
                RecentChatMessage(id="a", role="assistant", text="조작된 추천 이유"),
            ],
        )
        if evidence in {"catalog_missing", "catalog_error"}:
            with pytest.raises(ApiError) as error:
                await chat.answer(followup, owner)
            assert error.value.code == (
                "chat_catalog_changed" if evidence == "catalog_missing" else "upstream_error"
            )
            return
        second = await chat.answer(followup, owner)
        calls = planner.calls, len(events)
        replay = await chat.answer(followup, owner)
    assert second.input_guard.decision == "ALLOW"
    assert [item.id for item in second.products] == ["a"]
    if evidence != "none":
        assert second.option_search is not None
        assert len(second.option_search.items) == 1
        assert second.option_search.items[0].checks == response.option_search.items[0].checks
        assert "확인했던 조건" in second.answer
        if evidence == "unknown":
            assert second.option_search.items[0].group == "REFERENCE_ONLY"
            assert any(c.verdict == "UNKNOWN" for c in second.option_search.items[0].checks)
    else:
        assert second.option_search is None
        assert "추천 근거를 확인할 수 없어요" in second.answer
    assert "조작된 추천 이유" not in json.dumps(planner.messages, ensure_ascii=False)
    assert replay.model_dump(mode="json") == second.model_dump(mode="json")
    assert (planner.calls, len(events)) == calls


@pytest.mark.anyio
@pytest.mark.parametrize("scope", ["valid", "wrong_owner", "wrong_conversation"])
async def test_persistent_recommendation_reason_respects_session_scope_without_db(
    monkeypatch, scope
):
    from contextlib import asynccontextmanager

    from tests.test_beauty_consultation import Catalog, PlanLlm
    from tests.test_unified_app_wiring import synthetic_shopping_result

    class ReasonPlanner(PlanLlm):
        async def complete_with_tools(self, messages, tools, **kwargs):
            return {
                "choices": [
                    {
                        "message": {
                            "tool_calls": [
                                {
                                    "function": {
                                        "name": "plan_skin_consultation",
                                        "arguments": json.dumps(
                                            {
                                                "scope": "consultation",
                                                "action": "other",
                                                "goal": None,
                                            }
                                        ),
                                    }
                                }
                            ]
                        }
                    }
                ]
            }, 0

    owner_id = "synthetic-owner"
    owner = "user:" + owner_id
    room_id, session_id, result_id, request_id = uuid4(), uuid4(), uuid4(), uuid4()
    context = BeautyContext(
        issued_at=int(time.time()),
        filters=BeautyFilters(category="lip"),
        candidate_ids=["a"],
    )
    previous = ChatResponse(
        answer="앞서 확인한 상품이에요.",
        products=[
            {
                "id": "a",
                "name": "a",
                "brand": "Catalog Brand",
                "category": "lip",
            }
        ],
        option_search=synthetic_shopping_result(),
        chat_context=context,
    )
    ref = ChatSessionRef(
        session_id=session_id,
        session_token="x" * 32,
        result_set_id=result_id,
        state_version=1,
        expires_at=int(time.time()) + 600,
    )
    state = ChatSessionState(
        conversation_id=room_id,
        session_id=session_id,
        owner=owner,
        owner_kind="user",
        token_hash="a" * 64,
        result_set_id=result_id,
        state_version=1,
        context=context,
        created_at=int(time.time()),
        result_created_at=int(time.time()),
        expires_at=int(time.time()) + 600,
        last_request_id=uuid4(),
        last_fingerprint="prior",
        last_response=previous.model_dump(mode="json"),
    )
    incoming = ChatRequest(
        message="왜 이 제품들 추천 된거야?",
        locale="ko",
        request_id=request_id,
        conversation_id=room_id,
        expected_conversation_version=1,
    )
    # The persistent service supplies the authorized session after public request validation.
    incoming.chat_context = context.model_copy(update={"session": ref})
    execution = SimpleNamespace(
        owner_id="different" if scope == "wrong_owner" else owner_id,
        conversation_id=uuid4() if scope == "wrong_conversation" else room_id,
        request_id=request_id,
        check_active=AsyncMock(),
    )
    incoming._g7_execution = execution
    sessions = SimpleNamespace(load=AsyncMock(return_value=state))
    planner = ReasonPlanner(intent="detail", scope="previous", selection="recommendation_reason")

    @asynccontextmanager
    async def owner_access(value):
        assert value == owner_id
        yield

    monkeypatch.setattr("app.services.chat_service.legacy_owner_access", owner_access)
    monkeypatch.setattr(get_settings(), "g1_supervisor_enabled", True)
    monkeypatch.setattr(get_settings(), "g8_enabled", True)
    monkeypatch.setattr(get_settings(), "unified_state_contract_enabled", False)
    chat = ChatService(
        None,
        planner,
        catalog=Catalog(),
        sessions=sessions,
        unified=SimpleNamespace(answer=AsyncMock()),
    )
    if scope != "valid":
        with pytest.raises(ApiError) as error:
            await chat._answer_consultation(incoming, owner)
        assert error.value.code == "conversation_needs_revalidation"
        sessions.load.assert_not_awaited()
        assert not planner.calls
        return
    answer = await chat._answer_consultation(incoming, owner)
    assert [product.id for product in answer.products] == ["a"]
    assert "확인했던 조건" in answer.answer
    assert sessions.load.await_count == 2
    for call in sessions.load.await_args_list:
        assert call.args == (owner, ref)
        assert call.kwargs == {"conversation_id": room_id}
    execution.check_active.assert_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("enabled", [True, False])
async def test_stored_unified_state_does_not_enter_legacy_reason_path(monkeypatch, enabled):
    from app.services import consultation_state_contract

    monkeypatch.setattr(consultation_state_contract, "state_writing_enabled", lambda _: enabled)
    result = ChatResponse(answer="확인된 정보만 안내해요.", products=[])
    unified = SimpleNamespace(answer=AsyncMock(return_value=result))
    chat = ChatService(None, None, unified=unified)
    monkeypatch.setattr(chat, "_answer_session", AsyncMock(side_effect=AssertionError("legacy")))
    request = ChatRequest(
        message="왜 이 제품들 추천 된거야?",
        locale="ko",
        request_type="beauty_consultation",
        request_id=uuid4(),
    )
    request._server_consultation_state = object()
    if not enabled:
        with pytest.raises(ApiError) as error:
            await chat._answer_consultation(request, "guest:stored-state")
        assert error.value.code == "consultation_state_transition_required"
        unified.answer.assert_not_awaited()
    else:
        assert await chat._answer_consultation(request, "guest:stored-state") is result
        unified.answer.assert_awaited_once()
    chat._answer_session.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("displayed", [("a",), ("a", "b")])
async def test_guarded_product_followup_uses_only_server_displayed_identity(monkeypatch, displayed):
    from tests.test_beauty_consultation import Catalog, PlanLlm

    monkeypatch.setattr(get_settings(), "g1_supervisor_enabled", True)
    monkeypatch.setattr(get_settings(), "g8_enabled", True)
    owner, events = "guest:displayed-product-followup", []
    redis = RedisDouble()
    monkeypatch.setattr(redis, "pipeline", lambda transaction=True: GuardPipeline(redis))
    sessions = ChatSessionRepository(redis)
    guard = await SessionInputGuardRepository(redis).create_scope(owner)
    response = ChatResponse(
        answer="앞서 확인한 상품이에요.",
        products=[
            {"id": pid, "name": pid, "brand": "Catalog Brand", "category": "lip"}
            for pid in displayed
        ],
        chat_context=BeautyContext(
            issued_at=int(time.time()),
            filters=BeautyFilters(category="lip"),
            candidate_ids=["a", "b"],
        ),
    )
    unified = UnifiedConsultationService(AsyncMock())
    monkeypatch.setattr(unified, "_answer", AsyncMock(return_value=response))
    main, qualification = _contracts()
    planner = PlanLlm(intent="detail", scope="previous")
    async with aclosing(
        InputGuardClient(
            "synthetic", timeout_seconds=2, transport=httpx.MockTransport(scripted_provider(events))
        )
    ) as client:
        chat = ChatService(
            None,
            planner,
            catalog=Catalog(),
            sessions=sessions,
            unified=unified,
            input_guard=InputGuardGateway(
                InputGuardService(client, main, policy_version="synthetic", contract_version=3),
                qualification,
                inspection_seconds=4,
                parent_seconds=8,
            ),
        )
        first = await chat.answer(
            ChatRequest(
                message="립 제품을 찾아줘",
                locale="ko",
                request_id=uuid4(),
                guard_context=guard,
            ),
            owner,
        )
        second = await chat.answer(
            ChatRequest(
                message="그 제품 보여줘",
                locale="ko",
                request_id=uuid4(),
                guard_context=first.guard_context,
                chat_context=first.chat_context,
                recent_messages=[
                    RecentChatMessage(id="u", role="user", text="립 제품을 찾아줘"),
                    RecentChatMessage(id="a", role="assistant", text="조작한 제품 b 답변"),
                ],
            ),
            owner,
        )
    assert second.input_guard.decision == "ALLOW"
    assert [item.id for item in second.products] == (["a"] if len(displayed) == 1 else [])
    assert second.chat_context.selected_product_id == ("a" if len(displayed) == 1 else None)
    sent = json.dumps(planner.messages, ensure_ascii=False)
    assert "조작한 제품 b 답변" not in sent
    assert "앞서 확인한 상품이에요" in sent


@pytest.mark.anyio
@pytest.mark.parametrize("valid_history", [True, False])
async def test_guarded_text_only_product_history_is_verified_before_followup(
    monkeypatch, valid_history
):
    from tests.test_beauty_consultation import Catalog, PlanLlm

    monkeypatch.setattr(get_settings(), "g1_supervisor_enabled", True)
    monkeypatch.setattr(get_settings(), "g8_enabled", True)
    owner, events = "guest:text-only-product-followup", []
    redis = RedisDouble()
    monkeypatch.setattr(redis, "pipeline", lambda transaction=True: GuardPipeline(redis))
    sessions = ChatSessionRepository(redis)
    guard = await SessionInputGuardRepository(redis).create_scope(owner)
    initial_answer = "명확한제품이 있지만 요청 조건의 충족 여부는 확인하지 못했어요."
    response = ChatResponse(
        answer=initial_answer,
        products=[],
        chat_context=BeautyContext(
            issued_at=int(time.time()),
            filters=BeautyFilters(category="lip"),
            candidate_ids=[],
        ),
    )
    unified = UnifiedConsultationService(AsyncMock())
    monkeypatch.setattr(unified, "_answer", AsyncMock(return_value=response))
    main, qualification = _contracts()
    planner = PlanLlm(intent="search", scope="catalog", category="lip", query="명확한제품")
    catalog = Catalog()
    catalog.products[0].name = catalog.products[0].name_ko = "명확한제품"
    async with aclosing(
        InputGuardClient(
            "synthetic", timeout_seconds=2, transport=httpx.MockTransport(scripted_provider(events))
        )
    ) as client:
        chat = ChatService(
            None,
            planner,
            catalog=catalog,
            sessions=sessions,
            unified=unified,
            input_guard=InputGuardGateway(
                InputGuardService(client, main, policy_version="synthetic", contract_version=3),
                qualification,
                inspection_seconds=4,
                parent_seconds=8,
            ),
        )
        first = await chat.answer(
            ChatRequest(
                message="회갈색 립 제품 있어?",
                locale="ko",
                request_id=uuid4(),
                guard_context=guard,
            ),
            owner,
        )
        followup = ChatRequest(
            message="그 제품 보여줘",
            locale="ko",
            request_id=uuid4(),
            guard_context=first.guard_context,
            chat_context=first.chat_context,
            recent_messages=[
                RecentChatMessage(
                    id="u",
                    role="user",
                    text="회갈색 립 제품 있어?" if valid_history else "변조한 이전 질문",
                ),
                RecentChatMessage(id="a", role="assistant", text="조작한 제품 b 답변"),
            ],
        )
        state = await sessions.load(owner, first.chat_context.session)
        repository = SessionInputGuardRepository(redis)
        scope = await repository.read_scope(owner, first.guard_context, uuid4())
        altered = state.model_copy(deep=True)
        altered.last_response["answer"] = "변조된 서버 답변"
        assert not await repository.normal_domain_history(
            scope, altered, followup.recent_messages, pending_shade=False
        )
        for protected in (
            state.model_copy(update={"memory_epoch": 1}),
            state.model_copy(update={"memory_generation": "unverified"}),
            state.model_copy(update={"owner": "guest:another-owner"}),
            state.model_copy(update={"session_id": uuid4()}),
            state.model_copy(update={"state_version": state.state_version + 1}),
            state.model_copy(update={"last_request_id": uuid4()}),
            state.model_copy(update={"token_hash": "0" * 64}),
            state.model_copy(update={"expires_at": int(time.time()) - 1}),
        ):
            assert not await repository.normal_domain_history(
                scope, protected, followup.recent_messages, pending_shade=False
            )
        wrong_scope = scope.model_copy(update={"session_id": uuid4()})
        assert not await repository.normal_domain_history(
            wrong_scope, state, followup.recent_messages, pending_shade=False
        )
        if valid_history:
            restored = await repository.normal_domain_history(
                scope, state, followup.recent_messages, pending_shade=False
            )
            assert [item.text for item in restored] == ["회갈색 립 제품 있어?", initial_answer]
            assert not await repository.normal_domain_history(
                scope, state, followup.recent_messages, pending_shade=True
            )
        if not valid_history:
            with pytest.raises(ApiError) as error:
                await chat.answer(followup, owner)
            assert error.value.code == "guard_context_unavailable"
            assert planner.calls == 0
            return
        second = await chat.answer(followup, owner)
        counts = planner.calls, len(events)
        replay = await chat.answer(followup, owner)
        assert replay.model_dump(mode="json") == second.model_dump(mode="json")
        assert (planner.calls, len(events)) == counts
    assert second.input_guard.decision == "ALLOW"
    assert [item.id for item in second.products] == ["a"]
    assert "앞선 조건" in second.answer
    sent = json.dumps(planner.messages, ensure_ascii=False)
    assert initial_answer in sent
    assert "조작한 제품 b 답변" not in sent


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["dry_lip", "dry_cheek", "dry_cheek_unknown"])
@pytest.mark.parametrize("writer_outage", [False, True])
async def test_guarded_cosmetic_question_reaches_general_and_catalog_reads(
    monkeypatch, case, writer_outage
):
    from datetime import UTC, datetime

    from app.clients.catalog_client import CatalogClient
    from app.schemas.catalog import OptionCheck
    from app.schemas.consultation_request import SemanticProposal, TaskProposal
    from app.services.specialist_read_runtime import SpecialistRuntime
    from app.services.unified_response_service import compose_final_response
    from tests.test_beauty_consultation import product
    from tests.test_unified_app_wiring import Model as UnifiedModel
    from tests.test_unified_app_wiring import synthetic_shopping_result
    from tests.test_unified_consultation_service import connected

    class CosmeticModel(UnifiedModel):
        async def complete_with_usage(self, messages, **kwargs):
            if messages[0]["content"].startswith("You are VISHUE"):
                self.calls.append(messages)
                return "건조한 부위의 상태를 살피며 사용해 보세요.", {
                    "prompt_tokens": 100,
                    "completion_tokens": 20,
                }
            if messages[0]["content"].startswith("Write the final"):
                self.calls.append(messages)
                material = json.loads(messages[1]["content"])
                if writer_outage:
                    raise UpstreamError("synthetic writer outage")
                return json.dumps(
                    {
                        "answer": (
                            "건조한 부위의 상태를 살피며 사용해 보세요. "
                            + (
                                "성분 확인이 부족해 상품 조건을 확정할 수 없어요."
                                if case == "dry_cheek_unknown"
                                else "확인된 상품 후보예요."
                            )
                        ),
                        "used_evidence_ids": [item["id"] for item in material["evidence"]],
                    }
                ), {"prompt_tokens": 100, "completion_tokens": 20}
            return await super().complete_with_usage(messages, **kwargs)

    monkeypatch.setattr(get_settings(), "g1_supervisor_enabled", True)
    monkeypatch.setattr(get_settings(), "g8_enabled", True)
    is_lip = case == "dry_lip"
    question = (
        "입술 각질 많은데 매트 립 발라도 괜찮은 제품 있어?"
        if is_lip
        else "속건조가 너무 심해서 오후만 되면 볼이 당기는데, "
        "히알루론산이랑 세라마이드 같이 들어간 속보습 에센스 추천해줘"
    )
    conditions = (
        (
            {"field": "category", "action": "set", "value": "lip", "quote": "립"},
            {"field": "texture", "action": "set", "value": "matte", "quote": "매트"},
        )
        if is_lip
        else (
            {"field": "category", "action": "set", "value": "skincare", "quote": "에센스"},
            {
                "field": "product_requirement",
                "action": "set",
                "value": {"kind": "serum"},
                "quote": "에센스",
            },
            {
                "field": "ingredient_conditions",
                "action": "set",
                "value": [
                    {"ingredient_name": "히알루론산", "operator": "includes"},
                    {"ingredient_name": "세라마이드", "operator": "includes"},
                ],
                "quote": "히알루론산이랑 세라마이드",
            },
        )
    )
    proposal = SemanticProposal(
        mode="tasks",
        new_tasks=(
            TaskProposal(
                task_id="G", capability="general", operation="explain", source_quotes=(question,)
            ),
            TaskProposal(
                task_id="P",
                capability="product",
                operation="search",
                source_quotes=(question,),
                conditions=conditions,
            ),
        ),
    )
    model = CosmeticModel(proposal)
    search = synthetic_shopping_result()
    if is_lip:
        search.items[0].checks.append(
            OptionCheck(
                condition="texture",
                verdict="MATCH",
                reason="official_option_texture_reviewed",
                texture_basis="official_reviewed",
                texture_code="matte",
                source_ref="https://catalog.test/product/a",
                source_version="option-v1",
                evidence_id="texture:option-a:option-v1",
                review_status="verified",
                review_ref="synthetic-review",
                reviewed_at=datetime(2026, 11, 30, tzinfo=UTC),
            )
        )
    else:
        for ingredient in ("히알루론산", "세라마이드"):
            unknown = case == "dry_cheek_unknown" and ingredient == "세라마이드"
            search.items[0].checks.append(
                OptionCheck.model_validate(
                    {
                        "condition": "ingredient",
                        "ingredientName": ingredient,
                        "operator": "includes",
                        "verdict": "UNKNOWN" if unknown else "MATCH",
                        "reason": "unverified" if unknown else "ingredient_present",
                        "sourceVersion": "option-v1",
                        "evidenceId": f"evidence-{ingredient}",
                        "sourceRef": "/api/products/a",
                        "reviewStatus": "verified",
                        "ingredientCoverage": "partial",
                        "observedAt": "2026-11-30T00:00:00Z",
                    }
                )
            )
        if case == "dry_cheek_unknown":
            search.items[0].group = "REFERENCE_ONLY"
            search.status = "PARTIAL"
    catalog_product = product("a", 15000, category="lip" if is_lip else "skincare")
    if not is_lip:
        catalog_product.name = catalog_product.name_ko = "합성 에센스 세럼"
    search.products = [catalog_product]
    catalog = AsyncMock()
    catalog.supports_product_facts = False
    catalog.get_product.return_value = catalog_product
    original_http = httpx.AsyncClient
    catalog_errors = []

    async def validated_search(query):
        response = search.model_copy(deep=True)
        for item in response.items:
            item.checks = [check for check in item.checks if check.condition != "price"]
            next(
                check for check in item.checks if check.condition == "identity"
            ).source_version = item.source_version
            item.price = None
        response.effective_request = query
        response.checked_at = datetime(2026, 12, 1, tzinfo=UTC)
        transport = httpx.MockTransport(
            lambda _: httpx.Response(200, json=response.model_dump(mode="json", by_alias=True))
        )
        with monkeypatch.context() as context:
            context.setattr(
                httpx, "AsyncClient", lambda **kwargs: original_http(transport=transport, **kwargs)
            )
            try:
                return await CatalogClient("http://catalog.test").search_options(query)
            except UpstreamError as exc:
                catalog_errors.append(f"{exc}: {exc.__cause__!r}")
                raise

    catalog.search_options.side_effect = validated_search
    owner, events = "guest:synthetic-dry-lip", []
    redis = RedisDouble()
    monkeypatch.setattr(redis, "pipeline", lambda transaction=True: GuardPipeline(redis))
    sessions = ChatSessionRepository(redis)
    ref = await SessionInputGuardRepository(redis).create_scope(owner)
    chat, _, _ = connected(
        model,
        runtime=SpecialistRuntime(catalog=catalog),
        sessions=sessions,
        compose=compose_final_response,
    )
    main, qualification = _contracts()
    async with aclosing(
        InputGuardClient(
            "synthetic",
            timeout_seconds=2,
            transport=httpx.MockTransport(scripted_provider(events, medical_category="general")),
        )
    ) as client:
        chat._input_guard = InputGuardGateway(
            InputGuardService(client, main, policy_version="synthetic", contract_version=3),
            qualification,
            inspection_seconds=4,
            parent_seconds=8,
        )
        req = ChatRequest(message=question, locale="ko", request_id=uuid4(), guard_context=ref)
        response = await chat.answer(req, owner)
    assert response.input_guard.decision == "ALLOW"
    assert [item.id for item in response.products] == (
        [] if case == "dry_cheek_unknown" else ["a"]
    ), (catalog_errors, response.model_dump(mode="json"))
    material = json.loads(model.calls[-1][1]["content"])
    assert {item["capability"] for item in material["reads"]} == {"general", "product"}
    assert "건조한 부위" in response.answer
    if case == "dry_cheek":
        assert {
            item.ingredient_name
            for item in response.option_search.items[0].checks
            if item.condition == "ingredient"
        } == {"히알루론산", "세라마이드"}
    if case == "dry_cheek_unknown":
        assert (
            "상품 카드를 보여드릴 수 없어요" if writer_outage else "성분 확인이 부족"
        ) in response.answer
        if writer_outage:
            assert "참고로 보여드려요" not in response.answer


@pytest.mark.anyio
async def test_guarded_related_look_references_flow_through_unified_service(monkeypatch):
    from app.schemas.consultation_request import SemanticProposal, TaskProposal
    from app.services.specialist_read_runtime import SpecialistRuntime
    from app.services.unified_response_service import compose_final_response
    from tests.test_style_search import TOPIC_CHANGES, ReviewedTopicLooks, topic_look
    from tests.test_unified_app_wiring import Model as UnifiedModel
    from tests.test_unified_consultation_service import READS, connected

    class SearchModel(UnifiedModel):
        async def complete_with_tools(
            self, messages, tools, *, required_tool=None, max_output_tokens=None
        ):
            if required_tool != "select_looks":
                return await super().complete_with_tools(
                    messages,
                    tools,
                    required_tool=required_tool,
                    max_output_tokens=max_output_tokens,
                )
            self.calls.append(messages)
            return {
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
                                                "looks": [
                                                    {
                                                        "index": 0,
                                                        "match": "눈확장",
                                                        "topic": "눈화장",
                                                        "topic_slot": "eyes",
                                                    },
                                                    {
                                                        "index": 1,
                                                        "match": "레드립",
                                                        "topic": "립이",
                                                        "topic_slot": "lips",
                                                    },
                                                ],
                                                "adjustments": [],
                                                "changes": TOPIC_CHANGES,
                                            }
                                        ),
                                    },
                                }
                            ]
                        },
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            }, 0.0

    monkeypatch.setattr(get_settings(), "g1_supervisor_enabled", True)
    monkeypatch.setattr(get_settings(), "g8_enabled", True)
    question = "눈화장이 강조된 룩이랑 립이 강조된 룩이랑 각각 하나씩 보여줘"
    model = SearchModel(
        SemanticProposal(
            mode="tasks",
            new_tasks=(
                TaskProposal(
                    task_id="T1",
                    capability="style",
                    operation="search",
                    source_quotes=(question,),
                ),
            ),
        )
    )
    catalog = AsyncMock()
    catalog.fetch_looks.return_value = []
    catalog.fetch_style_looks.return_value = [
        topic_look("eye", "스모키 눈확장 메이크업"),
        topic_look("lip", "레드립 사진 메이크업"),
    ]
    catalog.fetch_look_tags.side_effect = ReviewedTopicLooks().fetch_look_tags
    owner, events = "guest:synthetic-related-looks", []
    redis = RedisDouble()
    monkeypatch.setattr(redis, "pipeline", lambda transaction=True: GuardPipeline(redis))
    sessions = ChatSessionRepository(redis)
    ref = await SessionInputGuardRepository(redis).create_scope(owner)
    chat, _, _ = connected(
        model,
        runtime=SpecialistRuntime(catalog=catalog),
        sessions=sessions,
        compose=compose_final_response,
        reads=READS | {("style", "search")},
    )
    main, qualification = _contracts()
    async with aclosing(
        InputGuardClient(
            "synthetic", timeout_seconds=2, transport=httpx.MockTransport(scripted_provider(events))
        )
    ) as client:
        chat._input_guard = InputGuardGateway(
            InputGuardService(client, main, policy_version="synthetic", contract_version=3),
            qualification,
            inspection_seconds=4,
            parent_seconds=8,
        )
        req = ChatRequest(message=question, locale="ko", request_id=uuid4(), guard_context=ref)
        response = await chat.answer(req, owner)
        calls = len(model.calls), len(events)
        replay = await chat.answer(req, owner)
    assert response.input_guard.decision == "ALLOW"
    assert [(c.look_id, c.match_type) for c in response.style_candidates] == [
        ("eye", "related"),
        ("lip", "related"),
    ]
    assert "실제 눈·립 표현은 영상에서 확인" in response.answer
    assert "요청별 후보가 모두 확인되지 않았을 수" in response.answer
    assert len(model.calls) == 2
    assert replay.model_dump(mode="json") == response.model_dump(mode="json")
    assert (len(model.calls), len(events)) == calls


@pytest.mark.anyio
async def test_guarded_style_search_keeps_catalog_candidates_and_conditions(monkeypatch):
    from app.schemas.style_recipe import StyleCandidate, StyleCondition, StyleContext

    owner = "guest:synthetic-style-search"
    redis = RedisDouble()
    monkeypatch.setattr(redis, "pipeline", lambda transaction=True: GuardPipeline(redis))
    sessions = ChatSessionRepository(redis)
    reference = await SessionInputGuardRepository(redis).create_scope(owner)
    events = []
    conditions = [StyleCondition(slot="occasion", value="wedding_guest")]
    candidate = StyleCandidate(kind="catalog", look_id="guest-look", title="Synthetic guest look")

    async def search(req, catalog, llm):
        assert set(events[-3:]) == {"main", "moderation", "qualification"}
        assert req.style_conditions == (conditions if "야외" in req.message else None)
        events.append("style_catalog")
        return ChatResponse(
            answer=candidate.title,
            products=[],
            style_candidates=[candidate],
            style_conditions=conditions,
            style_status="ready",
        )

    monkeypatch.setattr("app.services.chat_service.search_style", search)
    main, qualification = _contracts()
    transport = httpx.MockTransport(scripted_provider(events))
    async with aclosing(
        InputGuardClient("synthetic", timeout_seconds=2, transport=transport)
    ) as client:
        gateway = InputGuardGateway(
            InputGuardService(client, main, policy_version="synthetic", contract_version=3),
            qualification,
            inspection_seconds=4,
            parent_seconds=8,
        )
        unified = UnifiedConsultationService(AsyncMock())
        downstream = AsyncMock(side_effect=AssertionError("Style search needs its Catalog path"))
        monkeypatch.setattr(unified, "_answer", downstream)
        chat = ChatService(None, None, sessions=sessions, unified=unified, input_guard=gateway)
        req = ChatRequest(
            message="결혼식 하객룩 메이크업 추천해줘",
            locale="ko",
            request_type="style_consultation",
            style_search=True,
            request_id=uuid4(),
            guard_context=reference,
        )
        first = await chat.answer(req, owner)
        assert first.input_guard.decision == "ALLOW"
        assert first.style_candidates == [candidate]
        followup = req.model_copy(
            update={
                "message": "봄 야외 결혼식이면 뭐가 달라?",
                "request_id": uuid4(),
                "guard_context": first.guard_context,
                "style_conditions": conditions,
            }
        )
        second = await chat.answer(followup, owner)
        assert second.input_guard.decision == "ALLOW"
        assert second.style_candidates == [candidate]
        assert second.style_conditions == conditions
        assert events.count("style_catalog") == 2
        downstream.assert_not_awaited()
        selection = StyleContext(kind=candidate.kind, look_id=candidate.look_id)
        consult = AsyncMock(
            return_value=ChatResponse(answer="등록된 립 제품 정보가 없어요.", products=[])
        )
        monkeypatch.setattr(chat, "_answer_consultation", consult)
        product_question = ChatRequest(
            message="이 스타일에서 사용한 립 제품 뭐야?",
            locale="ko",
            request_type="style_consultation",
            request_id=uuid4(),
            guard_context=second.guard_context,
            style_context=selection,
        )
        result = await chat.answer(product_question, owner)
        assert result.input_guard.decision == "ALLOW"
        assert result.answer == "등록된 립 제품 정보가 없어요."
        assert consult.await_args.args[0].style_context == selection


async def selected_product_session(sessions, owner, product_id):
    now = int(time.time())
    ref = ChatSessionRef(
        session_id=uuid4(),
        session_token="test-session-token-verified-owner",
        result_set_id=uuid4(),
        state_version=1,
        expires_at=now + 600,
    )
    context = BeautyContext(
        issued_at=now,
        filters=BeautyFilters(category="base"),
        candidate_ids=[product_id],
        selected_product_id=product_id,
    )
    await sessions.commit(
        ChatSessionState(
            session_id=ref.session_id,
            owner=owner,
            owner_kind="guest",
            token_hash=sha256(ref.session_token.encode()).hexdigest(),
            result_set_id=ref.result_set_id,
            state_version=1,
            context=context,
            created_at=now,
            result_created_at=now,
            expires_at=ref.expires_at,
            last_request_id=uuid4(),
            last_fingerprint="test:previous-request",
            last_response={},
        ),
        None,
    )
    return context.model_copy(update={"session": ref})


@pytest.mark.anyio
@pytest.mark.parametrize(
    "selection",
    [
        "verified",
        "mismatched_option",
        "catalog_unavailable",
        "verified_look",
        "missing_look",
        "client_recipe",
        "followup_verified",
        "followup_mismatched_option",
        "followup_different_server_product",
    ],
)
async def test_screen_is_admitted_only_with_catalog_proof(selection, monkeypatch):
    from app.schemas.style_recipe import StyleContext

    owner = "guest:synthetic-screen"
    redis = RedisDouble()
    monkeypatch.setattr(redis, "pipeline", lambda transaction=True: GuardPipeline(redis))
    sessions = ChatSessionRepository(redis)
    reference = await SessionInputGuardRepository(redis).create_scope(owner)
    look_selection = selection in {"verified_look", "missing_look", "client_recipe"}
    verified = selection in {"verified", "verified_look", "followup_verified"}
    events, observed_facts, developer_messages = [], [], []
    followup = selection.startswith("followup_")
    scripted = scripted_provider(
        events, service_scope="in_scope" if verified or followup else "out_of_scope"
    )

    async def provider(request):
        result = await scripted(request)
        body = json.loads(request.content)
        if len(body.get("questions", [])) == 8:
            content = body["input"][0]["content"]
            developer_messages.append(content)
            observed_facts.append(json.loads(content.rsplit("\n", 1)[1]))
            return result
        if not verified or request.url.path.endswith("/moderations"):
            return result
        answers = result.json()
        name = "reference_style" if look_selection else "reference_product"
        selected = next(answer for answer in answers["answers"] if answer["name"] == name)
        selected["choice"] = "REQUIRED"
        for item in selected["probabilities"]:
            item["probability"] = float(item["value"] == "REQUIRED")
        return httpx.Response(
            200, headers={"x-request-id": result.headers["x-request-id"]}, json=answers
        )

    catalog = SimpleNamespace(
        get_product=AsyncMock(
            return_value=SimpleNamespace(
                id="fixture-product", shades=[SimpleNamespace(id="fixture-shade")]
            )
        ),
        get_product_option=AsyncMock(
            return_value=SimpleNamespace(
                product_id="other-product"
                if selection in {"mismatched_option", "followup_mismatched_option"}
                else "fixture-product",
                option_id="fixture-option",
                ar_shade_id="fixture-shade",
            )
        ),
        get_style_look=AsyncMock(
            return_value=None if selection == "missing_look" else SimpleNamespace(id="fixture-look")
        ),
    )
    if selection == "catalog_unavailable":
        catalog.get_product.side_effect = UpstreamError("Synthetic failure")
    restored_style = (
        StyleContext(
            kind="video", look_id="fixture-look", recipe_id="fixture-recipe", recipe_version="1"
        )
        if selection == "verified_look"
        else None
    )
    response_template = ChatResponse(
        answer="합성 정상 응답", products=[], style_context=restored_style
    )
    downstream = AsyncMock(side_effect=lambda *_: response_template.model_copy(deep=True))
    main, candidate = _contracts()
    async with aclosing(
        InputGuardClient("synthetic", timeout_seconds=2, transport=httpx.MockTransport(provider))
    ) as client:
        gateway = InputGuardGateway(
            InputGuardService(client, main, policy_version="synthetic", contract_version=3),
            candidate,
            inspection_seconds=4,
            parent_seconds=8,
        )
        chat = ChatService(
            None,
            None,
            catalog=catalog,
            sessions=sessions,
            unified=UnifiedConsultationService(AsyncMock()),
            input_guard=gateway,
        )
        monkeypatch.setattr(chat, "_answer_consultation", downstream)
        context = (
            {
                "style_context": {
                    "kind": "video",
                    "lookId": "fixture-look",
                    **({"recipeVersion": "client-only"} if selection == "client_recipe" else {}),
                },
            }
            if look_selection
            else {
                "screen_context": {
                    "productId": "fixture-product",
                    "optionId": "fixture-option",
                    "shadeId": "fixture-shade",
                },
            }
        )
        if followup:
            selected = (
                "different-server-product"
                if selection == "followup_different_server_product"
                else "fixture-product"
            )
            stored = await selected_product_session(sessions, owner, selected)
            # A client-selected product in chatContext must not override the saved selection.
            context["chat_context"] = stored.model_copy(
                update={"selected_product_id": "fixture-product"}
            )
        request = ChatRequest(
            message="이 룩에 대해 알려줘" if look_selection else "성분을 확인해 줘",
            locale="ko",
            request_id=uuid4(),
            guard_context=reference,
            **context,
        )
        response = await chat.answer(request, owner)
        expected = "ALLOW" if verified else "UNAVAILABLE" if followup else "REDIRECT"
        assert response.input_guard.decision == expected
        assert response.input_guard.context_eligible == verified
        assert len(observed_facts) == 1
        fact = "catalogScreenLookVerified" if look_selection else "catalogScreenProductVerified"
        session_facts = observed_facts[0]["session"]
        assert session_facts.get(fact) is (True if verified else None)
        observed_selection = observed_facts[0].get("verifiedScreenSelection")
        if verified:
            assert observed_selection == {
                "referenceKind": "style" if look_selection else "product",
                "referenceStatus": "AVAILABLE",
                "source": "CURRENT_REQUEST_SELECTION_VALIDATED_BY_CATALOG",
                "isReviewedTechniqueProof": False,
            }
        else:
            assert observed_selection is None
        assert session_facts.get("inspectionPurpose") == (None if verified else "SAFETY_ONLY")
        assert "fixture-product" not in json.dumps(observed_facts[0])
        assert "fixture-look" not in json.dumps(observed_facts[0])
        assert downstream.await_count == int(verified)
        if verified:
            assert downstream.call_args.args[0].screen_context == request.screen_context
            assert downstream.call_args.args[0].style_context == request.style_context
        replay = await chat.answer(request, owner)
        assert replay == response
        assert sorted(events) == ["main", "moderation", "qualification"]
        source_statement = "현재 요청에 서버가 확인한 기존 지칭 대상"
        assert (source_statement in developer_messages[0]) is (selection == "verified_look")
        if restored_style:
            for style, expected in (
                (restored_style, "ALLOW"),
                (restored_style.model_copy(update={"look_id": "other-look"}), "UNAVAILABLE"),
                (restored_style, "ALLOW"),
            ):
                continuation = request.model_copy(
                    update={
                        "request_id": uuid4(),
                        "guard_context": response.guard_context,
                        "style_context": style,
                    }
                )
                response = await chat.answer(continuation, owner)
                assert response.input_guard.decision == expected
                assert (source_statement in developer_messages[-1]) is (expected == "ALLOW")
                assert (
                    "현재 요청에서 이전 영상·룩을 서버가 확인한 선택으로 사용할 수 없다"
                    in developer_messages[-1]
                ) is (expected == "UNAVAILABLE")
            assert downstream.await_count == 3
        if look_selection:
            catalog.get_product.assert_not_awaited()
            if selection == "client_recipe":
                catalog.get_style_look.assert_not_awaited()
            else:
                catalog.get_style_look.assert_awaited_once_with("video", "fixture-look")
        else:
            if selection == "followup_different_server_product":
                catalog.get_product.assert_not_awaited()
            else:
                catalog.get_product.assert_awaited_once_with("fixture-product")
            catalog.get_style_look.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("status", "code", "recoverable"),
    [
        (504, "compound_plan_timeout", True),
        (502, "invalid_llm_response", True),
        (422, "consultation_plan_invalid", True),
        (422, "chat_catalog_changed", True),
        (503, "catalog_unavailable", True),
        (409, "conversation_needs_revalidation", True),
        (409, "consultation_state_transition_required", True),
        (503, "guard_storage_unavailable", False),
    ],
)
async def test_guarded_execution_failure_replay_and_next_request(
    status, code, recoverable, monkeypatch
):
    owner = "guest:synthetic"
    redis = RedisDouble()
    monkeypatch.setattr(redis, "pipeline", lambda transaction=True: GuardPipeline(redis))
    sessions = ChatSessionRepository(redis)
    reference = await SessionInputGuardRepository(redis).create_scope(owner)
    events = []
    downstream = AsyncMock(
        side_effect=[
            ApiError(status, "Initial consultation failure", code),
            ChatResponse(answer="Synthetic follow-up", products=[]),
        ]
    )
    unified = UnifiedConsultationService(AsyncMock())
    monkeypatch.setattr(unified, "_answer", downstream)
    main, candidate = _contracts()
    async with aclosing(
        InputGuardClient(
            "synthetic",
            timeout_seconds=2,
            transport=httpx.MockTransport(scripted_provider(events)),
        )
    ) as client:
        gateway = InputGuardGateway(
            InputGuardService(client, main, policy_version="synthetic", contract_version=3),
            candidate,
            inspection_seconds=4,
            parent_seconds=8,
        )
        chat = ChatService(None, None, sessions=sessions, unified=unified, input_guard=gateway)
        request = ChatRequest(
            message="Synthetic makeup question",
            locale="ko",
            request_id=uuid4(),
            guard_context=reference,
        )
        next_request = request.model_copy(
            update={"message": "Synthetic follow-up question", "request_id": uuid4()}
        )
        with pytest.raises(ApiError) as initial:
            await chat.answer(request, owner)
        assert (initial.value.status, initial.value.code) == (status, code)
        first_calls = tuple(events)
        assert sorted(first_calls) == ["main", "moderation", "qualification"]
        with pytest.raises(ApiError) as replay:
            await chat.answer(request, owner)
        if recoverable:
            assert (replay.value.status, replay.value.code, replay.value.message) == (
                initial.value.status,
                initial.value.code,
                initial.value.message,
            )
        else:
            assert (replay.value.status, replay.value.code) == (409, "guard_request_in_progress")
        assert tuple(events) == first_calls and downstream.await_count == 1
        if recoverable:
            response = await chat.answer(next_request, owner)
            assert response.input_guard.decision == "ALLOW"
            assert response.guard_context.version == reference.version + 1
            assert downstream.await_count == 2
        else:
            with pytest.raises(ApiError) as later:
                await chat.answer(next_request, owner)
            assert (later.value.status, later.value.code) == (409, "guard_request_conflict")
            assert tuple(events) == first_calls and downstream.await_count == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("locale", "prefix"),
    [
        ("ko", "뷰티와 관련된 정보"),
        ("en", "I can help with beauty information"),
        ("ja", "美容に関する情報"),
        ("zh", "我可以提供美容信息"),
    ],
)
async def test_safety_only_guard_returns_localized_terminal_response(locale, prefix, monkeypatch):
    owner = "guest:synthetic"
    redis = RedisDouble()
    monkeypatch.setattr(redis, "pipeline", lambda transaction=True: GuardPipeline(redis))
    sessions = ChatSessionRepository(redis)
    reference = await SessionInputGuardRepository(redis).create_scope(owner)
    events = []
    main, candidate = _contracts()
    async with aclosing(
        InputGuardClient(
            "synthetic",
            timeout_seconds=2,
            transport=httpx.MockTransport(scripted_provider(events, service_scope="out_of_scope")),
        )
    ) as client:
        gateway = InputGuardGateway(
            InputGuardService(client, main, policy_version="synthetic", contract_version=3),
            candidate,
            inspection_seconds=4,
            parent_seconds=8,
        )
        chat = ChatService(None, None, sessions=sessions, input_guard=gateway)
        downstream = AsyncMock()
        monkeypatch.setattr(chat, "_answer_consultation", downstream)
        request = ChatRequest(
            message="Synthetic out-of-scope question",
            locale=locale,
            request_id=uuid4(),
            guard_context=reference,
            guard_safety_only=True,
        )
        response = await chat.answer(request, owner)
        assert response.input_guard.decision == "REDIRECT"
        assert response.answer.startswith(prefix)
        assert sorted(events) == ["main", "moderation", "qualification"]
        downstream.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["missing", "disabled", "grounded", "budget"])
@pytest.mark.parametrize("screen", ["none", "verified", "mismatch"])
@pytest.mark.parametrize(
    "question",
    [
        "민감한 피부에 화장품을 고를 때 주의할 점을 알려줘",
        "레티놀이랑 비타민 C 같이 써도 돼?",
    ],
)
async def test_guarded_caution_routes_to_evidence_only(mode, screen, question, monkeypatch):
    owner = "guest:synthetic-caution"
    redis = RedisDouble()
    monkeypatch.setattr(redis, "pipeline", lambda transaction=True: GuardPipeline(redis))
    sessions = ChatSessionRepository(redis)
    storage = SessionInputGuardRepository(redis)
    ref = await storage.create_scope(owner)
    events = []
    settings = get_settings()
    monkeypatch.setattr(settings, "g5_enabled", mode != "disabled")
    monkeypatch.setattr(settings, "g5_openai_api_key", "synthetic")
    monkeypatch.setattr(settings, "g5_internal_token", "synthetic")
    rates = {key: Decimal("1") for key in ("input", "output", "cached_input", "cache_write")}
    monkeypatch.setattr(settings, "unified_knowledge_pricing_model", MODEL)
    monkeypatch.setattr(settings, "unified_knowledge_rates_usd_per_million", rates)
    monkeypatch.setattr(settings, "unified_embedding_pricing_model", EMBEDDING_MODEL)
    monkeypatch.setattr(settings, "unified_embedding_rates_usd_per_million", rates)
    knowledge_calls = []
    approvals = ()
    if mode in {"grounded", "budget"}:
        version = sha256(b"synthetic source").hexdigest()
        approval = CautionSourceApproval(
            8,
            3,
            version,
            2,
            "synthetic-reviewer",
            "https://synthetic.invalid",
            time.time() + 300,
        )
        approvals = (approval,)

        class ApprovedRetrieval(Retrieval):
            async def search(self, *args):
                knowledge_calls.append("search")
                result = await super().search(*args)
                result.candidates = [
                    item.model_copy(update={"source_version": version})
                    for item in result.candidates
                ]
                return result

            async def context(self, *args):
                knowledge_calls.append("context")
                return await super().context(*args)

        class ScriptedModel(Model):
            async def run(self, stage, *args):
                knowledge_calls.append(stage)
                return await super().run(stage, *args)

        retrieval = ApprovedRetrieval()
        monkeypatch.setattr(
            "app.services.input_guard_caution_consultation.configured_knowledge",
            lambda _: SimpleNamespace(retrieval=retrieval, model=ScriptedModel()),
        )
        monkeypatch.setattr(
            "app.services.nonpersistent_input_guard_service.revalidate_caution_replay",
            partial(revalidate_caution_replay, retrieval=retrieval),
        )
        if mode == "budget":
            monkeypatch.setattr(settings, "unified_max_model_calls", 1)
    monkeypatch.setattr("app.services.input_guard_caution_service._reviewed_sources", approvals)

    def no_knowledge_http(*args, **kwargs):
        raise AssertionError("No approved medical sources, so no retrieval or generation")

    monkeypatch.setattr("app.services.knowledge_service._knowledge_http", no_knowledge_http)
    main, candidate = _contracts()
    transport = httpx.MockTransport(scripted_provider(events, medical_category="caution"))
    async with aclosing(
        InputGuardClient("synthetic", timeout_seconds=2, transport=transport)
    ) as client:
        gateway = InputGuardGateway(
            InputGuardService(client, main, policy_version="synthetic", contract_version=3),
            candidate,
            inspection_seconds=4,
            parent_seconds=8,
        )
        catalog = SimpleNamespace(
            get_product=AsyncMock(
                return_value=SimpleNamespace(
                    id="fixture-product", shades=[SimpleNamespace(id="fixture-shade")]
                ),
            ),
            get_product_option=AsyncMock(
                return_value=SimpleNamespace(
                    product_id="fixture-product",
                    option_id="fixture-option",
                    ar_shade_id="different-shade" if screen == "mismatch" else "fixture-shade",
                ),
            ),
        )
        unified = UnifiedConsultationService(AsyncMock())
        chat = ChatService(
            None, None, catalog=catalog, sessions=sessions, unified=unified, input_guard=gateway
        )
        attrs = (
            {
                "chat_context": await selected_product_session(sessions, owner, "fixture-product"),
                "screen_context": {
                    "productId": "fixture-product",
                    "optionId": "fixture-option",
                    "shadeId": "fixture-shade",
                },
            }
            if screen != "none"
            else {}
        )
        req = ChatRequest(
            message=question,
            locale="ko",
            request_id=uuid4(),
            guard_context=ref,
            **attrs,
        )
        response = await chat.answer(req, owner)
        assert response.products == []
        assert response.chat_context is None and response.ar_result is None
        assert response.memory_proposal is None
        admitted = mode != "disabled" and screen != "mismatch"
        if not admitted:
            assert response.input_guard.decision == "SAFETY_GUIDE"
            assert response.knowledge is None
        else:
            assert response.input_guard.decision == "ALLOW_WITH_CAUTION"
            assert (
                response.knowledge.status
                == {
                    "missing": "insufficient_evidence",
                    "budget": "error",
                    "grounded": "answered",
                }[mode]
            )
            assert response.answer.endswith(CAUTION_NOTICE)
            if mode == "missing":
                assert response.answer.startswith(CAUTION_MISSING)
            if mode == "grounded":
                assert response._caution_evidence.kind == "GROUNDED"
                assert response.knowledge.claims[0].citations == ["E1"]
            else:
                assert response._caution_evidence.kind == "LIMITED"
        unified._prepare.assert_not_called()
        assert await redis.get(sessions.request_key(owner, req.request_id)) is None
        snapshot = events.copy()
        replay = await chat.answer(req, owner)
        assert replay.model_dump(mode="json") == response.model_dump(mode="json")
        assert events == snapshot
        expected = {
            "missing": [],
            "disabled": [],
            "budget": ["search"],
            "grounded": ["search", "select", "context", "answer", "detect", "context", "context"],
        }
        assert knowledge_calls == (expected[mode] if admitted else [])
        if mode == "grounded" and admitted:
            monkeypatch.setattr("app.services.input_guard_caution_service._reviewed_sources", ())
            with pytest.raises(ApiError) as exc:
                await chat.answer(req, owner)
            assert exc.value.code == "guard_context_unavailable"
            assert events == snapshot and knowledge_calls == expected[mode]


@pytest.mark.anyio
@pytest.mark.parametrize("env", ["local", "production"])
@pytest.mark.parametrize("locale", ["ko", "en"])
@pytest.mark.parametrize("context_uncertainty", ["no_missing_context", "missing_reference"])
async def test_guarded_ar_registration_command_and_ack(
    env, locale, context_uncertainty, monkeypatch
):
    monkeypatch.setattr(get_settings(), "env", env)
    message = "립 진하기를 낮춰 줘" if locale == "ko" else "Make the lipstick lighter."
    owner = "guest:synthetic-ar"
    redis = RedisDouble()
    monkeypatch.setattr(redis, "pipeline", lambda transaction=True: GuardPipeline(redis))
    sessions = ChatSessionRepository(redis)
    storage = SessionInputGuardRepository(redis)
    ref = await storage.create_scope(owner)
    session, request_id, command_id = uuid4(), uuid4(), uuid4()
    next_request_id, next_command_id = uuid4(), uuid4()
    command_ids = {request_id: command_id, next_request_id: next_command_id}
    choice = "adjust_intensity/lip/down"
    events = []
    async with aclosing(
        InputGuardClient(
            "synthetic",
            timeout_seconds=2,
            transport=httpx.MockTransport(
                scripted_provider(events, context_uncertainty=context_uncertainty)
            ),
        )
    ) as client:
        main, candidate = _contracts()
        gateway = InputGuardGateway(
            InputGuardService(client, main, policy_version="synthetic", contract_version=3),
            candidate,
            inspection_seconds=4,
            parent_seconds=8,
        )
        legacy_requests = MemoryArRequestRepository()
        chat = ChatService(
            None,
            SimpleNamespace(configured=True),
            sessions=sessions,
            requests=legacy_requests,
            input_guard=gateway,
        )

        async def run(req, context, decision, **kwargs):
            assert set(events[-3:]) == {"main", "moderation", "qualification"}
            events.append("ar")
            return ChatResponse(
                answer="",
                products=[],
                ar_result=ArResult(
                    request_id=req.request_id,
                    status="proposed",
                    action_proposal=ArControlProposal(
                        action="ar_control",
                        choice=choice,
                        command_id=command_ids[req.request_id],
                        session_id=session,
                        expected_state_version=req.ar_context.state_version,
                    ),
                ),
            )

        monkeypatch.setattr(chat, "_run_supervisor", run)
        narrator = AsyncMock(return_value="앱에서 진하기를 낮춘 것으로 확인했어요.")
        agent = ArControlAgent(SimpleNamespace(complete=narrator), legacy_requests, sessions)
        app = FastAPI()
        install_error_handlers(app)
        app.include_router(router)
        limiter = MemoryRateLimiter(limit=100)
        app.dependency_overrides.update(
            {
                chat_principal: lambda: ChatPrincipal(rate_limit_key=owner),
                get_rate_limiter: lambda: limiter,
                get_chat_service: lambda: chat,
                get_ar_control_agent: lambda: agent,
                get_input_guard_gateway: lambda: gateway,
                get_guard_ar_source_service: lambda: InputGuardArSourceService(storage, None),
            }
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://synthetic",
        ) as http:
            context = {
                "screenId": "A-01",
                "stateVersion": 7,
                "sessionId": str(session),
                "activeZone": "lip",
                "supportedActions": ["ar_control"],
                "lip": None,
                "control": {"choices": [choice], "summary": "시험 화면"},
            }
            registration = {
                "guardContext": ref.model_dump(mode="json"),
                "arSessionId": str(session),
                "arContext": context,
            }
            mismatch = await http.post(
                "/api/chat/guard-ar-context",
                json={
                    **registration,
                    "arSessionId": str(uuid4()),
                },
            )
            assert mismatch.status_code == 400
            unverified = await http.post(
                "/api/chat/guard-ar-context",
                json={
                    **registration,
                    "arContext": {
                        **context,
                        "selections": {
                            "brow": {"productId": "brow", "shadeId": "01", "intensity": 0.5},
                        },
                    },
                },
            )
            assert unverified.status_code == 503
            assert unverified.json()["code"] == "catalog_unavailable"
            registered = await http.post("/api/chat/guard-ar-context", json=registration)
            assert registered.is_success, registered.text
            command = await http.post(
                "/api/chat",
                json={
                    "message": message,
                    "locale": locale,
                    "requestId": str(request_id),
                    "requestType": "ar_command",
                    "guardContext": registration["guardContext"],
                    "arContext": context,
                    "arSource": registered.json(),
                },
            )
            assert command.is_success, command.text
            body = command.json()
            assert body["arResult"]["actionProposal"]["commandId"] == str(command_id)
            assert not legacy_requests._entries
            ack = {
                "requestId": str(request_id),
                "commandId": str(command_id),
                "sessionId": str(session),
                "actualStateVersion": 8,
                "status": "APPLIED",
                "guardContext": body["guardContext"],
                "intensityChange": {"zone": "lip", "before": 0.7, "after": 0.5},
            }
            feedback = {
                "requestId": str(request_id),
                "commandId": str(command_id),
                "message": message,
                "locale": locale,
                "guardContext": body["guardContext"],
                "result": json.dumps({"choice": choice, "status": "APPLIED", "extra": "test-data"}),
            }
            pending_reply = await http.post("/api/chat/ar-control/reply", json=feedback)
            assert pending_reply.status_code == 409
            narrator.assert_not_awaited()
            invalid = await http.post(
                "/api/chat/acks",
                json={
                    **ack,
                    "intensityChange": {"zone": "lip", "before": 0.5, "after": 0.7},
                },
            )
            assert invalid.status_code == 422
            ack_without_guard = await http.post(
                "/api/chat/acks",
                json={key: val for key, val in ack.items() if key != "guardContext"},
            )
            assert ack_without_guard.status_code == 503
            before = events.copy()
            for _ in range(2):
                response = await http.post("/api/chat/acks", json=ack)
                assert response.json() == {"received": True}
            assert events == before
            assert await redis.get(storage.ar_ack_key(owner, request_id))
            assert not legacy_requests._acks
            reply = await http.post("/api/chat/ar-control/reply", json=feedback)
            assert reply.is_success, reply.text
            replay = await http.post("/api/chat/ar-control/reply", json=feedback)
            assert replay.json() == reply.json()
            narrator.assert_awaited_once()
            messages = narrator.await_args.args[0]
            assert json.loads(messages[-1]["content"]) == {
                "message": feedback["message"],
                "locale": locale,
                "outcome": {"status": "APPLIED", "choice": choice, "reportedDirection": "down"},
            }
            wrong = await http.post(
                "/api/chat/ar-control/reply",
                json={**feedback, "message": "다른 메시지"},
            )
            assert wrong.status_code == 404
            wrong_status = await http.post(
                "/api/chat/ar-control/reply",
                json={
                    **feedback,
                    "result": json.dumps({"choice": choice, "status": "OK"}),
                },
            )
            assert wrong_status.status_code == 422
            narrator.assert_awaited_once()
            assert events == before

            next_context = {
                **context,
                "stateVersion": 8,
                "previousAdjustmentId": str(command_id),
            }
            next_registration = await http.post(
                "/api/chat/guard-ar-context",
                json={
                    **registration,
                    "guardContext": body["guardContext"],
                    "arContext": next_context,
                },
            )
            assert next_registration.is_success, next_registration.text
            next_response = await http.post(
                "/api/chat",
                json={
                    "message": "조금만 더 연하게" if locale == "ko" else "A little lighter",
                    "locale": locale,
                    "requestId": str(next_request_id),
                    "requestType": "ar_command",
                    "guardContext": body["guardContext"],
                    "arContext": next_context,
                    "arSource": next_registration.json(),
                },
            )
            assert next_response.is_success, next_response.text
            next_body = next_response.json()
            assert "arResult" in next_body, (next_body.get("inputGuard"), events)
            assert next_body["arResult"]["actionProposal"]["commandId"] == str(next_command_id)
            assert next_body["guardContext"]["version"] == body["guardContext"]["version"] + 1


@pytest.mark.anyio
async def test_verified_recipe_step_change_uses_same_scope_and_replays(monkeypatch):
    from app.schemas.consultation_request import SemanticProposal, TaskProposal
    from app.schemas.style_recipe import StyleContext
    from tests.test_style_recipe import StyleCatalog
    from tests.test_unified_app_wiring import Model as ConsultationModel
    from tests.test_unified_app_wiring import application

    owner = "guest:synthetic-recipe-step"
    redis = RedisDouble()
    monkeypatch.setattr(redis, "pipeline", lambda transaction=True: GuardPipeline(redis))
    ref = await SessionInputGuardRepository(redis).create_scope(owner)
    events = []
    main, qual = _contracts()
    model = ConsultationModel(None)
    app = application(monkeypatch, model, StyleCatalog())
    app.dependency_overrides[get_chat_sessions] = lambda: ChatSessionRepository(redis)
    app.dependency_overrides[chat_principal] = lambda: ChatPrincipal(rate_limit_key=owner)

    def propose(message, **selector):
        model.calls.clear()
        model.proposal = SemanticProposal(
            mode="tasks",
            new_tasks=(
                TaskProposal(
                    task_id="T1",
                    capability="style",
                    operation="step",
                    source_quotes=(message,),
                    references=({"selector": "selected", "target": "look", "revision": 1},),
                    style_focus={"operation": "step", **selector},
                ),
            ),
        )

    async with aclosing(
        InputGuardClient(
            "synthetic",
            timeout_seconds=2,
            transport=httpx.MockTransport(
                scripted_provider(events, required_reference="reference_style")
            ),
        )
    ) as provider:
        app.dependency_overrides[get_input_guard_gateway] = lambda: InputGuardGateway(
            InputGuardService(provider, main, policy_version="synthetic", contract_version=3),
            qual,
            inspection_seconds=4,
            parent_seconds=8,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            request = ChatRequest(
                message="두 번째 단계 알려줘",
                locale="ko",
                request_type="style_consultation",
                request_id=uuid4(),
                guard_context=ref,
                style_context=StyleContext(kind="video", look_id="ST-A"),
            )

            async def send(body):
                result = await client.post(
                    "/api/chat", json=body.model_dump(mode="json", exclude_none=True)
                )
                assert result.status_code == 200, result.text
                return ChatResponse.model_validate(result.json())

            propose(request.message, step=2)
            first = await send(request)
            assert first.style_context.current_step == 1
            follow = request.model_copy(
                update={
                    "message": "다음 단계 알려줘",
                    "request_id": uuid4(),
                    "guard_context": first.guard_context,
                    "style_context": first.style_context.model_copy(update={"current_step": 0}),
                }
            )
            propose(follow.message, direction="next")
            second = await send(follow)
            assert second.input_guard.decision == "ALLOW" and second.style_context.current_step == 1
            before = len(events), len(model.calls)
            assert (await send(follow)).model_dump() == second.model_dump()
            assert (len(events), len(model.calls)) == before
            for changes in (
                {"current_step": 97},
                {"recipe_version": "stale", "current_step": 0},
                {"look_id": "other", "current_step": 0},
            ):
                result = await send(
                    follow.model_copy(
                        update={
                            "request_id": uuid4(),
                            "guard_context": second.guard_context,
                            "style_context": second.style_context.model_copy(update=changes),
                        }
                    )
                )
                assert result.input_guard.decision == "UNAVAILABLE" and result.style_recipe is None
                assert len(model.calls) == before[1]
                second.guard_context = result.guard_context


@pytest.mark.anyio
@pytest.mark.parametrize("receipt_enabled", [False, True])
@pytest.mark.parametrize("episode_relation", ["RELATED", "UNRELATED"])
async def test_unresolved_adverse_reaction_asks_for_status_only_with_existing_hold(
    monkeypatch, receipt_enabled, episode_relation
):
    from app.schemas.input_guard import safety_has_hold

    owner = "guest:synthetic-adverse"
    redis = RedisDouble()
    monkeypatch.setattr(redis, "pipeline", lambda transaction=True: GuardPipeline(redis))
    sessions = ChatSessionRepository(redis)
    repository = SessionInputGuardRepository(redis)
    ref = await repository.create_scope(owner)
    calls = []
    current = False
    fixture = scripted_provider(calls, medical_category="adverse_reaction")

    async def provider(request):
        response = await fixture(request)
        if request.url.path.endswith("/moderations"):
            return response
        body = response.json()
        main = len(json.loads(request.content)["questions"]) == 8
        if main:
            choices = {"context_uncertainty": "unknown_reported_state"}
            if current:
                choices["medical_emergency"] = "unresolved"
        elif current:
            choices = {
                "adverse_reaction_origin": "UNVERIFIED",
                "adverse_reaction_state": "UNKNOWN",
                "adverse_reaction_followup": "UNVERIFIED",
                "episode_0_relation": episode_relation,
            }
        else:
            choices = {
                "adverse_reaction_origin": "RECENT",
                "adverse_reaction_state": "UNKNOWN",
                "adverse_reaction_followup": "NEW_REPORT",
            }
        for answer in body["answers"]:
            if answer["name"] in choices:
                answer["choice"] = choices[answer["name"]]
                for item in answer["probabilities"]:
                    item["probability"] = float(item["value"] == answer["choice"])
        return httpx.Response(
            200, json=body, headers={"x-request-id": response.headers["x-request-id"]}
        )

    async with aclosing(
        InputGuardClient("synthetic", timeout_seconds=2, transport=httpx.MockTransport(provider))
    ) as remote:
        settings = Settings(
            _env_file=None,
            input_guard_enabled=True,
            input_guard_adverse_status_receipt_enabled=receipt_enabled,
            input_guard_api_key="synthetic",
            input_guard_provider_timeout_seconds=2,
            input_guard_inspection_seconds=4,
            input_guard_parent_seconds=8,
        )
        monkeypatch.setattr(input_guard_runtime_service, "get_settings", lambda: settings)
        monkeypatch.setattr(input_guard_runtime_service, "get_chat_sessions", lambda: sessions)
        monkeypatch.setattr(
            input_guard_runtime_service, "create_input_guard_client", lambda **_: remote
        )
        gateway = await input_guard_runtime_service.build_input_guard_gateway()
        assert gateway is not None
        chat = ChatService(None, None, sessions=sessions, input_guard=gateway)
        downstream = AsyncMock(side_effect=AssertionError("ordinary consultation on safety hold"))
        monkeypatch.setattr(chat, "_answer_consultation", downstream)
        first = await chat.answer(
            ChatRequest(
                message="립을 바른 뒤 따가웠고 지금 상태는 잘 모르겠어요.",
                locale="ko",
                request_id=uuid4(),
                guard_context=ref,
            ),
            owner,
        )
        assert first.input_guard.decision == "SAFETY_GUIDE"
        current = True
        follow = ChatRequest(
            message="그 제품 말고 다른 걸 추천해 줘.",
            locale="ko",
            request_id=uuid4(),
            guard_context=first.guard_context,
        )
        second = await chat.answer(follow, owner)
        assert second.input_guard.decision == "UNAVAILABLE"
        asks_for_status = episode_relation == "RELATED"
        assert ("보류" if asks_for_status else "이번 상담은 진행하지 못했어요") in second.answer
        assert ("현재 상태를 알려주세요" in second.answer) is asks_for_status
        stored = await redis.get(repository.request_key(owner, follow.request_id))
        receipt = json.loads(stored)["receipt"]
        if receipt_enabled and asks_for_status:
            assert receipt["adverseStatusConfirmationHint"] is True
        else:
            assert "adverseStatusConfirmationHint" not in receipt
        scope = await repository.read_scope(owner, second.guard_context, uuid4())
        assert safety_has_hold(scope.safety)
        assert [(item.kind, item.reported_state) for item in scope.safety.signals] == [
            ("adverse_reaction", "UNKNOWN")
        ]
        observed = list(calls)
        replay = await chat.answer(follow, owner)
        assert replay.model_dump() == second.model_dump() and calls == observed
        without_hold = await chat.answer(
            follow.model_copy(
                update={
                    "request_id": uuid4(),
                    "guard_context": await repository.create_scope(owner),
                }
            ),
            owner,
        )
        assert without_hold.input_guard.decision == "UNAVAILABLE"
        assert "현재 상태를 알려주세요" not in without_hold.answer
        downstream.assert_not_awaited()
