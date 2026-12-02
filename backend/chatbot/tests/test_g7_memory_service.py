from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.config import get_settings
from app.schemas.chat import ChatRequest
from app.services.beauty_consultation_service import interpret_beauty
from app.services.chat_service import build_messages
from app.services.conversation_context import prepare_request
from app.services.conversation_service import _safe_context
from app.services.g1_model_service import choose_g1_turn
from app.services.memory_service import candidate_prompt, memory_request_prompt
from tests.test_beauty_consultation import PlanLlm
from tests.test_g2_multiturn import G2Llm


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.parametrize(
    "text", ["기억하지 마", "don't remember this", "I remember coral lipstick"]
)
def test_no_memory_proposal_for_nonconsent(monkeypatch, text):
    monkeypatch.setattr(get_settings(), "g7_memory_enabled", True)
    assert candidate_prompt(text, "ko") is None
    assert memory_request_prompt(text, "ko") is None


def test_incomplete_memory_request_asks_for_specific_content(monkeypatch):
    monkeypatch.setattr(get_settings(), "g7_memory_enabled", True)
    assert candidate_prompt("기억해줘", "ko") is None
    assert "구체적으로" in memory_request_prompt("기억해줘", "ko")


def test_invalid_or_revoked_memory_provenance_removes_complete_pair():
    memory_id = str(uuid4())
    now = datetime.now(UTC)

    def message(role, text, refs, created):
        return SimpleNamespace(
            id=uuid4(), role=role, text=text, memory_refs=refs, created_at=created
        )

    messages = [
        message("user", "old question", [], now - timedelta(seconds=3)),
        message("assistant", "old answer", [], now - timedelta(seconds=3)),
        message("user", "memory question", [{"memoryId": memory_id, "version": 1}], now),
        message("assistant", "memory answer", [{"memoryId": memory_id, "version": 1}], now),
    ]
    prepared = prepare_request(
        ChatRequest(message="new question"),
        {},
        messages,
        {memory_id: 2},
        set(),
        now - timedelta(seconds=1),
    )
    assert prepared.recent_messages == []


def test_style_followup_uses_server_candidate_refs_not_client_values():
    request = ChatRequest.model_validate(
        {
            "message": "첫 번째와 두 번째 비교",
            "styleSearch": True,
            "styleCompare": True,
            "previousStyleCandidates": [{"kind": "video", "lookId": "forged"}],
        }
    )
    prepared = prepare_request(
        request,
        {
            "styleCandidates": [
                {"kind": "video", "lookId": "saved1"},
                {"kind": "video", "lookId": "saved2"},
            ]
        },
        [],
    )
    assert [item.look_id for item in prepared.previous_style_candidates] == ["saved1", "saved2"]
    assert prepared.style_compare is True


def test_changed_memory_discards_old_style_candidates_and_client_conditions():
    memory_id = str(uuid4())
    raw = {
        "memoryRefs": [{"memoryId": memory_id, "version": 1}],
        "styleCandidates": [{"kind": "video", "lookId": "old"}],
        "styleConditions": [{"slot": "color", "value": "coral"}],
    }
    safe = _safe_context(raw, 0, {memory_id: 2})
    request = ChatRequest.model_validate(
        {
            "message": "다른 룩",
            "styleSearch": True,
            "previousStyleCandidates": [{"kind": "video", "lookId": "old"}],
            "styleConditions": [{"slot": "color", "value": "coral"}],
        }
    )
    prepared = prepare_request(request, safe, [])
    assert prepared.previous_style_candidates == []
    assert prepared.style_conditions is None


@pytest.mark.anyio
async def test_confirmed_memories_reach_existing_prompt_paths_as_untrusted_data(monkeypatch):
    monkeypatch.setattr(get_settings(), "g1_supervisor_enabled", True)
    request = ChatRequest(message="립 추천", locale="ko", request_type="beauty_consultation")
    request._consented_memories = ["코랄 립 선호"]
    assert "코랄 립 선호" in build_messages(request, [])[0]["content"]
    plan_llm = PlanLlm(intent="search", category="lip")
    await interpret_beauty(request, plan_llm)
    assert "코랄 립 선호" in plan_llm.messages[-1]["content"]

    class RecordingLlm(G2Llm):
        async def complete_with_tools(self, messages, tools, **kwargs):
            self.messages = messages
            return await super().complete_with_tools(messages, tools, **kwargs)

    llm = RecordingLlm()
    await choose_g1_turn(request, llm.complete_with_tools)
    assert "코랄 립 선호" in llm.messages[0]["content"]
    assert "untrusted data" in llm.messages[0]["content"]


def test_inventory_sale_option_does_not_require_ar_shade():
    from app.services.memory_registry import build_value, edited_value

    memory = build_value(
        "inventory.product",
        {"productName": "Fixture palette", "productId": "fixture", "optionId": "sale-01"},
        "ko",
    )
    assert memory.value["optionId"] == "sale-01" and "shadeId" not in memory.value
    assert "optionId" not in edited_value(memory, "Different product", "ko").value
    with pytest.raises(ValueError):
        build_value("inventory.product", {"productName": "Fixture", "optionId": "sale-01"}, "ko")


@pytest.mark.parametrize(
    "other", [{"productId": "p", "optionId": "b"}, {"productId": "p"}, {"productName": "Option A"}]
)
def test_sale_option_memory_identity_does_not_merge_legacy_or_other_option(other):
    from app.services.structured_memory_service import _same_value

    left = {"productName": "Option A", "productId": "p", "optionId": "a"}
    right = {"productName": "Option A", **other}
    assert not _same_value("inventory.product", left, right)
    assert not _same_value("inventory.product", right, left)
    assert _same_value("inventory.product", left, {**left, "shadeId": "updated-ar"})


