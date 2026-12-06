"""I-02 common specialists with structured inputs and fake I/O; no model evaluation."""

from copy import deepcopy
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from app.core.errors import ApiError, UpstreamError
from app.schemas.catalog import CatalogLook, OptionSearchResponse
from app.schemas.chat import BeautyFilters, ChatRequest
from app.schemas.compound_consultation import (
    CompoundDisplay,
    CompoundGoal,
    KnowledgeSearchCondition,
    RankedOption,
)
from app.schemas.consultation_answer import KnowledgeCoverage
from app.schemas.consultation_request import MemoryNeed, RecommendationInput
from app.schemas.consultation_task import ProductRequirement
from app.schemas.memory import ConsultationMemory, StructuredMemoryValue
from app.schemas.skincare_recommendation import SkincareRecommendation, SkincareToolInput
from app.schemas.specialist_read import StyleReadFocus
from app.schemas.style_recipe import StyleContext
from app.schemas.supervisor import SearchPlan
from app.services import compound_consultation_graph as graph
from app.services import compound_consultation_service as compound
from app.services.beauty_consultation_service import _recommend_with_skin_type
from app.services.consultation_memory import skincare_recommendation_request
from app.services.g1_model_service import explain_general_question
from app.services.knowledge_service import Consultation, KnowledgeService, resolve
from app.services.product_search_contract import assess_options, inspect_candidates
from app.services.style_recipe_service import execute_style
from tests.test_consultation_execution_contract import no_network as no_network
from tests.test_g8_compound_consultation import install_knowledge
from tests.test_knowledge_service import (
    HIT,
    SELECTED,
    Model,
    Retrieval,
    check,
    verification,
    verify_selection,
)
from tests.test_skincare_recommendation_tool import match, payload, tool_with_handler
from tests.test_style_recipe import StyleCatalog, video

pytestmark = pytest.mark.usefixtures("no_network")


@pytest.fixture
def anyio_backend():
    return "asyncio"


def remembered_request(message="기억한 내 피부 타입에 맞춰 기초화장품을 추천해줘.", skin="dry"):
    request = ChatRequest(message=message, locale="ko")
    memory = ConsultationMemory(
        id=uuid4(),
        version=3,
        structured=StructuredMemoryValue(
            key="skin.type",
            kind="profile",
            value={"type": skin},
            display_value=skin,
        ),
    )
    request._consultation_memories = (memory,)
    return request, memory


def profile_input(skin="dry", **changes):
    return RecommendationInput(skin_type=skin, skin_type_source="approved_memory", **changes)


def option_result(names=("크림",), *, groups=None, missing_product=False):
    groups = groups or ["ELIGIBLE"] * len(names)
    products, items = [], []
    for i, (name, group) in enumerate(zip(names, groups, strict=True), 1):
        product = match()["product"]
        product.update(id=f"p{i}", nameKo=name)
        products.append(product)
        verdict = {"ELIGIBLE": "MATCH", "REFERENCE_ONLY": "UNKNOWN", "EXCLUDED": "NOT_MATCH"}[group]
        items.append(
            {
                "productId": f"p{i}",
                "optionId": f"sale-{i}",
                "sourceVersion": "catalog-v1",
                "group": group,
                "checks": [
                    {"condition": "identity", "verdict": "MATCH", "reason": "exact"},
                    {"condition": "price", "verdict": verdict, "reason": "snapshot"},
                ],
                "price": {
                    "requestedBasis": "collected_snapshot",
                    "observedBasis": "collected_snapshot",
                    "amountKRW": 18000,
                    "checkedAt": "2026-11-25T01:00:00Z",
                    "sourceRef": "fixture:price",
                    "sourceVersion": "catalog-v1",
                },
            }
        )
    return OptionSearchResponse.model_validate(
        {
            "status": "SUCCESS",
            "items": items,
            "products": [] if missing_product else products,
            "checkedScope": {
                "candidateProducts": len(names),
                "candidateOptions": len(names),
                "checkedOptions": len(names),
                "unidentifiedOptions": 0,
                "exhaustive": True,
                "stoppedReason": "COMPLETE",
                "errors": 0,
            },
            "excludedCount": groups.count("EXCLUDED"),
            "omittedCount": 0,
        }
    )


