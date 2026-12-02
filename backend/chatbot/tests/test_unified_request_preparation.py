"""Real preparation with synthetic model proposals and Catalog responses; no paid calls."""

import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.core.errors import ApiError
from app.core.request_budget import BudgetExceeded
from app.schemas.chat import BeautyContext, BeautyFilters, ChatRequest
from app.schemas.supervisor import ScreenContext
from app.services.consultation_read_boundary import bind_request_scope
from app.services.specialist_read_runtime import SpecialistRuntime
from app.services.unified_request_preparation import (
    UnifiedRequestPreparation,
    configured_accounting,
)
from tests.test_beauty_consultation import product


@pytest.fixture
def anyio_backend():
    return "asyncio"


def settings(**changes):
    return Settings(
        _env_file=None,
        unified_pricing_model="synthetic-model",
        unified_model_rates_usd_per_million={
            "input": "1",
            "cached_input": "0.1",
            "cache_write": "1.25",
            "output": "5",
        },
        **changes,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("mismatch", [None, "flag", "owner", "message", "raw"])
async def test_verified_g7_contract_is_the_only_source_of_resumed_tasks(mismatch):
    from app.schemas.consultation_state import MemoryFence
    from app.services.consultation_state_contract import bind_server_context
    from app.services.conversation_context import prepare_request
    from tests.test_consultation_state_contract import raw_context, v2_context

    raw = raw_context(v2_context())
    req = prepare_request(
        ChatRequest(
            message="fixture",
            request_id=uuid4(),
            conversation_id=uuid4(),
            expected_conversation_version=5,
        ),
        raw,
        [],
    )
    req._g7_execution = SimpleNamespace(
        owner_id="fixture",
        conversation_id=req.conversation_id,
        request_id=req.request_id,
        check_active=AsyncMock(),
    )
    req._server_consultation_state = bind_server_context(
        raw,
        req,
        "fixture",
        5,
        MemoryFence(epoch=0),
    )
    cfg = settings(unified_consultation_enabled=True, unified_state_contract_enabled=True)
    catalog = AsyncMock()
    if mismatch == "flag":
        cfg.unified_state_contract_enabled = False
    elif mismatch == "message":
        req.message = "changed"
    elif mismatch == "raw":
        req._server_consultation_state.raw["memoryRevocationEpoch"] = 1
    prepare = UnifiedRequestPreparation(SpecialistRuntime(catalog=catalog), cfg)
    if mismatch:
        with pytest.raises(ApiError) as caught:
            await prepare(req, "user:other" if mismatch == "owner" else "user:fixture")
        assert caught.value.code == "consultation_state_transition_required"
        catalog.get_product.assert_not_awaited()
    else:
        packet = await prepare(req, "user:fixture")
        assert packet.envelope.state.tasks[0].operation == "search"
        assert packet.authority.scope.plan_id == (
            req._server_consultation_state.request_state.plan_id
        )
        assert packet.authority.scope.plan_version == 9


def preparer(catalog=None, **changes):
    return UnifiedRequestPreparation(SpecialistRuntime(catalog=catalog), settings(**changes))


@pytest.mark.anyio
@pytest.mark.parametrize(
    "label,duplicate,expected",
    [
        ("Catalog Shade", False, "real-shade"),
        ("Missing Shade", False, None),
        ("Catalog Shade", True, None),
    ],
)
async def test_pending_selection_uses_actual_unique_catalog_shade(label, duplicate, expected):
    from tests.test_consultation_request_contract import pending_selection_fixture

    env, proposal = pending_selection_fixture(label)
    catalog = AsyncMock()
    item = product("a", 10000)
    if duplicate:
        item.shades.append(item.shades[0].model_copy(update={"id": "second-real-shade"}))
    catalog.get_product.return_value = item
    env.request.screen_context = ScreenContext(product_id="a")
    packet = await preparer(catalog)(env.request, "guest:one")
    selection, choices = await packet.resolve_selection(
        proposal.question_changes[0],
        env.state.tasks[0],
    )
    assert (selection.shade_id if selection else None) == expected
    assert choices and all(choice == "Catalog Shade" for choice in choices)
    assert env.request.screen_context.shade_id is None


@pytest.mark.anyio
@pytest.mark.parametrize("alternatives", [0, 1, 2])
async def test_other_selection_excludes_current_and_never_selects_first_of_many(alternatives):
    from tests.test_consultation_request_contract import alternate_selection_fixture

    env, proposal = alternate_selection_fixture()
    item = product("a", 10000)
    item.shades.extend(
        item.shades[0].model_copy(
            update={
                "id": f"other-{index}",
                "name": f"Alternative {index}",
            }
        )
        for index in range(alternatives)
    )
    catalog = AsyncMock()
    catalog.get_product.return_value = item
    env.request.screen_context = env.state.selected
    packet = await preparer(catalog)(env.request, "guest:one")
    selected, choices = await packet.resolve_selection(
        proposal.changes[0].selection_change,
        env.state.tasks[0],
    )
    assert (selected.shade_id if selected else None) == ("other-0" if alternatives == 1 else None)
    assert len(choices) == alternatives and "Catalog Shade" not in choices
    assert env.request.screen_context.shade_id == "real-shade"


@pytest.mark.anyio
@pytest.mark.parametrize("name,expected", [("Alternative", "actual-other"), ("Unregistered", None)])
async def test_named_selection_change_resolves_only_actual_catalog_labels(name, expected):
    from tests.test_consultation_request_contract import alternate_selection_fixture

    env, proposal = alternate_selection_fixture("name", name)
    item = product("a", 10000)
    item.shades.append(
        item.shades[0].model_copy(
            update={
                "id": "actual-other",
                "name": "Alternative",
            }
        )
    )
    catalog = AsyncMock()
    catalog.get_product.return_value = item
    catalog.get_product_option.return_value = SimpleNamespace(
        product_id="a",
        option_id="old-selling-option",
        ar_shade_id="real-shade",
    )
    old_task = env.state.tasks[0]
    reference = old_task.references[0]
    task = old_task.model_copy(
        update={
            "references": (
                reference.model_copy(
                    update={
                        "entity": reference.entity.model_copy(
                            update={"option_id": "old-selling-option"}
                        ),
                    }
                ),
            )
        }
    )
    env.state.selected.option_id = "old-selling-option"
    env.request.screen_context = env.state.selected
    packet = await preparer(catalog)(env.request, "guest:one")
    result, _ = await packet.resolve_selection(proposal.changes[0].selection_change, task)
    assert (result.shade_id if result else None) == expected
    if result:
        assert result.option_id is None  # No selling-option ID is inferred from a shade ID.


@pytest.mark.anyio
@pytest.mark.parametrize("available,enabled", [(True, True), (False, True), (True, False)])
async def test_skin_recommendation_permission_requires_tool_and_feature(available, enabled):
    runtime = SpecialistRuntime(catalog=AsyncMock(), skincare=AsyncMock() if available else None)
    packet = await UnifiedRequestPreparation(runtime, settings(g8_enabled=enabled))(
        ChatRequest(message="fixture", locale="ko"),
        "guest:one",
    )
    assert (("product", "recommend_profile") in packet.authority.allowed_reads) == (
        available and enabled
    )


def selection(**changes):
    return ChatRequest(
        message="향료가 들어 있어? 근거를 알려줘.",
        locale="ko",
        screen_context=ScreenContext(product_id="a", shade_id="real-shade", **changes),
    )


@pytest.mark.anyio
async def test_selection_is_revalidated_before_becoming_a_request_local_reference():
    catalog = AsyncMock()
    catalog.get_product.return_value = product("a", 10000)
    request = selection()
    before = request.model_dump_json()
    packet = await preparer(catalog)(request, "guest:one")
    bind_request_scope(request, "guest:one", packet)
    assert packet.envelope.state.selected.product_id == "a"
    assert packet.envelope.state.selection_revision == 1
    assert packet.envelope.state.result_snapshots == ()
    assert packet.envelope.state.tasks == ()
    assert request.model_dump_json() == before
    assert packet.budget.snapshot().calls == 1
    catalog.get_product.assert_awaited_once_with("a")


@pytest.mark.anyio
@pytest.mark.parametrize("invalid", [None, product("different", 10000)])
async def test_absent_or_substituted_catalog_product_cannot_become_canonical(invalid):
    catalog = AsyncMock()
    catalog.get_product.return_value = invalid
    with pytest.raises(ApiError, match="Selected product changed"):
        await preparer(catalog)(selection(), "guest:one")


@pytest.mark.anyio
async def test_option_and_shade_are_distinct_and_must_agree_with_catalog():
    catalog = AsyncMock()
    catalog.get_product.return_value = product("a", 10000)
    catalog.get_product_option.return_value = SimpleNamespace(
        product_id="a",
        option_id="option-a",
        ar_shade_id="real-shade",
    )
    packet = await preparer(catalog)(selection(option_id="option-a"), "guest:one")
    assert packet.envelope.state.selected.option_id == "option-a"
    catalog.get_product_option.return_value.ar_shade_id = "other-shade"
    with pytest.raises(ApiError, match="Selected option changed"):
        await preparer(catalog)(selection(option_id="option-a"), "guest:one")


@pytest.mark.anyio
async def test_existing_required_filters_are_not_discarded_as_an_empty_new_request():
    request = selection()
    request.chat_context = BeautyContext(
        issued_at=1,
        filters=BeautyFilters(max_price_krw=20000),
        candidate_ids=["a"],
        selected_product_id="a",
    )
    catalog = AsyncMock()
    with pytest.raises(ApiError) as caught:
        await preparer(catalog)(request, "guest:one")
    assert caught.value.code == "consultation_state_transition_required"
    assert request.chat_context.filters.max_price_krw == 20000
    assert not catalog.mock_calls


@pytest.mark.anyio
async def test_catalog_validation_does_not_turn_legacy_ids_into_ordered_results():
    request = selection()
    request.chat_context = BeautyContext(
        issued_at=1,
        filters=BeautyFilters(),
        candidate_ids=["b", "a"],
        selected_product_id="a",
    )
    catalog = AsyncMock()
    catalog.get_product.return_value = product("a", 10000)
    packet = await preparer(catalog)(request, "guest:one")
    assert packet.envelope.state.result_snapshots == ()


@pytest.mark.anyio
async def test_mismatched_owner_is_rejected_before_catalog_io():
    request = selection()
    request.request_id, request.conversation_id = uuid4(), uuid4()
    request.expected_conversation_version = 0
    request._g7_execution = SimpleNamespace(
        owner_id="other",
        conversation_id=request.conversation_id,
        request_id=request.request_id,
        check_active=AsyncMock(),
    )
    catalog = AsyncMock()
    with pytest.raises(ValueError, match="execution_receipt_mismatch"):
        await preparer(catalog)(request, "user:one")
    assert not catalog.mock_calls


@pytest.mark.anyio
async def test_concurrent_requests_have_separate_authority_budgets_and_memory_snapshots():
    prepare = preparer()
    first, second = ChatRequest(message="first"), ChatRequest(message="second")
    first._consultation_memories = ()
    packets = await asyncio.gather(prepare(first, "guest:one"), prepare(second, "guest:two"))
    assert packets[0].authority.scope.request_id != packets[1].authority.scope.request_id
    assert packets[0].budget is not packets[1].budget
    assert packets[0].runtime.memories == () and packets[1].runtime.memories is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    "limits,error",
    [
        ({}, "token_limit"),
        ({"unified_request_token_limit": 500000}, "cost_limit"),
        (
            {"unified_request_token_limit": 500000, "unified_request_cost_limit_usd": ".60"},
            None,
        ),
        (
            {"unified_request_token_limit": 100000, "unified_request_cost_limit_usd": ".60"},
            "token_limit",
        ),
        (
            {"unified_request_token_limit": 500000, "unified_request_cost_limit_usd": ".05"},
            "cost_limit",
        ),
    ],
)
async def test_configured_budget_enforces_both_limits_for_large_model_reservations(limits, error):
    cfg = settings(**limits)
    assert settings().unified_request_token_limit == 200000
    assert settings().unified_request_cost_limit_usd == Decimal(".10")
    packet = await UnifiedRequestPreparation(SpecialistRuntime(), cfg)(
        ChatRequest(message="fixture"), "guest:one"
    )
    # Exercise a large retrieval reservation without source text or a model call.
    quote = configured_accounting(cfg, "synthetic-model").quote({"context": "a" * 180000}, 2500)

    def reserve():
        return packet.budget.reserve(
            "model", task_id="knowledge-select", tokens=quote.tokens, cost_usd=quote.cost_usd
        )

    if error:
        with pytest.raises(BudgetExceeded, match=error):
            reserve()
        assert packet.budget.snapshot().calls == 0
    else:
        reservation = reserve()
        assert reservation.tokens == quote.tokens
        assert packet.budget.snapshot().reserved_cost_usd == quote.cost_usd


