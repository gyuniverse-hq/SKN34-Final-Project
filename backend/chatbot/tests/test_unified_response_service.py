"""Scripted final-generation contracts, not a test of actual language understanding."""

import json
from dataclasses import replace
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from app.core.config import get_settings
from app.core.errors import ApiError, UpstreamError
from app.core.request_budget import BudgetLimits
from app.schemas.catalog import CatalogIngredients
from app.schemas.consultation_parent import ConsultationSummary
from app.schemas.consultation_request import CanonicalRequestState
from app.services.consultation_request_contract import ContractViolation
from app.services.consultation_task_adapter import fingerprint
from app.services.specialist_read_runtime import SpecialistRuntime
from app.services.unified_response_service import (
    FinalResponseUnavailable,
    compose_final_response,
    partial_read_fallback,
)
from tests.test_beauty_consultation import product
from tests.test_consultation_ab_service import OWNER, request
from tests.test_consultation_execution_contract import no_network as no_network
from tests.test_consultation_execution_contract import task
from tests.test_ingredient_consultation import evidence
from tests.test_specialist_read_boundary import condition, ref, selected_product
from tests.test_unified_consultation_service import SemanticModel, connected, proposed

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("no_network")]


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.parametrize(
    "answer,rows,mentioned,ambiguous",
    [
        ("수페 크림을 확인했어요", [("a", "수페 크림"), ("b", "웰라쥬 크림")], {"a"}, set()),
        (
            "수페 크림 기획을 확인했어요",
            [("a", "수페 크림"), ("b", "수페 크림 기획")],
            {"b"},
            set(),
        ),
        (
            "수페 크림을 확인했어요",
            [("a", "수페 크림"), ("b", "수페 크림")],
            {"a", "b"},
            {"a", "b"},
        ),
        ("여기 카드를 확인해 주세요", [("a", "수페 크림")], set(), set()),
        ("Product AB is shown", [("a", "A"), ("b", "AB")], {"b"}, set()),
        ("a " * 2999, [("a", "a"), ("b", "b")], {"a"}, set()),
    ],
)
def test_reference_name_detection_keeps_distinct_catalog_identities(
    answer, rows, mentioned, ambiguous
):
    from app.services.unified_response_service import _mentioned_product_ids

    reads = [
        {
            "data": {
                "reference_candidates": [
                    {"productId": product_id, "name": name} for product_id, name in rows
                ]
            }
        }
    ]
    assert _mentioned_product_ids(answer, reads) == (mentioned, ambiguous)


@pytest.mark.parametrize("selection", ["valid", "unknown", "duplicate"])
async def test_reference_projection_preserves_supported_quality_and_unknown_personal_fit(
    monkeypatch,
    selection,
):
    from tests.test_product_quality_service import decision, source
    from tests.test_unified_app_wiring import synthetic_shopping_result

    monkeypatch.setattr(get_settings(), "g5_enabled", True)
    monkeypatch.setattr(get_settings(), "g5_internal_token", "fixture")
    model = SemanticModel(
        proposed(
            task(
                "product",
                "search",
                "P",
                conditions=(condition("category", "lip"),),
                unresolved_requirements=(
                    {"requirement_id": "R1", "text": "review property", "quote": "fixture"},
                    {
                        "requirement_id": "R2",
                        "text": "personal fit not established",
                        "quote": "fixture",
                    },
                ),
            )
        ),
        json.dumps(
            {
                "decisions": [
                    decision(),
                    decision(
                        requirement_id="R2",
                        verdict="UNKNOWN",
                        evidence_id=None,
                        quote=None,
                    ),
                ]
            }
        ),
    )
    catalog = AsyncMock()
    catalog.supports_product_facts = True
    catalog.search_product_facts.return_value = source()
    catalog.get_product.return_value = source().products[0].product
    catalog.search_options.return_value = synthetic_shopping_result()
    captured = {}

    async def hold(packet, response, results, active, **kwargs):
        captured.update(packet=packet, results=results, data=kwargs["read_data"])
        return response

    service, _, _ = connected(model, runtime=SpecialistRuntime(catalog=catalog), compose=hold)
    response = await service.answer(request(), OWNER)
    from app.services.unified_response_service import _read_data

    read = _read_data(captured["packet"], captured["results"], captured["data"])["reads"][0]
    assert read["data"]["recommendation_candidates"] == []
    candidate = read["data"]["reference_candidates"][0]
    assert {c["condition"]: c["verdict"] for c in candidate["quality_checks"]} == {
        "quality:R1": "MATCH",
        "quality:R2": "UNKNOWN",
    }
    assert read["data"]["product_review_facts"][0]["evidenceId"] == "f1"
    assert {r["requirement_id"] for r in read["unresolved_requirements"]} == {"R1", "R2"}
    assert read["applied_memory"] == []
    material = _read_data(captured["packet"], captured["results"], captured["data"])
    writer = Writer(
        output=json.dumps(
            {
                "answer": "Fixture related reference",
                "used_evidence_ids": [material["evidence"][0]["id"]],
                "reference_product_ids": ["a"]
                if selection == "valid"
                else ["unrelated"]
                if selection == "unknown"
                else ["a", "a"],
            }
        )
    )
    packet = replace(captured["packet"], runtime=replace(captured["packet"].runtime, llm=writer))
    if selection != "valid":
        with pytest.raises(FinalResponseUnavailable, match="invalid_reference_cards"):
            await compose_final_response(
                packet, response, captured["results"], AsyncMock(), read_data=captured["data"]
            )
    else:
        answer = await compose_final_response(
            packet, response, captured["results"], AsyncMock(), read_data=captured["data"]
        )
        assert [p.id for p in answer.products] == ["a"]
        assert answer.option_search.items[0].group == "REFERENCE_ONLY"
        assert answer.consultation.status == "partial"
        assert captured["results"][0].result.display.eligible == ()
        assert response.products == []


@pytest.mark.parametrize(
    "case,expected",
    [
        ("verified_kind_and_price", ["a"]),
        ("missing_kind", []),
        ("wrong_kind", []),
        ("over_budget", []),
        ("floor_price_only", []),
        ("quality_error", []),
        ("matched_and_error_quality", []),
        ("moisturizing_unknown", ["a"]),
        ("moisturizing_error", []),
        ("moisturizing_not_match", []),
        ("matched_quality_without_kind", []),
        ("fragrance_unknown", []),
        ("products_withdrawn", []),
        ("excluded", []),
        ("different_product", []),
    ],
)
async def test_unknown_quality_reference_requires_the_verified_kind_and_all_other_conditions(
    case, expected
):
    from types import SimpleNamespace

    from app.schemas.catalog import OptionCheck
    from app.schemas.consultation_request import ProductReference
    from app.services.unified_response_service import _reference_cards
    from tests.test_unified_app_wiring import synthetic_shopping_result

    search = synthetic_shopping_result(reference=True, base=True)
    item = search.items[0]
    if not case.startswith("moisturizing_"):
        item.checks.append(
            OptionCheck(
                condition="quality:R1",
                verdict=(
                    "ERROR"
                    if case == "quality_error"
                    else "MATCH"
                    if case == "matched_quality_without_kind"
                    else "UNKNOWN"
                ),
                reason="quality_unverified",
            )
        )
    if case == "matched_and_error_quality":
        item.checks.append(
            OptionCheck(condition="quality:R2", verdict="MATCH", reason="quality_verified")
        )
        item.checks.append(
            OptionCheck(condition="quality:R3", verdict="ERROR", reason="quality_unavailable")
        )
    if case == "wrong_kind":
        item.product_type = "foundation"
    if case == "excluded":
        item.group = "EXCLUDED"
    if case == "different_product":
        item.product_id = "other"
    if case == "over_budget":
        item.price.amount_krw = 35000
    if case == "floor_price_only":
        item.price.observed_basis = "catalog_reference"
        item.checks[1].verdict = "UNKNOWN"
        item.checks[1].reason = "option_price_unavailable"
    conditions = [
        {
            "field": "max_price_krw",
            "value": 30000,
            "origin": "current_user",
            "strength": "required",
            "source_ref": "message",
            "source_quote": "fixture",
        },
    ]
    if case not in {"missing_kind", "matched_quality_without_kind"}:
        conditions.append(
            {
                "field": "product_type",
                "value": "cushion",
                "origin": "current_user",
                "strength": "required",
                "source_ref": "message",
                "source_quote": "fixture",
            }
        )
    if case.startswith("moisturizing_") or case in {
        "fragrance_unknown",
        "matched_quality_without_kind",
    }:
        field = "fragrance_free" if case == "fragrance_unknown" else "moisturizing"
        verdict = {"moisturizing_error": "ERROR", "moisturizing_not_match": "NOT_MATCH"}.get(
            case, "UNKNOWN"
        )
        conditions.append(
            {
                "field": field,
                "value": True,
                "origin": "current_user",
                "strength": "required",
                "source_ref": "message",
                "source_quote": "fixture",
            }
        )
        item.checks.append(OptionCheck(condition=field, verdict=verdict, reason="unverified"))
    reference = ProductReference(product_id="a", option_id="option-a", shade_id="real-shade")
    read = SimpleNamespace(
        capability="product",
        operation="search",
        task_id="P",
        payload=SimpleNamespace(
            option_search=search,
            chat_context=SimpleNamespace(
                candidate_ids=["a"], filters=SimpleNamespace(price_basis="catalog_reference")
            ),
        ),
        inputs={
            "task": {
                "effective_conditions": conditions,
                "requirements": {"include_products": case != "products_withdrawn"},
            }
        },
        display=SimpleNamespace(reference_only=(reference,)),
    )
    rows = {"P": {"catalog_products": [product("a", 15000).model_dump(mode="json")]}}
    _, cards = _reference_cards([SimpleNamespace(result=read)], rows)
    assert list(cards) == expected