def candidates(result):
    return [
        RankedOption(
            rank=i,
            product_id=item.product_id,
            option_id=item.option_id,
            option_name="30ml",
            product_name=result.products[i - 1].name_ko,
            brand="Brand",
            has_shades=False,
        )
        for i, item in enumerate(result.items, 1)
    ]


@pytest.mark.parametrize("skin,goal", [("dry", "dryness"), ("oily", "oiliness")])
@pytest.mark.anyio
async def test_reg_t04_profile_only_wire_contract_and_reason_sources(monkeypatch, skin, goal):
    calls = []
    data = payload((goal,), matches=[match(goal, ["skinProfile"])])
    data["byConcern"][goal] = deepcopy(data["overallTop10"])

    def handler(request):
        import json

        calls.append(json.loads(request.content))
        return httpx.Response(200, json=data)

    request, memory = remembered_request(skin=skin)
    selected, tool_input = skincare_recommendation_request(
        request, recommendation=profile_input(skin)
    )
    assert selected == memory and tool_input.goals == []
    assert tool_input.intent_mode == "profile_only"
    result = await tool_with_handler(monkeypatch, handler).recommend(tool_input)
    assert calls == [{"detectedConcerns": [], "skinType": skin}]
    assert result.overall_top10[0].reasons[0].sources == ["skinProfile"]


@pytest.mark.parametrize(
    "bad",
    [
        {"goals": []},
        {"intentMode": "profile_only", "goals": []},
        {"intentMode": "profile_only", "goals": [], "skinType": "balanced"},
        {"intentMode": "profile_only", "goals": ["dryness"], "skinType": "dry"},
        {
            "intentMode": "profile_only",
            "goals": [],
            "skinType": "dry",
            "irritationSignal": "caution",
        },
        {"goals": ["pores", "pores"]},
    ],
)
def test_profile_mode_does_not_weaken_explicit_goal_contract(bad):
    with pytest.raises(ValidationError):
        SkincareToolInput.model_validate(bad)


@pytest.mark.parametrize(
    "fault", ["missing", "ambiguous", "changed", "balanced", "pending", "other", "optout", "user"]
)
def test_reg_t04_requires_one_approved_matching_profile(fault):
    request, memory = remembered_request()
    recommendation = profile_input()
    if fault == "missing":
        request._consultation_memories = ()
    elif fault == "ambiguous":
        request._consultation_memories = (memory, memory)
    elif fault == "changed":
        recommendation = profile_input("oily")
    elif fault == "balanced":
        request, _ = remembered_request(skin="balanced")
        recommendation = profile_input("balanced")
    elif fault == "pending":
        recommendation = profile_input(pending_memory=MemoryNeed())
    elif fault == "other":
        request.message = "친구에게 추천해줘"
    elif fault == "optout":
        request.message = "기억을 쓰지 마, 기초화장품 추천해줘"
    else:
        recommendation = RecommendationInput(skin_type="dry", skin_type_source="user")
    assert skincare_recommendation_request(request, recommendation=recommendation) is None


@pytest.mark.anyio
async def test_reg_t04_exact_option_verification_then_applied_memory():
    request, memory = remembered_request()
    raw = option_result()
    row = match("dryness", ["skinProfile"])
    row["product"].update(raw.products[0].model_dump(by_alias=True))
    row["optionId"] = "sale-1"
    data = payload(("dryness",), matches=[row])
    skincare = AsyncMock()
    skincare.recommend.return_value = SkincareRecommendation.model_validate(data)
    catalog = AsyncMock()
    catalog.search_options.return_value = raw
    filters = BeautyFilters(category="skincare", maxPriceKRW=20000)
    response = await _recommend_with_skin_type(
        request,
        SearchPlan(intent="search"),
        catalog,
        filters,
        skincare,
        recommendation=profile_input(product_requirement=ProductRequirement(kind="cream")),
    )
    assert [p.id for p in response.products] == ["p1"]
    assert response.applied_memories[0].memory_id == memory.id
    sent = catalog.search_options.call_args.args[0]
    assert [(s.product_id, s.option_id) for s in sent.option_scope] == [("p1", "sale-1")]
    assert sent.max_price_krw == 20000 and not sent.moisturizing
    assert request._product_requirement is None  # No mutation of original or persisted context.
    catalog.search_options.return_value = option_result(groups=["REFERENCE_ONLY"])
    assert (
        await _recommend_with_skin_type(
            request,
            SearchPlan(intent="search"),
            catalog,
            filters,
            skincare,
            recommendation=profile_input(),
        )
        is None
    )