@pytest.mark.parametrize("limit", [0, -1])
def test_request_token_limit_must_be_positive(limit):
    with pytest.raises(ValidationError, match="unified_request_token_limit"):
        settings(unified_request_token_limit=limit)


@pytest.mark.parametrize("unused_ttl", [{}, {"ttl_12h_tokens": 0}])
def test_prices_are_bound_to_the_exact_model_and_usage_accounts_for_cache(unused_ttl):
    policy = configured_accounting(settings(), "synthetic-model")
    assert configured_accounting(settings(), "other-model") is None
    usage = policy.measure(
        {
            "prompt_tokens": 100,
            "completion_tokens": 10,
            "prompt_tokens_details": {
                "cached_tokens": 30,
                "cache_write_tokens": 20,
                "cache_write_tokens_details": {"ttl_30m_tokens": 20, **unused_ttl},
            },
        }
    )
    assert usage.cost_usd == Decimal("0.000128")
    assert usage.cached_input_tokens == 30
    assert policy.quote(("test",), 10).cost_usd >= usage.cost_usd


@pytest.mark.parametrize(
    "kind,model,limit",
    [
        ("knowledge", "gpt-6.1-terra", 2500),
        ("embedding", "text-embedding-3-large", 1),
    ],
)
def test_specialist_tariffs_cannot_borrow_the_main_model_price(kind, model, limit):
    assert configured_accounting(settings(), model, kind=kind) is None
    cfg = settings(
        **{
            f"unified_{kind}_pricing_model": model,
            f"unified_{kind}_rates_usd_per_million": {
                "input": "2",
                "cached_input": "1",
                "cache_write": "3",
                "output": "0",
            },
        }
    )
    policy = configured_accounting(cfg, model, kind=kind)
    assert policy.max_output_tokens == limit
    assert policy.measure({"input_tokens": 10, "output_tokens": 0}).cost_usd == Decimal(".00002")
    assert configured_accounting(cfg, "wrong-model", kind=kind) is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    "missing", [None, "knowledge", "knowledge_accounting", "embedding_accounting", "flag"]
)
async def test_knowledge_authority_requires_configured_runtime_and_both_tariffs(missing):
    values = {
        key: object()
        for key in (
            "knowledge",
            "knowledge_accounting",
            "embedding_accounting",
        )
    }
    if missing in values:
        values[missing] = None
    packet = await UnifiedRequestPreparation(
        SpecialistRuntime(**values),
        settings(g5_enabled=missing != "flag"),
    )(ChatRequest(message="fixture"), "guest:one")
    assert (("knowledge", "consult") in packet.authority.allowed_reads) == (missing is None)