@pytest.mark.parametrize(
    "case,expected",
    [
        ("matched", ["a"]),
        ("wrong_category", []),
        ("texture_unknown", []),
        ("quality_error", []),
        ("excluded", []),
        ("missing_category", []),
        ("no_products", []),
    ],
)
async def test_category_reference_keeps_verified_constraints_when_fit_is_unknown(case, expected):
    from types import SimpleNamespace

    from app.schemas.catalog import OptionCheck
    from app.schemas.consultation_request import ProductReference
    from app.services.unified_response_service import _reference_cards
    from tests.test_unified_app_wiring import synthetic_shopping_result

    search = synthetic_shopping_result(reference=True)
    item = search.items[0]
    item.checks.extend(
        [
            OptionCheck(
                condition="texture",
                verdict="UNKNOWN" if case == "texture_unknown" else "MATCH",
                reason="fixture",
                source_ref="/api/products/a/options/option-a",
                source_version="option-v1",
            ),
            OptionCheck(
                condition="quality:R1",
                verdict="ERROR" if case == "quality_error" else "UNKNOWN",
                reason="personal_fit_unverified",
            ),
        ]
    )
    if case == "excluded":
        item.group = "EXCLUDED"
    conditions = [
        {
            "field": "texture",
            "value": "matte",
            "origin": "current_user",
            "strength": "required",
            "source_ref": "message",
            "source_quote": "매트",
        },
    ]
    if case != "missing_category":
        conditions.append(
            {
                "field": "category",
                "value": "lip",
                "origin": "current_user",
                "strength": "required",
                "source_ref": "message",
                "source_quote": "립",
            }
        )
    ref = ProductReference(product_id="a", option_id="option-a", shade_id="real-shade")
    read = SimpleNamespace(
        capability="product",
        operation="search",
        task_id="P",
        payload=SimpleNamespace(
            option_search=search,
            chat_context=SimpleNamespace(
                candidate_ids=["a"], filters=SimpleNamespace(price_basis="catalog_reference")
            ),
        ),
        inputs={
            "task": {
                "effective_conditions": conditions,
                "requirements": {"include_products": case != "no_products"},
            }
        },
        display=SimpleNamespace(reference_only=(ref,)),
    )
    catalog = product("a", 15000, category="skincare" if case == "wrong_category" else "lip")
    _, cards = _reference_cards(
        [SimpleNamespace(result=read)],
        {"P": {"catalog_products": [catalog.model_dump(mode="json")]}},
    )
    assert list(cards) == expected


@pytest.mark.parametrize(
    "generated_answer",
    [
        "가격과 종류를 확인한 참고 상품이며 커버력은 미확인입니다.",
        "이 제품은 커버력이 매우 좋습니다.",
    ],
)
@pytest.mark.parametrize("with_style", [False, True])
@pytest.mark.parametrize("pending_selection", [False, True])
async def test_unknown_coverage_produces_a_labelled_reference_card_not_a_recommendation(
    monkeypatch,
    generated_answer,
    with_style,
    pending_selection,
):
    from app.schemas.consultation_parent import ConsultationParent, ResultSelection
    from app.schemas.consultation_request import TaskProposal
    from app.services.unified_response_service import _read_data
    from tests.test_product_quality_service import decision, source
    from tests.test_style_recipe import video
    from tests.test_unified_app_wiring import synthetic_shopping_result
    from tests.test_unified_consultation_service import READS

    monkeypatch.setattr(get_settings(), "g5_enabled", True)
    monkeypatch.setattr(get_settings(), "g5_internal_token", "fixture")
    facts = source()
    facts.products[0].product.category = "base"
    product_question = "3만원 이하로 커버력 좋은 쿠션 추천해줘"
    style_question = "눈화장이 강조된 룩이랑 립이 강조된 룩 각각 하나씩 보여줘"
    question = f"{product_question}. {style_question}" if with_style else product_question
    tasks = [
        TaskProposal(
            task_id="P",
            capability="product",
            operation="search",
            source_quotes=(product_question,),
            conditions=(
                {"field": "category", "action": "set", "value": "base", "quote": "쿠션"},
                {"field": "product_type", "action": "set", "value": "cushion", "quote": "쿠션"},
                {"field": "max_price_krw", "action": "set", "value": 30000, "quote": "3만원 이하"},
            ),
            unresolved_requirements=(
                {"requirement_id": "R1", "text": "coverage", "quote": "커버력 좋은"},
            ),
        )
    ]
    if with_style:
        monkeypatch.setattr(get_settings(), "g8_enabled", True)
        tasks.append(
            TaskProposal(
                task_id="S",
                capability="style",
                operation="search",
                source_quotes=(style_question,),
            )
        )

    class SearchModel(SemanticModel):
        async def complete_with_tools(self, messages, tools, **kwargs):
            assert kwargs["required_tool"] == "select_looks"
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
                                        "arguments": json.dumps({"looks": [], "adjustments": []}),
                                    },
                                }
                            ]
                        },
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            }, 0.0

    model = SearchModel(
        proposed(*tasks),
        json.dumps({"decisions": [decision(verdict="UNKNOWN", evidence_id=None, quote=None)]}),
    )
    catalog = AsyncMock()
    catalog.supports_product_facts = True
    catalog.search_product_facts.return_value = facts
    catalog.get_product.return_value = facts.products[0].product
    catalog.search_options.return_value = synthetic_shopping_result(base=True)
    catalog.fetch_style_looks.return_value = [video()]
    catalog.fetch_looks.return_value = []
    captured = {}

    async def hold(packet, response, results, active, **kwargs):
        captured.update(packet=packet, results=results, data=kwargs["read_data"])
        return response

    service, _, _ = connected(
        model,
        runtime=SpecialistRuntime(catalog=catalog),
        compose=hold,
        reads=READS | {("style", "search")},
    )
    req = request()
    req.message = question
    response = await service.answer(req, OWNER)
    if with_style and pending_selection:
        parent = ConsultationParent()
        parent.result_selection = ResultSelection(version=parent.version, task_ids=["P", "S"])
        response._consultation_parent = parent
        response.option_search = None
    material = _read_data(captured["packet"], captured["results"], captured["data"])
    writer = Writer(
        output=json.dumps(
            {
                "answer": generated_answer,
                "used_evidence_ids": [material["evidence"][0]["id"]],
                "reference_product_ids": ["a"],
            }
        )
    )
    packet = replace(captured["packet"], runtime=replace(captured["packet"].runtime, llm=writer))
    answer = await compose_final_response(
        packet, response, captured["results"], AsyncMock(), read_data=captured["data"]
    )
    if with_style and pending_selection:
        assert answer.products == []
        assert answer.option_search is None
        assert answer._consultation_parent.result_selection.selected_task_id is None
        assert "항목별 후보를 구분하지 못했어요" in answer.answer
        assert not writer.calls
        return
    assert [p.id for p in answer.products] == ["a"]
    assert answer.option_search.items[0].group == "REFERENCE_ONLY"
    assert "커버력이 매우 좋습니다" not in answer.answer
    assert "확인되지 않았어요" in answer.answer
    assert "커버력 좋은" in answer.answer
    assert any(
        check.condition == "quality:R1" and check.verdict == "UNKNOWN"
        for check in answer.option_search.items[0].checks
    )
    assert answer.consultation.status == "partial"
    product_result = next(
        item.result for item in captured["results"] if item.result.capability == "product"
    )
    assert product_result.display.eligible == ()
    if with_style:
        assert "항목별 후보를 구분하지 못했어요" in answer.answer
        assert not writer.calls


