"""Cross-arm safety checks with scripted semantics and local storage doubles only."""

import asyncio
import json
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.core.config import get_settings
from app.core.errors import ApiError
from app.repositories.chat_session_repository import ChatSessionRepository
from app.schemas.catalog import CatalogIngredients
from app.schemas.chat import BeautyContext, BeautyFilters, ChatResponse
from app.schemas.consultation_request import (
    CanonicalRequestState,
    ResultSetReference,
    SemanticProposal,
)
from app.schemas.specialist_read import NativeReadContext
from app.schemas.supervisor import ToolResult
from app.services.chat_session_service import load_session_scope, store_session_reply
from app.services.consultation_ab_service import ABReadConnector
from app.services.conversation_context import (
    display_payload,
    read_context,
    restore_response,
    updated_context,
)
from app.services.specialist_read_runtime import SpecialistRuntime
from tests.test_beauty_consultation import product
from tests.test_chat_session_service import access
from tests.test_chat_sessions import RedisDouble
from tests.test_common_specialist_contracts import option_result
from tests.test_consultation_ab_service import OWNER, preparation, request
from tests.test_consultation_ab_service import connected as ab_connected
from tests.test_consultation_execution_contract import no_network as no_network
from tests.test_consultation_execution_contract import task
from tests.test_ingredient_consultation import evidence
from tests.test_specialist_read_boundary import ref, selected_product
from tests.test_unified_consultation_service import (
    SemanticModel,
    connected,
    displayed_products,
    proposed,
)

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("no_network")]


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def flags(monkeypatch):
    monkeypatch.setattr(get_settings(), "g8_enabled", True)
    monkeypatch.setattr(get_settings(), "g5_enabled", True)
    monkeypatch.setattr(get_settings(), "g1_supervisor_enabled", False)


def mismatched_packet(packet, mismatch):
    scope = packet.authority.scope
    if mismatch == "budget_request":
        budget = preparation(request()).budget
        return replace(packet, budget=budget)
    changes = {
        "request": {"request_id": uuid4()},
        "conversation": {"conversation_id": uuid4()},
        "conversation_version": {"conversation_version": 2},
        "plan": {"plan_id": uuid4()},
        "plan_version": {"plan_version": scope.plan_version + 1},
        "fresh_plan_version": {"plan_version": 2},
    }[mismatch]
    return replace(packet, authority=replace(packet.authority, scope=replace(scope, **changes)))


@pytest.mark.parametrize("arm", ["AB", "UNIFIED"])
@pytest.mark.parametrize(
    "mismatch",
    [
        "budget_request",
        "request",
        "conversation",
        "conversation_version",
        "plan",
        "plan_version",
        "fresh_plan_version",
    ],
)
async def test_scope_mismatch_stops_before_semantics_tools_or_budget_reservation(arm, mismatch):
    persistent = mismatch in {"conversation", "conversation_version"}
    req = (
        request(conversation_id=uuid4(), expected_conversation_version=0)
        if persistent
        else request()
    )
    # Normal chat can omit the public id; here the server has explicitly assigned one.
    req.request_id = uuid4()
    principal = "user:fixture" if persistent else OWNER
    if persistent:
        req._g7_execution = SimpleNamespace(
            owner_id="fixture",
            conversation_id=req.conversation_id,
            request_id=req.request_id,
            check_active=AsyncMock(),
        )
    state = (
        CanonicalRequestState()
        if mismatch == "fresh_plan_version"
        else CanonicalRequestState(plan_id=uuid4(), version=3)
    )
    direct = SemanticProposal(mode="direct", answer="scripted answer")
    model, catalog = SemanticModel(direct), AsyncMock()
    if arm == "UNIFIED":
        service, events, packets = connected(
            model,
            state=state,
            runtime=SpecialistRuntime(catalog=catalog),
            mutate_packet=lambda packet: mismatched_packet(packet, mismatch),
        )

        async def run():
            return await service.answer(req, principal)
    else:
        packets, events = [], []

        def source(incoming, boundary, capability):
            packet = mismatched_packet(
                preparation(
                    incoming,
                    state=state,
                    proposal=direct,
                    principal=principal,
                    runtime=SpecialistRuntime(g7_execution=incoming._g7_execution),
                ),
                mismatch,
            )
            packets.append(packet)
            return packet

        connector = ABReadConnector(source, observe=events.append)

        async def run():
            return await connector.answer(req, principal, "single")

    with pytest.raises(ApiError) as caught:
        await run()
    assert caught.value.code == "consultation_plan_invalid"
    assert model.calls == [] and catalog.mock_calls == []
    assert packets[0].budget.snapshot().calls == 0
    assert events[-1].rejection_code == arm.lower() + "_request_scope_mismatch"