@pytest.mark.parametrize(
    "usage",
    [
        None,
        {},
        {"prompt_tokens": True, "completion_tokens": 10},
        {
            "prompt_tokens": 10,
            "completion_tokens": 1,
            "prompt_tokens_details": {"cached_tokens": 11},
        },
        {
            "prompt_tokens": 10,
            "completion_tokens": 1,
            "prompt_tokens_details": {"cache_write_tokens_details": {"ttl_12h_tokens": 2}},
        },
        {
            "prompt_tokens": 10,
            "completion_tokens": 1,
            "prompt_tokens_details": {
                "cache_write_tokens": 2,
                "cache_write_tokens_details": {"ttl_12h_tokens": 2, "ttl_30m_tokens": 0},
            },
        },
        {
            "prompt_tokens": 10,
            "completion_tokens": 1,
            "prompt_tokens_details": {"cache_write_tokens_details": {"ttl_12h_tokens": False}},
        },
        {
            "prompt_tokens": 10,
            "completion_tokens": 1,
            "prompt_tokens_details": {"cache_write_tokens_details": {"ttl_12h_tokens": 0.0}},
        },
        {
            "prompt_tokens": 100,
            "completion_tokens": 10,
            "prompt_tokens_details": {
                "cache_write_tokens": 20,
                "cache_write_tokens_details": {"ttl_30m_tokens": 20, "ttl_unknown_tokens": 0},
            },
        },
        {
            "prompt_tokens": 100,
            "completion_tokens": 10,
            "prompt_tokens_details": {
                "cache_write_tokens": 20,
                "cache_write_tokens_details": {"ttl_30m_tokens": 19, "ttl_12h_tokens": 0},
            },
        },
    ],
)
def test_unknown_or_malformed_usage_cannot_be_reported_as_free(usage):
    policy = configured_accounting(settings(), "synthetic-model")
    with pytest.raises(BudgetExceeded, match="usage_unknown"):
        policy.measure(usage)