def test_reference_notice_only_quotes_unknown_conditions_from_the_current_request():
    from types import SimpleNamespace

    from app.services.unified_response_service import _unknown_quality_quotes

    item = SimpleNamespace(
        product_id="a",
        group="REFERENCE_ONLY",
        checks=[
            SimpleNamespace(condition="quality:R1", verdict="UNKNOWN"),
            SimpleNamespace(condition="quality:R2", verdict="UNKNOWN"),
            SimpleNamespace(condition="quality:R3", verdict="MATCH"),
        ],
    )
    read = SimpleNamespace(
        payload=SimpleNamespace(option_search=SimpleNamespace(items=[item])),
        inputs={
            "task": {
                "unresolved_requirements": [
                    {"requirement_id": "R1", "quote": "커버력 좋은"},
                    {"requirement_id": "R2", "quote": "이전 대화의 조건"},
                    {"requirement_id": "R3", "quote": "쿠션"},
                ]
            }
        },
    )
    assert _unknown_quality_quotes(read, ["a"], "커버력 좋은 쿠션 추천") == ["커버력 좋은"]
    assert _unknown_quality_quotes(read, ["other"], "커버력 좋은 쿠션 추천") == []


@pytest.mark.parametrize(
    "candidate_count,wrong_source,wrong_identity,card_field",
    [
        (1, False, False, "selected"),
        (1, False, False, "omitted"),
        (1, False, False, "omitted_noname"),
        (2, False, False, "selected"),
        (2, False, False, "limited"),
        (2, True, False, "selected"),
        (2, False, True, "selected"),
        (2, False, False, "omitted"),
        (2, False, False, "omitted_excluded"),
        (2, False, False, "empty"),
        (2, True, False, "omitted"),
        (2, False, False, "ambiguous"),
    ],
)
async def test_unverified_moisturizing_remains_visible_as_a_reference_card(
    candidate_count, wrong_source, wrong_identity, card_field
):
    from app.schemas.catalog import OptionCheck
    from app.services.unified_response_service import _read_data
    from tests.test_unified_app_wiring import synthetic_shopping_result

    model = SemanticModel(
        proposed(
            task(
                "product",
                "search",
                "P",
                conditions=(
                    condition("category", "base"),
                    condition("product_type", "cushion"),
                    condition("max_price_krw", 30000),
                    condition("moisturizing", True),
                ),
            )
        )
    )
    catalog = AsyncMock()
    catalog.supports_product_facts = False

    def catalog_product(pid):
        result = product(pid, 15000, category="base")
        if pid == "b" and card_field == "ambiguous":
            result.name = "a"
        return result

    catalog.get_product.side_effect = catalog_product
    search = synthetic_shopping_result(base=True, reference=True)
    search.items[0].checks.append(
        OptionCheck(condition="moisturizing", verdict="UNKNOWN", reason="unverified")
    )
    if candidate_count == 2:
        second = search.items[0].model_copy(deep=True)
        second.product_id, second.option_id = "b", "option-b"
        second.price.source_ref = "/api/products/b"
        for check in second.checks:
            if check.condition == "price" and not wrong_source:
                check.source_ref = "/api/products/b"
            elif check.condition == "texture":
                check.source_ref = "https://catalog.test/product/b"
        search.items.append(second)
        search.checked_scope.candidate_products = 2
        search.checked_scope.candidate_options = search.checked_scope.checked_options = 2
    catalog.search_options.return_value = search
    captured = {}

    async def hold(packet, response, results, active, **kwargs):
        captured.update(packet=packet, results=results, data=kwargs["read_data"])
        return response

    service, _, _ = connected(model, runtime=SpecialistRuntime(catalog=catalog), compose=hold)
    response = await service.answer(request(), OWNER)
    if card_field == "limited":
        captured["data"]["_reference_count"] = 1
    material = _read_data(captured["packet"], captured["results"], captured["data"])
    draft = {
        "answer": (
            "상품을 고르지 못했어요."
            if card_field == "omitted_noname"
            else "상품 a와 b는 제외해야 합니다."
            if card_field == "omitted_excluded"
            else "참고 상품 a와 b는 종류와 가격이 확인됐지만 보습 여부는 미확인입니다."
            if candidate_count == 2 and not wrong_identity and card_field != "ambiguous"
            else "참고 상품 a는 종류와 가격이 확인됐지만 보습 여부는 미확인입니다."
        ),
        "used_evidence_ids": [material["evidence"][0]["id"]],
    }
    if card_field not in {"omitted", "omitted_noname", "omitted_excluded", "ambiguous"}:
        draft["reference_product_ids"] = (
            []
            if card_field == "empty"
            else ["b"]
            if wrong_identity
            else ["a", "b"][:candidate_count]
        )
    writer = Writer(output=json.dumps(draft))
    packet = replace(captured["packet"], runtime=replace(captured["packet"].runtime, llm=writer))
    if (
        wrong_source
        or wrong_identity
        or card_field in {"ambiguous", "omitted", "omitted_excluded", "empty"}
    ):
        expected = (
            "missing_reference_selection"
            if card_field in {"ambiguous", "omitted", "omitted_excluded"}
            else "empty_reference_selection"
            if card_field == "empty"
            else "invalid_reference_cards"
            if wrong_source
            else "reference_name_mismatch"
        )
        with pytest.raises(FinalResponseUnavailable, match=expected):
            await compose_final_response(
                packet, response, captured["results"], AsyncMock(), read_data=captured["data"]
            )
        return
    answer = await compose_final_response(
        packet, response, captured["results"], AsyncMock(), read_data=captured["data"]
    )
    if card_field == "omitted_noname":
        assert answer.products == [] and answer.answer == draft["answer"]
        return
    expected_count = 1 if card_field == "limited" else candidate_count
    assert [p.id for p in answer.products] == ["a", "b"][:expected_count]
    if card_field == "limited":
        assert "Catalog Brand b" not in answer.answer
    assert all(p.name in answer.answer for p in answer.products)
    assert all(item.group == "REFERENCE_ONLY" for item in answer.option_search.items)
    assert all(
        any(c.condition == "moisturizing" and c.verdict == "UNKNOWN" for c in item.checks)
        for item in answer.option_search.items
    )
    assert captured["results"][0].result.display.eligible == ()


@pytest.mark.parametrize(
    "scope,texture", [("a", "velvet"), ("other", "velvet"), (None, "velvet"), ("a", None)]
)
async def test_empty_result_exposes_only_relevant_scoped_catalog_attributes(scope, texture):
    from app.schemas.catalog import OptionSearchRequest
    from app.services.unified_response_service import _read_data, _reference_cards
    from tests.test_common_specialist_contracts import option_result

    row = product("a", 8000, category="base").model_copy(update={"texture": texture})
    model = SemanticModel(
        proposed(
            task(
                "product",
                "search",
                "P",
                conditions=(
                    condition("category", "base"),
                    condition("product_type", "cushion"),
                    condition("texture", "matte"),
                    condition("max_price_krw", 30000),
                ),
                references=(ref("product"),),
            )
        )
    )
    catalog, captured = AsyncMock(), {}
    catalog.get_product.return_value = row
    catalog.search_products.return_value = [row]
    catalog.search_options.return_value = option_result(())

    async def hold(packet, response, results, active, **kwargs):
        captured.update(packet=packet, results=results, data=kwargs["read_data"])
        return response

    service, _, _ = connected(
        model,
        state=CanonicalRequestState(**selected_product("a")),
        runtime=SpecialistRuntime(catalog=catalog),
        compose=hold,
    )
    response = await service.answer(request(), OWNER)
    accepted = captured["results"][0]
    result = accepted.result.model_copy(deep=True)
    result.payload.option_search.effective_request = OptionSearchRequest(
        category="base",
        texture="matte",
        product_ids=[scope] if scope else None,
    )
    changed = replace(accepted, result=result, result_fingerprint=fingerprint(result))
    captured["data"]["P"]["result_fingerprint"] = changed.result_fingerprint
    captured["data"]["P"]["catalog_products"] = [
        row.model_dump(mode="json", by_alias=True),
        product("unrelated", 8000).model_dump(mode="json", by_alias=True),
    ]
    before = fingerprint(captured["data"])
    data = _read_data(captured["packet"], [changed], captured["data"])["reads"][0]["data"]
    assert data["checked_product_attributes"] == (
        [
            {
                "productId": "a",
                "brand": row.brand,
                "name": row.name,
                "registeredTexture": "velvet",
                "requestedTexture": "matte",
            }
        ]
        if scope == "a" and texture
        else []
    )
    assert data["recommendation_candidates"] == [] and data["reference_candidates"] == []
    assert response.products == [] and _reference_cards([changed], captured["data"])[1] == {}
    assert fingerprint(captured["data"]) == before


