"""Separated G2 lifecycle over a local repository double; no Redis/DB/model calls."""

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.core.errors import ApiError
from app.schemas.chat import BeautyContext, BeautyFilters, ChatRequest, ChatResponse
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


async def first_turn(repo):
    request = ChatRequest(message="fixture", request_id=uuid4())
    loaded = await load_session_scope(request, "guest:fixture", repo, owner_access=access)
    reply = await store_session_reply(
        request,
        "guest:fixture",
        repo,
        loaded.state,
        loaded.ref,
        response(),
        loaded.request_id,
        loaded.fingerprint,
        loaded.conversation_id,
        next_pending=None,
        renewed=True,
        owner_access=access,
    )
    return request, reply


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