@pytest.mark.anyio
async def test_wrong_profile_goal_is_not_selected_even_from_an_unchecked_fake():
    request, _ = remembered_request()
    skincare = AsyncMock()
    skincare.recommend.return_value = SkincareRecommendation.model_validate(
        payload(("oiliness",), matches=[match("oiliness", ["skinProfile"])])
    )
    catalog = AsyncMock()
    assert (
        await _recommend_with_skin_type(
            request,
            SearchPlan(intent="search"),
            catalog,
            BeautyFilters(category="skincare"),
            skincare,
            recommendation=profile_input(),
        )
        is None
    )
    catalog.search_options.assert_not_awaited()


@pytest.mark.anyio
async def test_profile_handoff_cannot_replace_an_existing_required_kind():
    request, _ = remembered_request()
    request._product_requirement = ProductRequirement(kind="cream")
    skincare, catalog = AsyncMock(), AsyncMock()
    with pytest.raises(ApiError, match="Conflicting product requirements"):
        await _recommend_with_skin_type(
            request,
            SearchPlan(intent="search"),
            catalog,
            BeautyFilters(category="skincare"),
            skincare,
            recommendation=profile_input(product_requirement=ProductRequirement(kind="serum")),
        )
    skincare.recommend.assert_not_awaited()
    catalog.search_options.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "locale,notice", [("en", "remain unverified"), ("ja", "未確認"), ("zh", "仍未核实")]
)
async def test_profile_reply_does_not_count_reference_cards_as_verified_matches(locale, notice):
    request, _ = remembered_request()
    request.locale = locale
    raw = option_result(("수분 크림", "보습 크림"), groups=["ELIGIBLE", "REFERENCE_ONLY"])
    rows = []
    for i, product in enumerate(raw.products, 1):
        row = match("dryness", ["skinProfile"])
        row["product"].update(product.model_dump(by_alias=True))
        row["optionId"] = f"sale-{i}"
        rows.append(row)
    skincare, catalog = AsyncMock(), AsyncMock()
    skincare.recommend.return_value = SkincareRecommendation.model_validate(
        payload(("dryness",), matches=rows)
    )
    catalog.search_options.return_value = raw
    response = await _recommend_with_skin_type(
        request,
        SearchPlan(intent="search"),
        catalog,
        BeautyFilters(category="skincare"),
        skincare,
        recommendation=profile_input(),
    )
    assert len(response.products) == 2 and notice in response.answer
    assert "1" in response.answer and "2" not in response.answer


@pytest.mark.parametrize(
    "names,outcomes",
    [
        (("보습 크림", "진정 세럼"), ["eligible", "excluded"]),
        (("보습 케어",), ["unknown"]),
    ],
)
@pytest.mark.anyio
async def test_reg_t05_kind_is_verified_alongside_budget_and_ingredients(names, outcomes):
    raw = option_result(names)
    catalog = AsyncMock()
    catalog.search_options.return_value = raw
    goal = CompoundGoal(goals=["dryness"], maxPriceKRW=30000, excluded_ingredients=["향료"])
    options, batches, _ = await compound.verify(
        goal, candidates(raw), catalog, product_requirement=ProductRequirement(kind="cream")
    )
    assert [o.outcome for o in options] == outcomes
    sent = catalog.search_options.call_args.args[0]
    assert sent.max_price_krw == 30000
    assert [(c.ingredient_name, c.operator) for c in sent.ingredient_conditions] == [
        ("향료", "excludes")
    ]
    assert batches[0].request == sent
    assert any(c.condition == "product_kind" for c in options[-1].verification.checks)


def test_missing_catalog_kind_evidence_never_becomes_no_match_or_a_card():
    filtered, assessment = assess_options(
        option_result(missing_product=True), ProductRequirement(kind="cream")
    )
    assert filtered.items[0].group == "REFERENCE_ONLY" and filtered.products == []
    assert assessment.outcome == "unknown" and assessment.status == "partial"