@pytest.mark.parametrize("mismatch", [None, "option", "value", "source", "missing", "excluded"])
async def test_profile_reference_cards_require_exact_condition_and_source_proof(mismatch):
    from app.services.unified_response_service import _reference_cards
    from tests.test_specialist_read_boundary import profile_reference_tools

    catalog, skincare = profile_reference_tools()
    model = SemanticModel(
        proposed(
            task(
                "product",
                "recommend_profile",
                "P",
                conditions=(
                    condition("category", "skincare"),
                    condition("skin_goals", ["dryness"]),
                    condition("max_price_krw", 20000),
                    condition("price_basis", "collected_snapshot"),
                    condition("product_requirement", {"kind": "cream"}),
                ),
            )
        )
    )
    captured = {}

    async def hold(packet, response, results, active, **kwargs):
        captured.update(packet=packet, results=results, data=kwargs["read_data"])
        return response

    service, _, _ = connected(
        model, runtime=SpecialistRuntime(catalog=catalog, skincare=skincare), compose=hold
    )
    response = await service.answer(request(), OWNER)
    accepted = captured["results"][0]
    read = accepted.result.model_copy(deep=True)
    proof = next(e for e in read.condition_checks if e.field == "max_price_krw")
    if mismatch == "option":
        changed_proof = proof.model_copy(
            update={
                "subject": proof.subject.model_copy(update={"option_id": "different"}),
            }
        )
        read.condition_checks = tuple(
            changed_proof if e is proof else e for e in read.condition_checks
        )
    elif mismatch == "value":
        changed_proof = proof.model_copy(update={"value_fingerprint": fingerprint(99999)})
        read.condition_checks = tuple(
            changed_proof if e is proof else e for e in read.condition_checks
        )
    elif mismatch == "source":
        proof.check.source_version = "different"
    elif mismatch == "missing":
        read.condition_checks = tuple(e for e in read.condition_checks if e is not proof)
    elif mismatch == "excluded":
        read.payload.option_search.items[0].group = "EXCLUDED"
    changed = replace(accepted, result=read, result_fingerprint=fingerprint(read))
    _, cards = _reference_cards([changed], captured["data"])
    assert list(cards) == ([] if mismatch else ["p1"])
    if mismatch:
        return
    from app.services.unified_response_service import _read_data

    material = _read_data(captured["packet"], captured["results"], captured["data"])
    writer = Writer(
        output=json.dumps(
            {
                "answer": "Fixture skincare reference",
                "used_evidence_ids": [material["evidence"][0]["id"]],
                "reference_product_ids": ["p1"],
            }
        )
    )
    packet = replace(captured["packet"], runtime=replace(captured["packet"].runtime, llm=writer))
    answer = await compose_final_response(
        packet, response, captured["results"], AsyncMock(), read_data=captured["data"]
    )
    assert [p.id for p in answer.products] == ["p1"]
    assert answer.option_search.items[0].group == "REFERENCE_ONLY"
    assert answer.consultation.status == "partial" and response.products == []


@pytest.mark.parametrize("price_known", [True, False])
async def test_final_material_uses_exact_option_price_instead_of_product_floor(price_known):
    from datetime import datetime

    from app.services.unified_response_service import _read_data
    from tests.test_common_specialist_contracts import option_result

    options = option_result()
    options.products[0].price_krw = 8000
    item = options.items[0]
    item.price.amount_krw = 24000
    item.price.requested_basis = "catalog_reference"
    item.price.observed_at_raw = datetime(2026, 10, 27, 18, 38, 19)
    check = item.checks[-1]
    check.reason = "registered_option_reference" if price_known else "option_price_unavailable"
    check.verdict = "MATCH" if price_known else "UNKNOWN"
    check.source_ref, check.source_version = item.price.source_ref, item.price.source_version
    item.group = "ELIGIBLE" if price_known else "REFERENCE_ONLY"
    catalog, captured = AsyncMock(), {}
    catalog.search_options.return_value = options
    model = SemanticModel(
        proposed(
            task(
                "product",
                "search",
                "P",
                conditions=(
                    condition("category", "skincare"),
                    condition("max_price_krw", 30000),
                    condition("price_basis", "catalog_reference"),
                ),
            )
        )
    )

    async def hold(packet, response, results, active, **kwargs):
        captured.update(packet=packet, results=results, data=kwargs["read_data"])
        return response

    service, _, _ = connected(model, runtime=SpecialistRuntime(catalog=catalog), compose=hold)
    await service.answer(request(), OWNER)
    data = _read_data(captured["packet"], captured["results"], captured["data"])["reads"][0]["data"]
    assert len(data["recommendation_candidates"]) == (1 if price_known else 0)
    if price_known:
        candidate = data["recommendation_candidates"][0]
        assert candidate["optionId"] == "sale-1"
        assert candidate["price"]["amountKRW"] == 24000
        assert candidate["price"]["observedBasis"] == "collected_snapshot"
        assert candidate["price"]["sourceRef"] == item.price.source_ref
        assert candidate["price"]["observedAtRaw"] == "2026-10-27T18:38:19"
    assert options.products[0].price_krw == 8000


@pytest.mark.parametrize("bounded", [False, True])
async def test_existing_assessment_keeps_three_targets_and_separates_two_review_sources(
    monkeypatch,
    bounded,
):
    from app.schemas.consultation_request import (
        ProductReference,
        ResultSetReference,
        ResultSnapshot,
    )
    from app.schemas.skincare_recommendation import SkincareRecommendation
    from app.services.unified_response_service import _read_data
    from tests.test_specialist_read_boundary import bounded_profile_tools

    monkeypatch.setattr(get_settings(), "g5_enabled", True)
    monkeypatch.setattr(get_settings(), "g5_internal_token", "fixture")
    catalog, skincare, options, decisions = bounded_profile_tools()
    if not bounded:
        result = await catalog.search_product_facts({"skincare": {}})
        skincare.recommend.return_value = SkincareRecommendation.model_validate(
            result.recommendation,
        )
    snapshot = ResultSnapshot(
        snapshot_id="shown",
        revision=1,
        display_unit="product_card",
        source_task_id="previous",
        entities=tuple(ProductReference(product_id=p.id) for p in options.products),
    )
    state = (
        CanonicalRequestState(result_snapshots=(snapshot,)) if bounded else CanonicalRequestState()
    )
    references = (
        tuple(
            ResultSetReference(
                snapshot_id="shown", revision=1, display_unit="product_card", position=i
            )
            for i in range(1, 4)
        )
        if bounded
        else ()
    )
    model = SemanticModel(
        proposed(
            task(
                "product",
                "recommend_profile",
                "P",
                references=references,
                conditions=(
                    condition("category", "skincare"),
                    condition("skin_goals", ["dryness"]),
                    condition("product_requirement", {"kind": "cream"}),
                ),
                unresolved_requirements=(
                    {"requirement_id": "R1", "text": "light finish", "quote": "fixture"},
                ),
            )
        ),
        json.dumps({"decisions": decisions}),
    )
    captured = {}

    async def hold(packet, response, results, active, **kwargs):
        captured.update(packet=packet, results=results, data=kwargs["read_data"])
        return response

    service, _, _ = connected(
        model,
        state=state,
        runtime=SpecialistRuntime(catalog=catalog, skincare=skincare),
        compose=hold,
    )
    response = await service.answer(request(), OWNER)
    before = fingerprint(([r.result for r in captured["results"]], response))
    captured["data"]["P"]["product_review_facts"].append(
        {
            "productId": "outside",
            "evidenceId": "outside",
            "text": "Unrelated fact",
        }
    )
    material = _read_data(captured["packet"], captured["results"], captured["data"])
    data = material["reads"][0]["data"]
    if bounded:
        targets = data["existing_candidate_assessment"]
        assert [t["productId"] for t in targets] == ["p1", "p2", "p3"]
        assert [len(t["review_facts"]) for t in targets] == [1, 1, 0]
        assert all(f["productId"] == t["productId"] for t in targets for f in t["review_facts"])
        assert targets[2]["quality_checks"][0]["verdict"] == "UNKNOWN"
        assert all(t["name"] for t in targets)
        writer = Writer()
        packet = replace(
            captured["packet"], runtime=replace(captured["packet"].runtime, llm=writer)
        )
        await compose_final_response(
            packet, response, captured["results"], AsyncMock(), read_data=captured["data"]
        )
        assert "address every target briefly" in writer.calls[0][0][0]["content"]
        assert "focus on that choice instead" in writer.calls[0][0][0]["content"]
    else:
        assert "existing_candidate_assessment" not in data
    assert fingerprint(([r.result for r in captured["results"]], response)) == before