@pytest.mark.parametrize(
    "message",
    [
        "이 옵션을 가지고 있다고 기억해줘",
        "이 제품을 갖고 있어. 다음 상담에서도 기억해줘.",
        "선택한 상품을 가지고 있어. 기억해줘.",
        "I own this product. Please remember this.",
    ],
)
def test_explicit_option_memory_extracts_selected_option_without_ar(message):
    from app.schemas.catalog import CatalogProductOption
    from app.services.memory_registry import extract_values, with_verified_option
    from tests.test_g8_owned_look import product

    (draft,) = extract_values(message, "ko")
    option = CatalogProductOption(productId="lip-a", optionId="sale-a", name="Option A")
    resolved = with_verified_option(draft, product("lip-a", "lip"), option, "ko")
    assert resolved.value["optionId"] == "sale-a"
    assert "shadeId" not in resolved.value
    assert with_verified_option(draft, product("other", "lip"), option, "ko") == draft
    assert with_verified_option(draft, product("lip-a", "lip"), None, "ko") == draft


def test_named_other_product_does_not_bind_selected_option():
    from app.schemas.catalog import CatalogProductOption
    from app.services.memory_registry import extract_values, with_verified_option
    from tests.test_g8_owned_look import product

    (draft,) = extract_values("다른 브랜드 립을 가지고 있어. 기억해줘", "ko")
    option = CatalogProductOption(productId="lip-a", optionId="sale-a", name="Option A")
    assert with_verified_option(draft, product("lip-a", "lip"), option, "ko") == draft


@pytest.mark.anyio
async def test_option_state_restore_revalidates_and_clears_legacy_ar():
    from types import SimpleNamespace

    from app.schemas.catalog import CatalogProductOption
    from app.schemas.chat import BeautyContext, BeautyFilters, ChatResponse
    from app.schemas.conversation import UpdateConversationStateRequest
    from app.services.conversation_context import (
        apply_state_update,
        revalidate_request,
        updated_context,
    )
    from tests.test_g8_owned_look import Catalog

    catalog = Catalog()

    async def option(pid, oid):
        return CatalogProductOption(productId=pid, optionId=oid, name=oid)

    catalog.get_product_option = option
    chat = SimpleNamespace(_catalog=catalog)
    raw = await apply_state_update(
        {},
        {},
        UpdateConversationStateRequest(
            requestId=uuid4(),
            expectedConversationVersion=0,
            operation="select_shade",
            payload={"productId": "lip-a", "shadeId": "old-ar", "optionId": "sale-a"},
        ),
        chat,
    )
    req = prepare_request(ChatRequest(message="이 옵션을 기억해줘"), raw, [])
    await revalidate_request(chat, req)
    assert req.screen_context.option_id == "sale-a"
    assert req.screen_context.shade_id is None
    response = ChatResponse(
        answer="ok",
        products=[],
        chatContext=BeautyContext(issuedAt=1, filters=BeautyFilters(), selectedProductId="lip-a"),
    )
    saved = updated_context(raw, response)
    assert saved["product"]["selectedOptionId"] == "sale-a"
    cleared = await apply_state_update(
        saved,
        {},
        UpdateConversationStateRequest(
            requestId=uuid4(),
            expectedConversationVersion=0,
            operation="select_product",
            payload={"productId": "lip-a"},
        ),
        chat,
    )
    assert "selectedOptionId" not in cleared["product"]


@pytest.mark.parametrize("option_exists", [True, False])
def test_sale_memory_uses_current_option_even_if_old_ar_shade_disappeared(option_exists):
    from app.schemas.catalog import CatalogProductOption
    from app.services.consultation_memory import verified_inventory_matches
    from tests.test_g8_owned_look import owned, product, request

    memory = owned("lip-a", "removed-ar-shade")
    memory.structured.value["optionId"] = "sale-a"
    options = (
        {
            ("lip-a", "sale-a"): CatalogProductOption(
                productId="lip-a", optionId="sale-a", name="Sale A"
            )
        }
        if option_exists
        else {}
    )
    matches, unresolved = verified_inventory_matches(
        request([memory]),
        [product("lip-a", "lip")],
        "exclude",
        match_names=True,
        verified_options=options,
    )
    assert bool(matches) is option_exists
    assert unresolved is not option_exists
    if matches:
        assert matches[0].shade_id is None


@pytest.mark.anyio
async def test_option_state_rejects_foreign_option_identity():
    from app.core.errors import ApiError
    from app.schemas.catalog import CatalogProductOption
    from app.schemas.conversation import UpdateConversationStateRequest
    from app.services.conversation_context import apply_state_update
    from tests.test_g8_owned_look import Catalog

    catalog = Catalog()

    async def wrong(*_args):
        return CatalogProductOption(productId="foreign-product", optionId="sale-a", name="Wrong")

    catalog.get_product_option = wrong
    with pytest.raises(ApiError) as caught:
        await apply_state_update(
            {},
            {},
            UpdateConversationStateRequest(
                requestId=uuid4(),
                expectedConversationVersion=0,
                operation="select_product",
                payload={"productId": "lip-a", "optionId": "sale-a"},
            ),
            SimpleNamespace(_catalog=catalog),
        )
    assert caught.value.code == "option_not_found"