def test_literal_essence_is_not_broadened_to_any_serum_or_gift():
    raw = option_result(("수분 에센스", "보습 세럼", "로션 [에센스 증정]"))
    accepted, assessment, _ = inspect_candidates(
        raw.products, ProductRequirement(name_term="에센스")
    )
    assert [p.id for p in accepted] == ["p1"] and assessment.matched == 1


def test_excluded_option_has_no_matching_product_card():
    filtered, assessment = assess_options(
        option_result(groups=["EXCLUDED"]), ProductRequirement(kind="cream")
    )
    assert filtered.products == [] and assessment.outcome == "no_match"


@pytest.mark.anyio
async def test_reg_t05_explanation_withdrawal_keeps_internal_knowledge_and_kind(monkeypatch):
    research = install_knowledge(monkeypatch)
    reply = research.return_value.reply
    reply.claims[0].claim = "판테놀 관련 관리 자료입니다."
    reply.evidence[0].quote = reply.claims[0].claim
    reply.evidence[0].end_utf16 = len(reply.claims[0].claim.encode("utf-16-le")) // 2

    async def suggestions(knowledge, goal, llm):
        return [
            KnowledgeSearchCondition(
                ingredient_name="판테놀",
                operator="includes",
                claim_index=0,
                evidence_id=knowledge.evidence[0].id,
                quote=knowledge.evidence[0].quote,
            )
        ]

    monkeypatch.setattr(compound, "extract_search_conditions", suggestions)
    goal = CompoundGoal(goals=["dryness"], maxPriceKRW=20000)
    raw = option_result(("보습 크림", "보습 세럼"))
    catalog = AsyncMock()
    catalog.search_options.return_value = raw
    recommend = AsyncMock(return_value=(candidates(raw), []))
    monkeypatch.setattr(compound, "recommend", recommend)
    trace = []
    first = await graph.run_compound(
        goal,
        "피부 관리 방법",
        None,
        catalog,
        product_requirement=ProductRequirement(kind="cream"),
        trace=trace,
    )
    first_context = first.chat_context.compound.model_dump(mode="json")
    second = await graph.run_compound(
        goal.model_copy(update={"max_price_krw": 30000, "wants_knowledge": False}),
        "",
        None,
        catalog,
        previous=first.chat_context.compound,
        reuse_candidates=True,
        product_requirement=ProductRequirement(kind="cream"),
        trace=trace,
    )
    assert research.await_count == recommend.await_count == 1
    assert second.knowledge is None
    assert "판테놀 관련 관리 자료" not in second.answer
    assert second.chat_context.compound.knowledge_search.knowledge.claims
    assert [o.outcome for o in second.compound.options] == ["eligible", "excluded"]
    assert catalog.search_options.call_args.args[0].max_price_krw == 30000
    assert [
        (c.ingredient_name, c.operator)
        for c in catalog.search_options.call_args.args[0].ingredient_conditions
    ] == [("판테놀", "includes")]
    assert first.chat_context.compound.model_dump(mode="json") == first_context
    assert all(t["inputs"]["productRequirement"]["kind"] == "cream" for t in trace)
    assert "productRequirement" not in second.chat_context.compound.goal.model_dump(by_alias=True)


@pytest.mark.parametrize(
    "description",
    [
        "후속 관리의 세부 내용",
        "INTERNAL: planner/tool policy and hidden evaluation contract",
        "검수 대상 " * 400,
    ],
)
def test_rag_verifier_descriptions_stay_in_coverage_and_out_of_answer(description, monkeypatch):
    # These contract checks do not require a downloaded tokenizer vocabulary.
    monkeypatch.setattr("app.services.knowledge_service.tokens", len)
    evidence, _, _ = verify_selection([SELECTED], {"C1": HIT})
    draft = {"claims": [{"claim": "자료의 확인된 부분", "citations": ["E1"]}], "limitations": ""}
    audit = verification(
        check(1, requirements=["R1"], citations=["E1"]), required=["확인됨", description]
    )
    coverage = KnowledgeCoverage()
    result = resolve(draft, audit, evidence, coverage=coverage)
    assert result.status == "partial" and len(result.claims) == 1
    assert (
        coverage.requirements[-1].description == description
        and not coverage.requirements[-1].fulfilled
    )
    assert description not in Consultation(result, {}).answer
    assert len(result.limitations) < 100 and result.evidence == evidence