async def test_single_ingredient_reply_does_not_add_product_assessment_scope():
    from app.services.unified_response_service import _read_data

    packet, _, captured, _ = await fixture()
    material = _read_data(packet, captured["results"], captured["read_data"])
    assert all("existing_candidate_assessment" not in read["data"] for read in material["reads"])


class Writer:
    configured = True

    def __init__(self, *, output=None, error=None, usage=None, mutate=None, function_name=None):
        self.output, self.error, self.mutate = output, error, mutate
        self.usage = usage if usage is not None else {"input_tokens": 10, "output_tokens": 4}
        self.calls = []
        self.function_name, self.tools = function_name, []

    async def complete_with_usage(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        if self.mutate:
            self.mutate()
        if self.error:
            raise self.error
        material = json.loads(messages[1]["content"])
        output = (
            self.output
            if self.output is not None
            else json.dumps(
                {
                    "answer": "A final answer based on supplied data",
                    "used_evidence_ids": [material["evidence"][0]["id"]],
                }
            )
        )
        return output, self.usage

    async def complete_with_tools(self, messages, tools, *, required_tool, max_output_tokens):
        self.tools.append((tools, required_tool))
        text, usage = await self.complete_with_usage(messages, max_output_tokens=max_output_tokens)
        return {
            "choices": [
                {
                    "message": {
                        "tool_calls": [
                            {
                                "type": "function",
                                "function": {
                                    "name": self.function_name or required_tool,
                                    "arguments": text,
                                },
                            }
                        ]
                    }
                }
            ],
            "usage": usage,
        }, 0.0


async def test_unreviewed_video_advice_preserves_the_specialist_answer():
    from tests.test_specialist_read_boundary import selected_look
    from tests.test_style_recipe import StyleCatalog

    model = SemanticModel(
        proposed(
            task(
                "style",
                "advice",
                "S",
                references=(ref("look"),),
                style_focus={
                    "operation": "advice",
                    "zone": "eyeshadow",
                    "advice_kind": "technique",
                    "allow_general": True,
                },
            )
        )
    )

    class UnfoundedWriter(Writer):
        async def complete_with_usage(self, messages, **kwargs):
            material = json.loads(messages[1]["content"])
            self.output = json.dumps(
                {
                    "answer": "The video shows eyeshadow applied before eyeliner.",
                    "used_evidence_ids": [material["evidence"][0]["id"]],
                }
            )
            return await super().complete_with_usage(messages, **kwargs)

    writer = UnfoundedWriter()
    checked = AsyncMock()

    async def compose(packet, response, results, active, **kwargs):
        packet = replace(packet, runtime=replace(packet.runtime, llm=writer))
        result = await compose_final_response(packet, response, results, checked, **kwargs)
        assert result.answer == response.answer
        return result

    service, _, _ = connected(
        model,
        runtime=SpecialistRuntime(catalog=StyleCatalog()),
        state=CanonicalRequestState(**selected_look()),
        compose=compose,
    )

    result = await service.answer(request(), OWNER)

    assert result.style_recipe.basis == "video_metadata"
    assert result.style_recipe.video_analyzed is False
    assert writer.calls == []
    checked.assert_awaited_once()


@pytest.mark.parametrize("trusted", [False, True])
async def test_video_registered_products_keep_unverified_use_notice(trusted):
    from tests.test_specialist_read_boundary import selected_look
    from tests.test_style_recipe import StyleCatalog, video

    look = video()
    if trusted:
        look.id = "-sEFzOlm5xg"
    model = SemanticModel(
        proposed(task("style", "registered_products", "S", references=(ref("look"),)))
    )
    writer = Writer()
    checked = AsyncMock()

    async def compose(packet, response, results, active, **kwargs):
        packet = replace(packet, runtime=replace(packet.runtime, llm=writer))
        return await compose_final_response(packet, response, results, checked, **kwargs)

    service, _, _ = connected(
        model,
        runtime=SpecialistRuntime(catalog=StyleCatalog(look)),
        state=CanonicalRequestState(**selected_look(look.id)),
        compose=compose,
    )

    result = await service.answer(request(), OWNER)

    assert result.style_recipe.product_usage_trusted is trusted
    assert ("실제 사용 여부는 확인되지" in result.answer) is not trusted
    assert len(writer.calls) == int(trusted)
    if not trusted:
        checked.assert_awaited_once()


async def fixture(
    *,
    operation="ingredient_check",
    unresolved=False,
    limits=None,
    reviewed=True,
    identity_mode=None,
    operator="includes",
    missing_product=False,
):
    catalog = AsyncMock()
    catalog.get_product.return_value = None if missing_product else product("a", 15000)
    raw = evidence(
        shade="real-shade",
        name="향료",
        operator=operator,
        reviewStatus="verified" if reviewed else "unreviewed",
        **(
            {
                "verdict": "UNKNOWN",
                "ingredientCoverage": "partial",
                "normalizationStatus": "unverified",
                "reason": "absence_not_verifiable",
                "ingredients": [{"name": "정제수", "sequence": 1}],
            }
            if unresolved
            else {}
        ),
    )
    if identity_mode:
        identity = {
            "mfdsIngredientId": 1,
            "nameKo": "정제수",
            "sourceHash": "a" * 64,
            "matchMethod": "standard_name",
            "ruleVersion": "test-only",
        }
        raw["ingredients"][0]["identity"] = identity
        raw["conditions"][0]["queryIdentity"] = {
            **identity,
            "mfdsIngredientId": 2 if identity_mode == "absent" else 1,
            "nameKo": "향료",
            "sourceHash": "b" * 64,
        }
        if identity_mode == "absent":
            raw["verdict"] = "NOT_MATCH" if operator == "includes" else "MATCH"
            raw["reason"] = "ingredient_absent_registered_list"
            raw["conditions"][0].update(verdict=raw["verdict"], reason=raw["reason"])
    catalog.get_ingredients.return_value = CatalogIngredients.model_validate(raw)
    model = SemanticModel(
        proposed(
            task(
                "product",
                operation,
                "T1",
                references=(ref(),),
                conditions=(
                    condition(
                        "ingredient_conditions",
                        [{"ingredient_name": "향료", "operator": operator}],
                    ),
                )
                if operation == "ingredient_check"
                else (),
            )
        )
    )
    captured = {}

    async def hold(packet, response, results, active, **kwargs):
        captured.update(results=results, read_data=kwargs["read_data"])
        return response

    service, events, packets = connected(
        model,
        runtime=SpecialistRuntime(catalog=catalog),
        state=CanonicalRequestState(**selected_product("a", "real-shade")),
        compose=hold,
        limits=limits,
    )
    response = await service.answer(request(), OWNER)
    return packets[0], response, captured, events


async def test_final_writer_gets_actual_data_and_changes_only_the_answer():
    packet, response, captured, _ = await fixture(unresolved=True)
    writer = Writer()
    packet = replace(packet, runtime=replace(packet.runtime, llm=writer))
    before = response.model_dump(mode="json")
    response.answer = "legacy sentence must not become source data"
    before["answer"] = response.answer
    result = await compose_final_response(
        packet, response, captured["results"], AsyncMock(), read_data=captured["read_data"]
    )
    after = result.model_dump(mode="json")
    assert after.pop("answer") == "A final answer based on supplied data"
    before.pop("answer")
    assert after == before and result is not response
    material = json.loads(writer.calls[0][0][1]["content"])
    assert material["reads"][0]["outcome"] == "partial"
    assert result.result_type == "product_detail"
    projected = material["reads"][0]["data"]["ingredient_results"][0]
    assert projected["conditions"][0]["presence"] == "unknown"
    assert "sourceVerdict" not in projected
    assert "legacy sentence must not become source data" not in writer.calls[0][0][1]["content"]
    assert "When general_guidance is supplied" not in writer.calls[0][0][0]["content"]
    assert packet.budget.snapshot().model_calls == 2
    assert writer.calls[0][1] == {"max_output_tokens": 4096}
    assert writer.tools[0][1] == "write_final_answer"
    assert [t["function"]["name"] for t in writer.tools[0][0]] == ["write_final_answer"]


@pytest.mark.parametrize("include_guidance", [True, False])
@pytest.mark.parametrize("persistent", [False, True])
async def test_final_writer_receives_scoped_explanation_and_separate_product_facts(
    monkeypatch, include_guidance, persistent
):
    from uuid import uuid4

    monkeypatch.setattr(get_settings(), "g8_enabled", True)
    model = SemanticModel(
        proposed(
            task("general", "explain", "G"),
            task("product", "price", "P", references=(ref(),)),
        ),
        "Ordinary explanation without product claims",
    )
    catalog = AsyncMock()
    catalog.get_product.return_value = product("a", 12000)
    captured = {}

    async def hold(packet, response, results, active, **kwargs):
        captured.update(results=results, read_data=kwargs["read_data"])
        return response

    service, _, packets = connected(
        model,
        runtime=SpecialistRuntime(catalog=catalog),
        state=CanonicalRequestState(**selected_product("a", "real-shade")),
        compose=hold,
    )
    response = await service.answer(request(), OWNER)
    from app.services.unified_response_service import _read_data

    material = _read_data(packets[0], captured["results"], captured["read_data"])
    guidance = next(e["id"] for e in material["evidence"] if e["source_kind"] == "general_guidance")
    product_evidence = next(
        e["id"] for e in material["evidence"] if e["source_kind"] == "catalog_api"
    )
    writer = Writer(
        output=json.dumps(
            {
                "answer": "Ordinary explanation and verified product details",
                "used_evidence_ids": [guidance, product_evidence]
                if include_guidance
                else [product_evidence],
            }
        )
    )
    packet = replace(packets[0], runtime=replace(packets[0].runtime, llm=writer))
    if persistent:
        packet.envelope.request.conversation_id = uuid4()
    if not include_guidance and not persistent:
        with pytest.raises(FinalResponseUnavailable, match="missing_general_guidance"):
            await compose_final_response(
                packet, response, captured["results"], AsyncMock(), read_data=captured["read_data"]
            )
        fallback = partial_read_fallback(response)
        assert "Ordinary explanation without product claims" in fallback.answer
        assert fallback.products[0].id == "a"
        return
    final = await compose_final_response(
        packet,
        response,
        captured["results"],
        AsyncMock(),
        read_data=captured["read_data"],
    )
    material = json.loads(writer.calls[0][0][1]["content"])
    assert (
        "When general_guidance is supplied" in writer.calls[0][0][0]["content"]
    ) is not persistent
    reads = {row["task_id"]: row for row in material["reads"]}
    assert reads["G"]["data"] == {
        "catalog_products": [],
        "general_guidance": "Ordinary explanation without product claims",
    }
    assert reads["P"]["data"]["catalog_products"][0]["id"] == "a"
    assert "general_guidance" not in reads["P"]["data"]
    assert {row["source_kind"] for row in material["evidence"]} == {
        "general_guidance",
        "catalog_api",
    }
    assert final.products[0].id == "a" and packet.budget.snapshot().model_calls == 3


async def test_final_writer_receives_actual_catalog_price_not_just_a_display_card():
    packet, response, captured, _ = await fixture(operation="price")
    writer = Writer()
    packet = replace(packet, runtime=replace(packet.runtime, llm=writer))
    await compose_final_response(
        packet, response, captured["results"], AsyncMock(), read_data=captured["read_data"]
    )
    material = json.loads(writer.calls[0][0][1]["content"])
    actual = material["reads"][0]["data"]["catalog_products"][0]
    assert actual["id"] == "a" and actual["price_krw"] == 15000


async def test_missing_read_can_explain_the_gap_without_inventing_an_evidence_id():
    packet, response, captured, _ = await fixture(operation="price", missing_product=True)
    writer = Writer(
        output=json.dumps(
            {
                "answer": "Requested data is unavailable",
                "used_evidence_ids": [],
            }
        )
    )
    packet = replace(packet, runtime=replace(packet.runtime, llm=writer))
    result = await compose_final_response(
        packet, response, captured["results"], AsyncMock(), read_data=captured["read_data"]
    )
    assert result.answer == "Requested data is unavailable"
    fields = writer.tools[0][0][0]["function"]["parameters"]["properties"]
    assert fields["used_evidence_ids"]["maxItems"] == 0
    assert "enum" not in fields["used_evidence_ids"]["items"]


@pytest.mark.parametrize("unresolved", [True, False])
@pytest.mark.parametrize("operator", ["includes", "excludes"])
async def test_registered_list_fact_does_not_change_whole_product_verdict(unresolved, operator):
    packet, response, captured, _ = await fixture(
        unresolved=unresolved,
        operator=operator,
        identity_mode="absent" if unresolved else None,
    )
    writer = Writer()
    packet = replace(packet, runtime=replace(packet.runtime, llm=writer))
    source = captured["results"][0].result.payload.ingredient_results[0]
    before = source.model_dump(mode="json", by_alias=True)
    await compose_final_response(
        packet, response, captured["results"], AsyncMock(), read_data=captured["read_data"]
    )
    material = json.loads(writer.calls[0][0][1]["content"])
    projected = material["reads"][0]["data"]["ingredient_results"][0]
    assert projected["recordsVerified"] is True
    assert "sourceVerdict" not in projected and "reason" not in projected
    assert projected["coveragePolicy"] == "complete_registered_list_20261201"
    assert projected["conditions"] == [
        {
            "ingredientName": "향료",
            "operator": operator,
            "presence": "absent" if unresolved else "present",
        }
    ]
    assert projected["publicSource"] == source.source
    assert [i["name"] for i in projected["ingredients"]] == [
        i["name"] for i in before["ingredients"]
    ]
    assert all("identity" not in i for i in projected["ingredients"])
    assert all("queryIdentity" not in c for c in projected["conditions"])
    assert "reviewRef" not in projected and "normalizationStatus" not in projected
    assert source.model_dump(mode="json", by_alias=True) == before


async def test_unreviewed_source_cannot_become_a_verified_list_observation():
    packet, response, captured, _ = await fixture(unresolved=True, reviewed=False)
    writer = Writer()
    packet = replace(packet, runtime=replace(packet.runtime, llm=writer))
    await compose_final_response(
        packet, response, captured["results"], AsyncMock(), read_data=captured["read_data"]
    )
    material = json.loads(writer.calls[0][0][1]["content"])
    projected = material["reads"][0]["data"]["ingredient_results"][0]
    assert projected["recordsVerified"] is False
    assert "sourceVerdict" not in projected
    assert projected["coveragePolicy"] == "source_only"
    assert projected["conditions"][0]["presence"] == "unknown"
    assert projected["publicSource"] is None


@pytest.mark.parametrize(
    "identity_mode,operator,expected_presence",
    [
        ("absent", "includes", "absent"),
        ("absent", "excludes", "absent"),
        ("different_version", "includes", "unknown"),
    ],
)
async def test_complete_list_policy_preserves_raw_verdict_and_identity_conflicts(
    identity_mode,
    operator,
    expected_presence,
):
    packet, response, captured, _ = await fixture(
        unresolved=True, identity_mode=identity_mode, operator=operator
    )
    writer = Writer()
    packet = replace(packet, runtime=replace(packet.runtime, llm=writer))
    await compose_final_response(
        packet, response, captured["results"], AsyncMock(), read_data=captured["read_data"]
    )
    material = json.loads(writer.calls[0][0][1]["content"])
    projected = material["reads"][0]["data"]["ingredient_results"][0]
    assert "sourceVerdict" not in projected
    assert projected["conditions"][0]["presence"] == expected_presence
    assert response.ingredient_results[0].verdict == (
        ("NOT_MATCH" if operator == "includes" else "MATCH")
        if identity_mode == "absent"
        else "UNKNOWN"
    )
    assert response.ingredient_results[0].ingredient_coverage == "partial"


@pytest.mark.parametrize("operator", ["includes", "excludes"])
@pytest.mark.parametrize(
    "invalid",
    [
        None,
        "product",
        "option",
        "shade",
        "identity",
        "review",
        "error",
        "synthetic",
        "old_api_unknown",
    ],
)
async def test_shared_ingredient_policy_preserves_source_and_blocks_invalid_evidence(
    operator,
    invalid,
):
    from app.services.ingredient_evidence_policy import ingredient_condition_verdict
    from app.services.unified_response_service import _ingredient_data

    _, response, captured, _ = await fixture(
        unresolved=True,
        identity_mode="absent",
        operator=operator,
    )
    source = response.ingredient_results[0].model_copy(deep=True)
    condition = source.conditions[0]
    if invalid in {"product", "option", "shade"}:
        setattr(condition, invalid + "_id", "different")
    elif invalid == "identity":
        condition.query_identity = None
        source.verdict = condition.verdict = "UNKNOWN"
        source.reason = condition.reason = "ingredient_identity_unresolved"
    elif invalid == "review":
        source.review_status = "unreviewed"
    elif invalid == "error":
        source.status = "error"
    elif invalid == "synthetic":
        condition.synthetic = not source.synthetic
    elif invalid == "old_api_unknown":
        source.verdict = condition.verdict = "UNKNOWN"
        source.reason = condition.reason = "absence_not_verifiable"
    before = source.model_dump(mode="json")
    expected = (
        ("ERROR" if invalid == "error" else "UNKNOWN")
        if invalid
        else ("NOT_MATCH" if operator == "includes" else "MATCH")
    )
    assert ingredient_condition_verdict(source, condition) == expected
    projected = _ingredient_data(source)["conditions"][0]
    assert projected["presence"] == (
        "error" if invalid == "error" else "unknown" if invalid else "absent"
    )
    old_fields = {"policyVerdict", "registeredListObservation", "verdict", "reason"}
    assert not old_fields & projected.keys()
    assert source.model_dump(mode="json") == before
    assert captured["results"][0].result.outcome == "fulfilled"


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://catalog.example/a#ingredients", "https://catalog.example/a#ingredients"),
        ("http://catalog.example/a", "http://catalog.example/a"),
        ("/api/products/a", None),
        ("file:///private", None),
        ("https://localhost/a", None),
        ("https://127.0.0.1/a", None),
        ("http://10.0.0.1/a", None),
        ("https://catalog.internal/a", None),
        ("https://user:password@catalog.example/a", None),
        ("https://[invalid", None),
    ],
)
async def test_final_ingredient_source_is_public_and_does_not_change_raw_record(url, expected):
    from app.services.unified_response_service import _ingredient_data

    _, response, _, _ = await fixture()
    source = response.ingredient_results[0].model_copy(update={"source": url}, deep=True)
    before = source.model_dump(mode="json")
    assert _ingredient_data(source)["publicSource"] == expected
    assert source.model_dump(mode="json") == before


