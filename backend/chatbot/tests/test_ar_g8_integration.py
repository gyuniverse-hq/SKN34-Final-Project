"""AR mutation entry stays separate from G8 read planning and retries."""

import asyncio

import pytest

from app.core.config import get_settings
from app.core.errors import ApiError, UpstreamError
from app.repositories.ar_command_repository import MemoryArRequestRepository
from app.schemas.chat import ChatRequest
from app.services.chat_service import ChatService, resolve_context, route_intent
from tests.test_ar_control import Model, request


@pytest.mark.parametrize("g8_enabled", [False, True])
def test_ar_control_bypasses_parent_planning_and_read_retries(monkeypatch, g8_enabled):
    settings = get_settings()
    monkeypatch.setattr(settings, "env", "local")
    monkeypatch.setattr(settings, "g8_enabled", g8_enabled)
    monkeypatch.setattr(settings, "g8_read_retries", 2)

    class ArModel(Model):
        calls = 0

        async def complete(self, *args, **kwargs):
            raise AssertionError("AR must not enter a general or G8 read planner")

        async def choose_ar_control(self, messages, tool):
            self.calls += 1
            return await super().choose_ar_control(messages, tool)

    async def exercise():
        req = request("핑크 립 하나 추천하고 발라줘", "lip")
        model = ArModel("apply_shade/lip/first_match/pink")
        service = ChatService(None, model, requests=MemoryArRequestRepository())
        first = await service.answer(req, "guest:ar-g8-test")
        duplicate = await service.answer(req, "guest:ar-g8-test")
        assert first == duplicate
        assert model.calls == 1
        assert first.ar_result.status == "proposed"
        assert first.supervisor.plan.tasks == ["ar_command"]
        assert first.supervisor.result.application == "awaiting_app_ack"
        assert first._consultation_parent is None

    asyncio.run(exercise())


@pytest.mark.parametrize("g8_enabled", [False, True])
@pytest.mark.parametrize(
    ("message", "expected"),
    [("핑크 립 추천하고 발라줘", "compound"), ("2만원 이하 립 추천", "product")],
)
def test_general_consultation_never_becomes_an_ar_command(
    monkeypatch, g8_enabled, message, expected
):
    monkeypatch.setattr(get_settings(), "g8_enabled", g8_enabled)
    req = ChatRequest(message=message, request_type="beauty_consultation")
    assert route_intent(resolve_context(req)).intent == expected


@pytest.mark.parametrize("g8_enabled", [False, True])
def test_ar_failure_is_not_retried_as_a_parent_read(monkeypatch, g8_enabled):
    settings = get_settings()
    monkeypatch.setattr(settings, "env", "local")
    monkeypatch.setattr(settings, "g8_enabled", g8_enabled)
    monkeypatch.setattr(settings, "g8_read_retries", 2)

    class Unavailable(Model):
        calls = 0

        async def choose_ar_control(self, messages, tool):
            self.calls += 1
            raise UpstreamError("temporary AR failure")

    async def exercise():
        model = Unavailable("apply_shade/lip/first_match/pink")
        service = ChatService(None, model, requests=MemoryArRequestRepository())
        with pytest.raises(ApiError):
            await service.answer(request("핑크 립 추천하고 발라줘", "lip"), "guest:ar-failure")
        assert model.calls == 1

    asyncio.run(exercise())