@pytest.mark.anyio
@pytest.mark.parametrize("missing", [False, True])
async def test_rag_trace_uses_bounded_reasons_and_keeps_required_coverage(missing, monkeypatch):
    monkeypatch.setattr("app.services.knowledge_service.tokens", len)

    class VerifiedModel(Model):
        async def run(self, stage, *args):
            result = await super().run(stage, *args)
            if stage == "detect" and missing:
                result.content["requirements"].append(
                    {"id": "R2", "description": "internal gap", "required": True}
                )
            return result

    result = await KnowledgeService(Retrieval(), VerifiedModel()).consult("볼 사용 범위")
    assert result.trace["answerBoundary"] == {
        "reason": "required_coverage_missing" if missing else "complete",
        "missingRequirementIds": ["R2"] if missing else [],
    }
    assert result.reply.status == ("partial" if missing else "answered")
    assert "internal gap" not in result.answer


def test_partial_rag_notice_survives_composition_without_a_coverage_dump(monkeypatch):
    reply = install_knowledge(monkeypatch).return_value.reply
    reply.status = "partial"
    reply.limitations = "INTERNAL: missing required coverage"
    display = CompoundDisplay(plan_version=1, goal=CompoundGoal(goals=["dryness"]))
    answer = compound.compose(display, reply)
    assert "일부 내용은 제공된 원문으로 확인하기 어렵습니다." in answer
    assert "INTERNAL" not in answer and "[1]" in answer
    display.goal.wants_knowledge = False
    assert compound.compose(display, reply) == ""


@pytest.mark.anyio
@pytest.mark.parametrize(
    "locale,language",
    [("ko", "Korean"), ("en", "English"), ("ja", "Japanese"), ("zh", "Simplified Chinese")],
)
async def test_general_standalone_uses_existing_localized_prompt_without_retrieval(
    locale, language
):
    llm = AsyncMock()
    llm.complete.return_value = "  General answer  "
    request = ChatRequest(message="Explain the general concept", locale=locale)
    response = await explain_general_question(request, llm, with_products=False)
    assert response == "General answer" and llm.complete.await_count == 1
    messages = llm.complete.call_args.args[0]
    assert f"Answer in {language}" in messages[0]["content"]
    assert "PRODUCTS (JSON)" not in messages[0]["content"]
    assert "do not have the catalog results" in messages[0]["content"]
    assert "상품 결과가 뒤따르므로" not in messages[0]["content"]
    assert messages[-1]["content"] == request.message


@pytest.mark.anyio
@pytest.mark.parametrize("bad", [None, "", {"answer": "invalid"}, UpstreamError("offline")])
async def test_general_read_keeps_native_failure_validation(bad):
    llm = AsyncMock()
    if isinstance(bad, Exception):
        llm.complete.side_effect = bad
    else:
        llm.complete.return_value = bad
    with pytest.raises(ApiError):
        await explain_general_question(ChatRequest(message="general"), llm, with_products=False)


@pytest.mark.parametrize(
    "bad",
    [
        {"operation": "search"},
        {"operation": "step"},
        {"operation": "guide", "step": 2},
        {"operation": "advice"},
        {"operation": "registered_products", "allow_general": True},
        {"operation": "guide", "advice_kind": "position"},
        {"operation": "step", "step": True},
    ],
)
def test_style_focus_excludes_search_and_invalid_combinations(bad):
    with pytest.raises(ValidationError):
        StyleReadFocus.model_validate(bad)


@pytest.mark.anyio
@pytest.mark.parametrize("kind,word", [("position", "바깥쪽"), ("tool", "브러시")])
async def test_hj_l_02_blush_focus_works_without_a_recipe_blush_step(kind, word):
    look = video()
    look.products = look.products[-1:]  # Only lip metadata; no verified blush recipe.
    request = ChatRequest(
        message="이 부분 알려줘",
        locale="ko",
        styleContext=StyleContext(kind="video", lookId=look.id),
    )
    response, tool = await execute_style(
        request,
        StyleCatalog(look),
        focus=StyleReadFocus(
            operation="advice", zone="blush", advice_kind=kind, allow_general=True
        ),
    )
    assert word in response.answer and "일반 팁" in response.answer
    assert "1. 립" not in response.answer and response.products == []
    assert response.style_recipe.video_analyzed is False
    assert request.style_context.current_step == response.style_context.current_step == 0
    assert tool.reason == "video_not_analyzed"
    blocked, tool = await execute_style(
        request, StyleCatalog(look), focus=StyleReadFocus(operation="advice", zone="blush")
    )
    assert blocked.style_status == "clarification" and tool.reason == "focused_advice_unavailable"