@pytest.mark.anyio
async def test_selected_style_keeps_its_namespace_recipe_version_and_progress():
    from app.schemas.style_recipe import StyleContext
    from tests.test_style_recipe import video

    catalog = AsyncMock()
    catalog.get_style_look.return_value = video()
    request = ChatRequest(
        message="fixture",
        style_context=StyleContext(
            kind="video",
            look_id="ST-A",
            recipe_id="video:ST-A",
            recipe_version="earlier-version",
            current_step=2,
        ),
    )
    before = request.model_dump_json()
    packet = await preparer(catalog)(request, "guest:one")
    assert packet.envelope.state.selected.style_id == "ST-A"
    assert packet.envelope.state.selected.look_id is None
    assert packet.style_context == request.style_context
    assert packet.style_context is not request.style_context
    assert request.model_dump_json() == before
    assert ("style", "registered_products") in packet.authority.allowed_reads
    assert ("style", "advice") in packet.authority.allowed_reads
    catalog.get_style_look.assert_awaited_once_with("video", "ST-A")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "screen",
    [
        ScreenContext(style_id="different"),
        ScreenContext(style_id="ST-A", look_id="ST-A"),
        ScreenContext(look_id="ST-A"),
    ],
)
async def test_disagreeing_look_or_namespace_is_rejected_before_catalog_io(screen):
    from app.schemas.style_recipe import StyleContext

    catalog = AsyncMock()
    request = ChatRequest(
        message="fixture",
        screen_context=screen,
        style_context=StyleContext(kind="video", look_id="ST-A"),
    )
    with pytest.raises(ApiError) as caught:
        await preparer(catalog)(request, "guest:one")
    assert caught.value.code == "conversation_needs_revalidation"
    assert not catalog.mock_calls


@pytest.mark.anyio
async def test_missing_catalog_look_never_becomes_a_canonical_selection():
    from app.schemas.style_recipe import StyleContext

    catalog = AsyncMock()
    catalog.get_style_look.return_value = None
    request = ChatRequest(
        message="fixture",
        style_context=StyleContext(
            kind="video",
            look_id="missing",
        ),
    )
    with pytest.raises(ApiError) as caught:
        await preparer(catalog)(request, "guest:one")
    assert caught.value.code == "conversation_needs_revalidation"


@pytest.mark.anyio
async def test_previous_style_conditions_are_not_silently_discarded():
    from app.schemas.style_recipe import StyleCondition

    catalog = AsyncMock()
    request = ChatRequest(
        message="fixture",
        style_conditions=[
            StyleCondition(slot="occasion", value="prior required occasion"),
        ],
    )
    with pytest.raises(ApiError) as caught:
        await preparer(catalog)(request, "guest:one")
    assert caught.value.code == "consultation_state_transition_required"
    assert request.style_conditions[0].value == "prior required occasion"
    assert not catalog.mock_calls
