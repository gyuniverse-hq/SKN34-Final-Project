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
)
from app.services import input_guard_runtime_service
from app.services.ar_control_service import ArControlAgent, get_ar_control_agent
from app.services.chat_service import ChatService, get_chat_service
from app.services.input_guard_ar_source_service import (
    InputGuardArSourceService,
    get_guard_ar_source_service,
)
from app.services.input_guard_caution_replay_service import revalidate_caution_replay
from app.services.input_guard_caution_service import CAUTION_NOTICE, CautionSourceApproval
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


def scripted_provider(
    events,
    medical_category="general",
    *,
    service_scope="in_scope",
    required_reference=None,
    context_uncertainty="no_missing_context",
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
                        "context_uncertainty": context_uncertainty,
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
@pytest.mark.parametrize(
    ("safety_only", "commit_at"),
    [(False, None), (True, None), (False, "inspection_deadline"), (False, "execution_deadline")],
)
async def test_guard_precedes_unified_and_replays(safety_only, commit_at, monkeypatch):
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
            facts = json.loads(payload["input"][0]["content"].split("\n", 1)[1])
            verified_sizes.append(facts["session"].get("verifiedPreviousProductListSize"))
        return result

    async def downstream(req, principal, *, pending=None):
        assert set(events[-3:]) == {"main", "moderation", "qualification"}
        assert principal == owner and req._server_history
        events.append("unified")
        return ChatResponse(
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
            ),
        )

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
        chat = ChatService(None, None, sessions=sessions, unified=unified, input_guard=gateway)
        req = ChatRequest(
            message="메이크업 순서를 알려줘",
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
        if not safety_only:
            legacy = AsyncMock(return_value=ChatResponse(answer="Synthetic follow-up", products=[]))
            monkeypatch.setattr(chat, "_answer_session", legacy)
            next_request = ChatRequest(
                message="그중 토너는?",
                locale="ko",
                request_id=uuid4(),
                guard_context=response.guard_context,
                chat_context=response.chat_context,
            )
            followup = await chat.answer(next_request, owner)
            assert followup.input_guard.decision == "ALLOW"
            assert verified_sizes == [None, 1]
            legacy.assert_awaited_once()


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
    ("medical_category", "required_reference", "asks_for_product"),
    [
        ("general", "reference_product", True),
        ("general", "reference_style", False),
        ("caution", "reference_product", False),
    ],
)
async def test_conflicting_missing_product_reference_returns_nonexecuting_hint_and_replays(
    monkeypatch, medical_category, required_reference, asks_for_product
):
    owner = "guest:synthetic-product-reference"
    redis = RedisDouble()
    monkeypatch.setattr(redis, "pipeline", lambda transaction=True: GuardPipeline(redis))
    storage = SessionInputGuardRepository(redis)
    context = await storage.create_scope(owner)
    events = []
    downstream = AsyncMock()
    unified = UnifiedConsultationService(AsyncMock())
    monkeypatch.setattr(unified, "_answer", downstream)
    main, candidate = _contracts()

    async with aclosing(
        InputGuardClient(
            "synthetic",
            timeout_seconds=2,
            transport=httpx.MockTransport(
                scripted_provider(events, medical_category, required_reference=required_reference)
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
            message="같은 브랜드에서 세 가지 알려줘",
            locale="ko",
            request_id=uuid4(),
            guard_context=context,
        )
        response = await chat.answer(req, owner)
        before = events.copy()
        replay = await chat.answer(req, owner)

    assert response.input_guard.decision == "UNAVAILABLE"
    assert response.input_guard.context_eligible is False
    assert response.products == [] and response.memory_proposal is None
    if asks_for_product:
        assert response.answer == "어느 브랜드나 상품을 기준으로 찾아볼까요?"
    else:
        assert "잠시 후 다시 시도" in response.answer
    assert set(before) == {"main", "moderation", "qualification"} and events == before
    assert replay.model_dump(mode="json") == response.model_dump(mode="json")
    downstream.assert_not_awaited()


@pytest.mark.anyio
async def test_guarded_style_search_keeps_catalog_candidates_and_conditions(monkeypatch):
    from app.schemas.style_recipe import StyleCandidate, StyleCondition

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
async def test_guarded_caution_routes_to_evidence_only(mode, screen, monkeypatch):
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
            message="민감한 피부에 화장품을 고를 때 주의할 점을 알려줘",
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