async def seeded_session():
    redis = RedisDouble()
    repo = ChatSessionRepository(redis)
    req = request(request_type="beauty_consultation")
    loaded = await load_session_scope(req, OWNER, repo, owner_access=access)
    response = ChatResponse(
        answer="synthetic seed",
        products=[],
        chat_context=BeautyContext(
            issued_at=0,
            filters=BeautyFilters(),
            candidate_ids=["p1", "p2"],
            scope_ids=["p1", "p2"],
            selected_product_id="p1",
        ),
    )
    response.tool_result = ToolResult(tool="beauty", status="success")
    response = await store_session_reply(
        req,
        OWNER,
        repo,
        None,
        None,
        response,
        loaded.request_id,
        loaded.fingerprint,
        None,
        next_pending=None,
        renewed=True,
        owner_access=access,
    )
    return redis, repo, response.chat_context


def price_service(arm, repo, *, repeats=1):
    canonical = displayed_products()
    proposed_price = proposed(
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
    # The requested second card is p2, while the selected product remains p1.
    model, catalog = SemanticModel(*([proposed_price] * repeats)), AsyncMock()
    catalog.get_product.return_value = option_result(("first", "second")).products[1]
    if arm == "UNIFIED":
        service, _, _ = connected(
            model,
            state=canonical,
            runtime=SpecialistRuntime(catalog=catalog),
            sessions=repo,
            contexts=lambda req: {
                "T1": NativeReadContext(
                    product=req.chat_context.model_copy(deep=True, update={"session": None})
                )
            },
        )
    else:
        service, _, _, _ = ab_connected(
            lambda req: preparation(
                req,
                "product",
                "price",
                state=canonical,
                proposal=proposed_price,
                context=NativeReadContext(
                    product=req.chat_context.model_copy(deep=True, update={"session": None})
                ),
                runtime=SpecialistRuntime(catalog=catalog),
            ),
            boundary="session",
            sessions=repo,
        )
    return service, model, catalog


@pytest.mark.parametrize("arm", ["AB", "UNIFIED"])
@pytest.mark.parametrize("fault", ["owner", "token", "version", "result_set"])
async def test_native_session_authorization_precedes_semantics_and_tools(arm, fault, monkeypatch):
    monkeypatch.setattr("app.services.chat_service.legacy_owner_access", access)
    redis, repo, context = await seeded_session()
    service, model, catalog = price_service(arm, repo)
    req = request(request_type="beauty_consultation", chat_context=context.model_copy(deep=True))
    principal = "guest:other" if fault == "owner" else OWNER
    ref = req.chat_context.session
    if fault == "token":
        ref.session_token = "wrong-token"
    elif fault == "version":
        ref.state_version += 1
    elif fault == "result_set":
        ref.result_set_id = uuid4()
    with pytest.raises(ApiError) as caught:
        await service.answer(req, principal)
    assert caught.value.code == (
        "chat_session_forbidden" if fault in {"owner", "token"} else "chat_session_conflict"
    )
    assert redis.writes == 1 and model.calls == [] and catalog.mock_calls == []


@pytest.mark.parametrize("arm", ["AB", "UNIFIED"])
@pytest.mark.parametrize("lost_ack", [False, True])
async def test_native_retry_preserves_order_and_never_reexecutes_or_duplicates_store(
    arm, lost_ack, monkeypatch
):
    monkeypatch.setattr("app.services.chat_service.legacy_owner_access", access)
    redis, repo, context = await seeded_session()
    service, model, catalog = price_service(arm, repo)
    req = request(request_type="beauty_consultation", chat_context=context)
    redis.fail_after_write = lost_ack
    if lost_ack:
        with pytest.raises(ApiError) as caught:
            await service.answer(req, OWNER)
        assert caught.value.code == "chat_session_unavailable"
    else:
        await service.answer(req, OWNER)
    redis.fail_after_write = False
    reply = await service.answer(req.model_copy(deep=True), OWNER)
    assert reply.chat_context.candidate_ids == ["p1", "p2"]
    assert reply.chat_context.selected_product_id == "p1"
    assert catalog.get_product.call_args.args == ("p2",)
    assert redis.writes == 2 and catalog.get_product.await_count == 1
    assert len(model.calls) == (1 if arm == "UNIFIED" else 0)
    stored = await repo.load(OWNER, reply.chat_context.session)
    assert stored.context.session is None
    # Public display and durable v1 context exclude runtime/private execution metadata.
    raw = {"schemaVersion": 1}
    original = dict(raw)
    saved = updated_context(raw, reply)
    assert raw == original and read_context(saved).schema_version == 1
    assert saved["product"]["historicalCandidateRefs"] == ["p1", "p2"]
    public = json.dumps(saved) + json.dumps(display_payload(reply))
    serialized = public + stored.model_dump_json()
    for private in (
        "_specialist_read_result",
        "allowed_reads",
        "execution_scope_fingerprint",
    ):
        assert private not in serialized
    assert "tokenHash" not in public and "sessionToken" not in public
    restored = restore_response(reply.answer, display_payload(reply))
    assert restored.products == reply.products
    assert restored.chat_context is None or restored.chat_context.session is None
    changed = req.model_copy(deep=True, update={"message": "different retry body"})
    with pytest.raises(ApiError) as caught:
        await service.answer(changed, OWNER)
    assert caught.value.code == "chat_request_conflict"
    assert catalog.get_product.await_count == 1 and redis.writes == 2


@pytest.mark.parametrize("arm", ["AB", "UNIFIED"])
async def test_native_concurrent_requests_have_one_cas_winner(arm, monkeypatch):
    monkeypatch.setattr("app.services.chat_service.legacy_owner_access", access)
    redis, repo, context = await seeded_session()
    service, model, catalog = price_service(arm, repo, repeats=2)
    barrier = asyncio.Barrier(2)

    async def read_product(*args):
        await barrier.wait()
        return option_result(("first", "second")).products[1]

    catalog.get_product.side_effect = read_product
    requests = [request(request_type="beauty_consultation", chat_context=context) for _ in range(2)]
    async with asyncio.timeout(3):
        results = await asyncio.gather(
            *(service.answer(req, OWNER) for req in requests), return_exceptions=True
        )
    assert sum(isinstance(result, ChatResponse) for result in results) == 1
    errors = [result for result in results if isinstance(result, ApiError)]
    assert len(errors) == 1 and errors[0].code == "chat_session_conflict"
    assert redis.writes == 2 and catalog.get_product.await_count == 2
    assert len(model.calls) == (2 if arm == "UNIFIED" else 0)


@pytest.mark.parametrize("arm", ["AB", "UNIFIED"])
async def test_g7_revocation_after_first_read_stops_next_tool_and_storage(arm):
    req = request(conversation_id=uuid4(), expected_conversation_version=0)
    active = [True]

    async def check_active():
        if not active[0]:
            raise ApiError(409, "synthetic consent/delete revocation", "request_interrupted")

    req._g7_execution = SimpleNamespace(
        owner_id="fixture",
        conversation_id=req.conversation_id,
        request_id=req.request_id,
        check_active=check_active,
    )
    catalog, redis = AsyncMock(), RedisDouble()
    repo = ChatSessionRepository(redis)

    async def first_read(*args):
        active[0] = False
        return product("a", 12000)

    catalog.get_product.side_effect = first_read
    catalog.get_ingredients.return_value = CatalogIngredients.model_validate(evidence(name="향료"))
    canonical = CanonicalRequestState(**selected_product("a", "a-03"))
    proposal = proposed(task("product", "ingredient_check", "T1", references=(ref(),)))
    model = SemanticModel(proposal)
    if arm == "UNIFIED":
        service, _, _ = connected(
            model, state=canonical, runtime=SpecialistRuntime(catalog=catalog), sessions=repo
        )
    else:
        service, _, _, _ = ab_connected(
            lambda incoming: preparation(
                incoming,
                "product",
                "ingredient_check",
                state=canonical,
                proposal=proposal,
                principal="user:fixture",
                runtime=SpecialistRuntime(catalog=catalog, g7_execution=req._g7_execution),
            ),
            sessions=repo,
        )
    with pytest.raises(ApiError) as caught:
        await service.answer(req, "user:fixture")
    assert caught.value.code == "request_interrupted"
    assert catalog.get_product.await_count == 1 and redis.writes == 0
    catalog.get_ingredients.assert_not_awaited()


async def test_native_repository_rejects_expiry_before_any_restoration():
    redis, repo, context = await seeded_session()
    ref = context.session
    stored = await repo.load(OWNER, ref)
    stored.expires_at = int(time.time()) - 1
    redis.rows[repo.key(ref.session_id)] = (stored.model_dump_json(), time.time() + 60)
    with pytest.raises(ApiError) as caught:
        await repo.load(OWNER, ref)
    assert caught.value.code == "chat_session_expired" and redis.writes == 1


@pytest.mark.parametrize("fault", ["owner", "token", "version", "result_set"])
@pytest.mark.parametrize("minimal_context", [False, True])
async def test_legacy_compatibility_checks_session_before_any_legacy_execution(
    fault, minimal_context, monkeypatch
):
    monkeypatch.setattr("app.services.chat_service.legacy_owner_access", access)
    _, repo, context = await seeded_session()
    service, model, catalog = price_service("UNIFIED", repo)
    legacy = AsyncMock(return_value=ChatResponse(answer="must not run", products=[]))
    monkeypatch.setattr(service, "_answer", legacy)
    context.filters.max_price_krw = 20000
    if minimal_context:
        context.filters = BeautyFilters()
    req = request(request_type="beauty_consultation", chat_context=context)
    principal = "guest:other" if fault == "owner" else OWNER
    if fault == "token":
        context.session.session_token = "wrong"
    elif fault == "version":
        context.session.state_version += 1
    elif fault == "result_set":
        context.session.result_set_id = uuid4()
    with pytest.raises(ApiError) as caught:
        await service.answer(req, principal)
    assert caught.value.code == (
        "chat_session_forbidden" if fault in {"owner", "token"} else "chat_session_conflict"
    )
    legacy.assert_not_awaited()
    assert not model.calls and not catalog.mock_calls


@pytest.mark.parametrize("failure", ["consultation_plan_invalid", "consultation_budget_exceeded"])
async def test_unified_failure_never_downgrades_or_reexecutes_in_legacy(failure, monkeypatch):
    from app.services.chat_service import ChatService

    unified = SimpleNamespace(answer=AsyncMock(side_effect=ApiError(422, "fixture", failure)))
    service = ChatService(None, SimpleNamespace(configured=True), unified=unified)
    legacy = AsyncMock()
    monkeypatch.setattr(service, "_answer", legacy)
    with pytest.raises(ApiError) as caught:
        await service.answer(request(), OWNER)
    assert caught.value.code == failure and unified.answer.await_count == 1
    legacy.assert_not_awaited()


async def test_internal_v2_cannot_downgrade_through_added_legacy_fields(monkeypatch):
    from app.services.chat_service import ChatService

    monkeypatch.setattr(get_settings(), "unified_state_contract_enabled", False)
    unified = SimpleNamespace(answer=AsyncMock())
    service = ChatService(None, SimpleNamespace(configured=True), unified=unified)
    legacy = AsyncMock()
    monkeypatch.setattr(service, "_answer", legacy)
    req = request(
        chat_context=BeautyContext(issued_at=0, filters=BeautyFilters(max_price_krw=20000))
    )
    req._server_consultation_state = object()
    with pytest.raises(ApiError) as caught:
        await service.answer(req, OWNER)
    assert caught.value.code == "consultation_state_transition_required"
    unified.answer.assert_not_awaited()
    legacy.assert_not_awaited()


@pytest.mark.parametrize("fault", ["owner", "request", "revoked"])
async def test_legacy_compatibility_preserves_g7_scope_and_revocation(fault, monkeypatch):
    from app.services.chat_service import ChatService

    unified = SimpleNamespace(answer=AsyncMock())
    service = ChatService(None, SimpleNamespace(configured=True), unified=unified)
    legacy = AsyncMock()
    monkeypatch.setattr(service, "_answer", legacy)
    req = request(conversation_id=uuid4(), expected_conversation_version=0)
    # G7 reconstructs this context after discarding durable client hints.
    req.chat_context = BeautyContext(issued_at=0, filters=BeautyFilters(max_price_krw=20000))
    req._g7_execution = SimpleNamespace(
        owner_id="other" if fault == "owner" else "fixture",
        request_id=uuid4() if fault == "request" else req.request_id,
        conversation_id=req.conversation_id,
        check_active=AsyncMock(side_effect=ApiError(409, "revoked", "request_interrupted")),
    )
    with pytest.raises(ApiError) as caught:
        await service.answer(req, "user:fixture")
    assert caught.value.code == (
        "request_interrupted" if fault == "revoked" else "conversation_needs_revalidation"
    )
    unified.answer.assert_not_awaited()
    legacy.assert_not_awaited()