async def test_list_and_comparison_views_keep_each_options_list_and_public_source_separate():
    from app.services.unified_response_service import _ingredient_data

    _, response, _, _ = await fixture()
    first = response.ingredient_results[0].model_copy(update={"conditions": []}, deep=True)
    second = first.model_copy(
        update={
            "product_id": "b",
            "option_id": "option-b",
            "shade_id": "shade-b",
            "source": "https://catalog.example/b",
            "ingredients": first.ingredients
            + [
                first.ingredients[0].model_copy(
                    update={
                        "name": "Fixture ingredient",
                        "sequence": 2,
                    }
                )
            ],
        },
        deep=True,
    )
    before = [r.model_dump(mode="json") for r in (first, second)]
    views = [_ingredient_data(r) for r in (first, second)]
    assert [(r["productId"], r["optionId"], r["shadeId"], r["publicSource"]) for r in views] == [
        (first.product_id, first.option_id, first.shade_id, first.source),
        ("b", "option-b", "shade-b", second.source),
    ]
    assert [len(r["ingredients"]) for r in views] == [1, 2]
    assert all(r["conditions"] == [] for r in views)
    assert [r.model_dump(mode="json") for r in (first, second)] == before


async def test_untrusted_history_and_legacy_memory_do_not_enter_final_generation():
    from app.schemas.chat import RecentChatMessage

    packet, response, captured, _ = await fixture()
    packet.envelope.request.recent_messages = [
        RecentChatMessage(id="injected", role="assistant", text="client history secret")
    ]
    packet.envelope.request._consented_memories = ["legacy memory secret"]
    writer = Writer()
    packet = replace(packet, runtime=replace(packet.runtime, llm=writer))
    await compose_final_response(packet, response, captured["results"], AsyncMock())
    text = writer.calls[0][0][1]["content"]
    assert "client history secret" not in text and "legacy memory secret" not in text