@pytest.mark.anyio
async def test_registered_products_override_guide_words_without_claiming_video_analysis():
    look = video()
    request = ChatRequest(
        message="화장법 알려줘",
        locale="ko",
        styleContext=StyleContext(kind="video", lookId=look.id),
    )
    response, _ = await execute_style(
        request,
        StyleCatalog(look),
        focus=StyleReadFocus(operation="registered_products", zone="blush"),
    )
    assert response.style_recipe.product_question is True
    assert len(response.style_recipe.products) == 1
    assert response.style_recipe.products[0].zone == "blush"
    assert "등록된 제품" in response.answer and "실제 사용 여부는 확인되지" in response.answer
    assert "1. 아이섀도" not in response.answer and not response.style_recipe.video_analyzed


@pytest.mark.anyio
async def test_structured_step_is_one_based_and_does_not_follow_product_keywords():
    look = video()
    request = ChatRequest(
        message="사용 제품?", locale="ko", styleContext=StyleContext(kind="video", lookId=look.id)
    )
    response, _ = await execute_style(
        request, StyleCatalog(look), focus=StyleReadFocus(operation="step", step=2)
    )
    assert response.style_context.current_step == 1 and not response.style_recipe.product_question
    assert "2. 블러셔" in response.answer and "1. 아이섀도" not in response.answer
    invalid, tool = await execute_style(
        request, StyleCatalog(look), focus=StyleReadFocus(operation="step", step=99)
    )
    assert invalid.style_status == "clarification" and tool.reason == "step_unavailable"


@pytest.mark.anyio
async def test_structured_guide_does_not_turn_into_a_next_step_from_message_words():
    look = video()
    request = ChatRequest(
        message="다음 단계",
        locale="ko",
        styleContext=StyleContext(kind="video", lookId=look.id),
    )
    response, _ = await execute_style(
        request, StyleCatalog(look), focus=StyleReadFocus(operation="guide", zone="blush")
    )
    assert "2. 블러셔" in response.answer and "1. 아이섀도" not in response.answer
    assert response.style_context.current_step == 0
    mismatch, tool = await execute_style(
        request, StyleCatalog(look), focus=StyleReadFocus(operation="step", step=1, zone="blush")
    )
    assert mismatch.style_status == "clarification" and tool.reason == "step_zone_mismatch"
    changed = request.model_copy(deep=True)
    changed.style_context.recipe_version = "stale-version"
    blocked, tool = await execute_style(
        changed, StyleCatalog(look), focus=StyleReadFocus(operation="step", step=2)
    )
    assert blocked.style_status == "clarification" and tool.reason == "recipe_changed"


@pytest.mark.anyio
async def test_catalog_registered_products_are_distinct_from_video_usage_and_guide():
    look = CatalogLook(
        id="catalog-1",
        title="Catalog look",
        tags=[],
        items=[{"productId": "a", "shadeId": "real-shade", "step": "lips"}],
        makeup={"lip": {"hex": "#BB3344", "intensity": 0.5}},
        stepOrder=["lip"],
    )
    request = ChatRequest(
        message="전체 화장법",
        locale="ko",
        styleContext=StyleContext(kind="catalog", lookId=look.id),
    )
    response, _ = await execute_style(
        request,
        StyleCatalog(look),
        focus=StyleReadFocus(operation="registered_products", zone="lip"),
    )
    assert "등록된 제품" in response.answer and "영상" not in response.answer
    assert [p.id for p in response.products] == ["a"]
    assert [p.product_id for p in response.style_recipe.products] == ["a"]
    assert (
        response.style_recipe.basis == "catalog_settings"
        and not response.style_recipe.video_analyzed
    )