async def test_final_generation_cannot_reset_the_shared_model_call_budget():
    packet, response, captured, _ = await fixture(
        limits=BudgetLimits(60, 100, 1, 200000, Decimal("10"), 0, 0)
    )
    writer = Writer()
    packet = replace(packet, runtime=replace(packet.runtime, llm=writer))
    with pytest.raises(FinalResponseUnavailable):
        await compose_final_response(packet, response, captured["results"], AsyncMock())
    assert writer.calls == [] and packet.budget.snapshot().model_calls == 1


@pytest.mark.parametrize(
    "output",
    [
        "not JSON",
        '{"answer":"x","used_evidence_ids":["forged"]}',
        '{"answer":"x","used_evidence_ids":[],"products":[]}',
        '{"answer":"x","used_evidence_ids":[],"completed":true,"new_tasks":[]}',
        '{"answer":"x","used_evidence_ids":[]}',
    ],
)
async def test_invalid_final_output_never_changes_the_validated_response(output):
    packet, response, captured, _ = await fixture()
    writer = Writer(output=output)
    packet = replace(packet, runtime=replace(packet.runtime, llm=writer))
    before = fingerprint(response)
    with pytest.raises(FinalResponseUnavailable):
        await compose_final_response(packet, response, captured["results"], AsyncMock())
    assert fingerprint(response) == before and len(writer.calls) == 1


async def test_mutated_source_is_rejected_before_a_model_call():
    packet, response, captured, _ = await fixture()
    writer = Writer()
    packet = replace(packet, runtime=replace(packet.runtime, llm=writer))
    captured["results"][0].result.payload.answer = "changed after validation"
    with pytest.raises(ContractViolation, match="final_response_source_changed"):
        await compose_final_response(packet, response, captured["results"], AsyncMock())
    assert writer.calls == []


async def test_final_format_function_cannot_be_replaced_with_an_action():
    packet, response, captured, _ = await fixture()
    writer = Writer(function_name="execute_ar")
    packet = replace(packet, runtime=replace(packet.runtime, llm=writer))
    with pytest.raises(FinalResponseUnavailable, match="unexpected_function"):
        await compose_final_response(packet, response, captured["results"], AsyncMock())
    assert len(writer.calls) == 1


async def test_scope_mismatch_cannot_feed_another_requests_result_to_the_model():
    packet, response, captured, _ = await fixture()
    other, _, _, _ = await fixture()
    writer = Writer()
    other = replace(other, runtime=replace(other.runtime, llm=writer))
    with pytest.raises(ContractViolation, match="final_response_scope_mismatch"):
        await compose_final_response(other, response, captured["results"], AsyncMock())
    assert writer.calls == []


async def test_changed_response_during_generation_is_not_returned():
    packet, response, captured, _ = await fixture()
    writer = Writer(mutate=lambda: setattr(response, "answer", "concurrent mutation"))
    packet = replace(packet, runtime=replace(packet.runtime, llm=writer))
    with pytest.raises(ContractViolation, match="final_response_source_changed"):
        await compose_final_response(packet, response, captured["results"], AsyncMock())


async def test_expired_execution_after_generation_is_not_a_read_data_fallback():
    packet, response, captured, _ = await fixture()
    writer = Writer()
    packet = replace(packet, runtime=replace(packet.runtime, llm=writer))
    active = AsyncMock(side_effect=[None, ApiError(410, "Expired", "expired")])
    with pytest.raises(ApiError, match="Expired"):
        await compose_final_response(packet, response, captured["results"], active)


async def test_provider_failure_retains_unknown_cost_and_has_no_automatic_retry():
    packet, response, captured, _ = await fixture()
    writer = Writer(error=UpstreamError("failure"))
    packet = replace(packet, runtime=replace(packet.runtime, llm=writer))
    with pytest.raises(FinalResponseUnavailable):
        await compose_final_response(packet, response, captured["results"], AsyncMock())
    snapshot = packet.budget.snapshot()
    assert snapshot.unknown_cost_usd > 0 and not snapshot.usage_complete
    assert len(writer.calls) == 1
    fallback = partial_read_fallback(response)
    assert fallback.answer == response.answer and fallback.products == response.products
    assert fallback.consultation.status == "partial"


async def test_fallback_does_not_upgrade_failed_or_cancelled_state():
    _, response, _, _ = await fixture()
    response.consultation = ConsultationSummary(status="failed", has_pending_input=False)
    assert partial_read_fallback(response).consultation.status == "failed"


async def color_fixture(family="coral", version=1, *, missing=False, unrelated=False):
    from app.schemas.consultation_request import MemoryNeed
    from tests.test_unified_consultation_service import color_memory, color_tools, profile_memory

    selected = color_memory(family, version=version)
    req = request()
    req.message = "fixture 내 취향에 맞는 립 제품 추천해줘"
    req._consultation_memories = () if missing else (selected,)
    extras = (
        (profile_memory(display="UNRELATED_PRIVATE_PROFILE"), color_memory("brown", area="cheek"))
        if unrelated
        else ()
    )
    req._consultation_memories = (*req._consultation_memories, *extras)
    catalog, captured = color_tools(), {}

    async def hold(packet, response, results, active, **kwargs):
        captured.update(results=results, read_data=kwargs["read_data"])
        return response

    service, _, packets = connected(
        SemanticModel(
            proposed(
                task(
                    "product",
                    "search",
                    "P",
                    conditions=(condition("category", "lip"),),
                    memory_needs=(MemoryNeed(key="makeup.color", area="lip"),),
                )
            )
        ),
        runtime=SpecialistRuntime(catalog=catalog),
        compose=hold,
    )
    response = await service.answer(req, OWNER)
    return packets[0], response, captured, selected, extras


@pytest.mark.parametrize("family,version,shade", [("coral", 1, "coral"), ("pink", 2, "pink")])
async def test_final_writer_gets_only_applied_current_color_and_exact_registered_shade(
    family,
    version,
    shade,
):
    packet, response, captured, memory, extras = await color_fixture(
        family,
        version,
        unrelated=True,
    )
    before = [r.result.model_dump_json() for r in captured["results"]]
    writer = Writer()
    packet = replace(packet, runtime=replace(packet.runtime, llm=writer))
    final = await compose_final_response(
        packet,
        response,
        captured["results"],
        AsyncMock(),
        read_data=captured["read_data"],
    )
    material = json.loads(writer.calls[0][0][1]["content"])
    read = material["reads"][0]
    assert read["applied_memory"][0]["preference"] == {"area": "lip", "family": family}
    assert read["applied_memory"][0]["version"] == version
    assert read["applied_memory"][0]["memoryId"] == str(memory.id)
    assert read["data"]["recommendation_candidates"][0]["shadeName"] == shade
    assert read["data"]["recommendation_candidates"][0]["shadeId"] == (
        "s2" if family == "coral" else "s1"
    )
    assert "UNRELATED_PRIVATE_PROFILE" not in json.dumps(material)
    assert all(str(m.id) not in json.dumps(material) for m in extras)
    assert [r.result.model_dump_json() for r in captured["results"]] == before
    assert final.products == response.products
    assert final.applied_memories == response.applied_memories


@pytest.mark.parametrize("missing", [False, True])
async def test_selected_but_unapplied_or_missing_memory_is_not_disclosed_as_applied(missing):
    from app.services.unified_response_service import _read_data

    packet, _, captured, _, _ = await color_fixture(missing=missing)
    accepted = captured["results"][0]
    if not missing:
        result = accepted.result.model_copy(
            update={
                "memory_use": tuple(
                    u.model_copy(update={"application": None}) for u in accepted.result.memory_use
                ),
                "payload": accepted.result.payload.model_copy(update={"applied_memories": []}),
            }
        )
        accepted = replace(accepted, result=result, result_fingerprint=fingerprint(result))
    material = _read_data(packet, (accepted,), {})
    assert material["reads"][0]["applied_memory"] == []
    assert "preference" not in json.dumps(material["reads"][0]["applied_memory"])


@pytest.mark.parametrize("tamper", ["family", "version", "product", "shade"])
async def test_changed_color_result_cannot_reach_final_generation(tamper):
    from app.services.unified_response_service import _read_data

    packet, _, captured, _, _ = await color_fixture()
    accepted = captured["results"][0]
    use = accepted.result.memory_use[0]
    if tamper in {"family", "version"}:
        changed = use.model_copy(
            update={
                "selection": use.selection.model_copy(
                    update={
                        tamper: "pink" if tamper == "family" else 99,
                    }
                )
            }
        )
    else:
        application = use.application.model_copy(deep=True)
        setattr(
            application.matches[0], "product_id" if tamper == "product" else "shade_id", "unrelated"
        )
        changed = use.model_copy(update={"application": application})
    changed_result = accepted.result.model_copy(update={"memory_use": (changed,)})
    with pytest.raises(ContractViolation, match="final_response_source_changed"):
        _read_data(packet, (replace(accepted, result=changed_result),), {})


@pytest.mark.parametrize("duplicate", [False, True])
async def test_missing_or_ambiguous_registered_shade_name_is_never_guessed(duplicate):
    from app.services.unified_response_service import _read_data

    packet, _, captured, _, _ = await color_fixture()
    accepted = captured["results"][0]
    payload = accepted.result.payload.model_copy(deep=True)
    product = payload.option_search.products[0]
    source = product.shades[0]
    product.shades = (
        [source, source.model_copy(update={"name": "ambiguous"})]
        if duplicate
        else [source.model_copy(update={"id": "other", "name": "UNRELATED_SHADE"})]
    )
    result = accepted.result.model_copy(update={"payload": payload, "memory_use": ()})
    accepted = replace(accepted, result=result, result_fingerprint=fingerprint(result))
    data = _read_data(packet, (accepted,), {})["reads"][0]["data"]
    assert data["recommendation_candidates"][0]["shadeName"] is None
    assert "UNRELATED_SHADE" not in json.dumps(data)


def test_unverified_brightening_status_replaces_unsupported_functional_claim():
    from types import SimpleNamespace

    from app.schemas.chat import ChatResponse
    from app.services.unified_response_service import render_unverified_brightening_status

    response = ChatResponse(
        answer="미백 기능성 인증을 받았어요.",
        products=[{"id": "p1", "brand": "Brand", "name": "Cream", "category": "skincare"}],
    )
    task = SimpleNamespace(
        task_id="P",
        capability="product",
        operation="recommend_profile",
        source_quotes=("제품 추천",),
        recommendation_input=SimpleNamespace(goals=["pigmentation"]),
    )
    general_task = SimpleNamespace(
        task_id="G", capability="general", source_quotes=("피부 고민 설명",)
    )
    general = SimpleNamespace(
        result=SimpleNamespace(
            task_id="G",
            capability="general",
            outcome="fulfilled",
            payload=SimpleNamespace(answer="상담 안내"),
        )
    )

    result = render_unverified_brightening_status(response, [task, general_task], [general], "ko")

    assert "상담 안내" in result.answer
    assert "Cream" in result.answer
    assert "미백 기능성 표시 여부는 확인되지 않았어요" in result.answer
    assert "인증을 받았어요" not in result.answer
    assert result.products == response.products

    general_task.source_quotes = task.source_quotes
    general.result.payload.answer = "현재 추천할 수 있는 제품 목록이 없어요."
    repeated = render_unverified_brightening_status(response, [task, general_task], [general], "ko")
    assert "제품 목록이 없어요" not in repeated.answer
    assert "Cream" in repeated.answer

    task.recommendation_input.goals = ["dryness"]
    assert render_unverified_brightening_status(response, [task], [], "ko") is response
