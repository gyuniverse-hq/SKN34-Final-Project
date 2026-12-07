"""FastAPI's actual service dependency, with scripted model output; no intent accuracy claim."""

import json
from unittest.mock import AsyncMock

import httpx
import pytest

from app.clients.catalog_client import get_catalog_client
from app.clients.llm_client import get_ar_llm_client, get_llm_client
from app.core.config import Settings, get_settings
from app.core.ratelimit import MemoryRateLimiter, get_rate_limiter
from app.main import create_app
from app.repositories.ar_command_repository import get_ar_requests
from app.repositories.chat_session_repository import get_chat_sessions
from app.schemas.catalog import CatalogIngredients
from app.schemas.chat import ChatRequest, ChatResponse
from app.schemas.consultation_request import SemanticProposal, TaskProposal
from app.services.chat_service import ChatService, get_chat_service
from tests.test_beauty_consultation import product
from tests.test_chat import GUEST, ar_payload
from tests.test_common_specialist_contracts import option_result
from tests.test_ingredient_consultation import evidence
from tests.test_unified_request_preparation import settings


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.parametrize("decision", ["ALLOW", "ALLOW_WITH_CAUTION", None])
def test_saved_device_report_action_has_only_a_validated_allow_marker(decision):
    from app.repositories.conversation_repository import _check_display
    from app.services.conversation_context import display_payload, restore_response

    response = ChatResponse(answer="확인해 볼게요.", products=[], device_action="skin_report_type")
    payload = display_payload(response, guard_decision=decision)
    _check_display(payload)
    restored = restore_response(response.answer, payload)
    expected_action = None if decision == "ALLOW_WITH_CAUTION" else "skin_report_type"
    assert restored.device_action == expected_action
    assert payload.get("inputGuard") == (
        {"decision": "ALLOW", "contextEligible": True} if decision == "ALLOW" else None
    )
    assert "skinType" not in str(payload)
    with pytest.raises(ValueError):
        _check_display(
            {
                "deviceAction": "skin_report_type",
                "inputGuard": {
                    "decision": "SAFETY_GUIDE",
                    "contextEligible": False,
                },
            }
        )
    with pytest.raises(ValueError):
        _check_display({"inputGuard": {"decision": "ALLOW", "contextEligible": True}})
    with pytest.raises(ValueError):
        _check_display(
            {
                "deviceAction": "skin_report_type",
                "inputGuard": {
                    "decision": "ALLOW",
                    "contextEligible": 1,
                },
            }
        )


def test_saved_related_look_preserves_unverified_reference_label():
    from app.repositories.conversation_repository import _check_display
    from app.schemas.style_recipe import StyleCandidate
    from app.services.conversation_context import display_payload, restore_response

    response = ChatResponse(
        answer="참고 후보예요.",
        products=[],
        style_candidates=[
            StyleCandidate(
                kind="video",
                look_id="eye",
                title="스모키 눈확장 메이크업",
                match="눈확장",
                match_type="related",
                topic="눈화장",
            )
        ],
    )
    payload = display_payload(response, guard_decision="ALLOW")
    _check_display(payload)
    restored = restore_response(response.answer, payload)
    assert restored.style_candidates[0].match_type == "related"
    assert restored.style_candidates[0].topic == "눈화장"


class Model:
    configured = True
    model = "synthetic-model"

    def __init__(self, proposal):
        self.proposal, self.calls = proposal, []

    async def complete_with_usage(self, messages, **kwargs):
        if messages[0]["content"].startswith("Interpret one read-only"):
            assert kwargs.get("json_mode") is True
        self.calls.append(messages)
        if len(self.calls) == 1:
            output = self.proposal.model_dump_json()
        else:
            material = json.loads(messages[1]["content"])
            output = json.dumps(
                {
                    "answer": "Final answer from actual read data",
                    "used_evidence_ids": [material["evidence"][0]["id"]],
                }
            )
        return output, {"prompt_tokens": 100, "completion_tokens": 20}

    async def complete_with_tools(self, messages, tools, *, required_tool, max_output_tokens=None):
        assert required_tool == "write_final_answer"
        text, usage = await self.complete_with_usage(messages, max_output_tokens=max_output_tokens)
        return {
            "choices": [
                {
                    "message": {
                        "tool_calls": [
                            {
                                "type": "function",
                                "function": {
                                    "name": required_tool,
                                    "arguments": text,
                                },
                            }
                        ]
                    }
                }
            ],
            "usage": usage,
        }, 0.0


@pytest.mark.anyio
@pytest.mark.parametrize("persistent", [False, True])
async def test_concern_guidance_is_scoped_to_nonpersistent_sessions(persistent):
    from dataclasses import replace
    from uuid import uuid4

    from app.services.specialist_read_runtime import SpecialistRuntime
    from app.services.unified_consultation_service import UnifiedRequest, interpret_semantics
    from tests.test_consultation_ab_service import preparation, request
    from tests.test_specialist_read_boundary import accounting

    req = request()
    if persistent:
        req.conversation_id = uuid4()
        req.expected_conversation_version = 0
    model = Model(SemanticProposal(mode="direct", answer="fixture answer"))
    runtime = SpecialistRuntime(llm=model, model_accounting=accounting())
    base = preparation(req, runtime=runtime)
    packet = UnifiedRequest(
        base.envelope,
        replace(base.authority, allowed_reads=frozenset({("general", "explain")})),
        base.budget,
        runtime,
    )
    await interpret_semantics(packet, packet.authority.check_active)
    prompt = model.calls[0][0]["content"]
    assert ("When a user describes a specific beauty concern" in prompt) is not persistent


class PendingSelectionModel(Model):
    """Three scripted semantic turns; does not classify natural-language questions."""

    def __init__(self, alternate_turn=None):
        super().__init__(None)
        self.semantic_calls = 0
        self.alternate_turn = alternate_turn

    async def complete_with_usage(self, messages, **kwargs):
        self.calls.append(messages)
        material = json.loads(messages[1]["content"])
        if messages[0]["content"].startswith("Interpret one read-only"):
            state = material["canonical"]
            self.semantic_calls += 1
            base = {"plan_id": state["plan_id"], "version": state["version"]}
            if self.semantic_calls == 1:
                output = {
                    "mode": "tasks",
                    "new_tasks": [
                        {
                            "task_id": "P",
                            "capability": "product",
                            "operation": "ingredient_check",
                            "source_quotes": [material["message"]],
                            "conditions": [
                                {
                                    "field": "ingredient_conditions",
                                    "action": "set",
                                    "value": [{"ingredient_name": "향료", "operator": "includes"}],
                                    "quote": material["message"],
                                }
                            ],
                            "references": [
                                {
                                    "selector": "selected",
                                    "target": "product",
                                    "revision": state["selection_revision"],
                                }
                            ],
                        }
                    ],
                }
                if state["plan_id"]:
                    output.update(base)
            elif self.semantic_calls == 2:
                output = {"mode": "direct", "answer": "ordinary explanation"}
            elif self.semantic_calls == self.alternate_turn:
                output = {
                    "mode": "tasks",
                    **base,
                    "changes": [
                        {
                            "taskId": "P",
                            "operation": "update",
                            "quote": material["message"],
                            "readOperation": state["tasks"][0]["operation"],
                            "selectionChange": {
                                "mode": "other",
                                "quote": material["message"],
                                "selection_revision": state["selection_revision"],
                            },
                        }
                    ],
                }
            else:
                output = {
                    "mode": "tasks",
                    **base,
                    "question_changes": [
                        {
                            "taskId": "P",
                            "inputKey": "selection",
                            "operation": "answer",
                            "quote": material["message"],
                        }
                    ],
                }
        else:
            output = {
                "answer": "Fixture answer from the actual read",
                "used_evidence_ids": [e["id"] for e in material["evidence"]],
            }
        return json.dumps(output), {"prompt_tokens": 100, "completion_tokens": 20}


def application(monkeypatch, model, catalog):
    # Synthetic prices are amplified; wiring tests do not assert the prompt-byte cost boundary.
    selected = settings(unified_consultation_enabled=True, unified_request_cost_limit_usd="1")
    for key in type(selected).model_fields:
        monkeypatch.setattr(get_settings(), key, getattr(selected, key))
    app = create_app()
    app.dependency_overrides.update(
        {
            get_llm_client: lambda: model,
            get_ar_llm_client: lambda: model,
            get_catalog_client: lambda: catalog,
            get_ar_requests: lambda: None,
            get_chat_sessions: lambda: None,
            get_rate_limiter: lambda: MemoryRateLimiter(100),
        }
    )
    return app


def test_native_product_owner_ignores_old_explanation_but_keeps_new_compound_requests(monkeypatch):
    from app.schemas.chat import BeautyContext, BeautyFilters
    from app.services import compound_consultation_graph as graph

    monkeypatch.setattr(get_settings(), "g8_enabled", True)
    monkeypatch.setattr(get_settings(), "g1_supervisor_enabled", True)
    request = ChatRequest(
        message="예산만 바꾸고 설명은 제외해줘.",
        locale="ko",
        request_type="beauty_consultation",
        chat_context=BeautyContext(issued_at=0, filters=BeautyFilters(query="크림")),
        recent_messages=[
            {"id": "previous", "role": "user", "text": "관리법을 설명하고 크림을 추천해줘."}
        ],
    )
    assert graph.may_plan(request)
    assert not graph.may_plan(request, product_owner=True)
    request.message = "피부 당김의 관리법을 설명하고 적합한 제품도 추천해줘."
    assert graph.may_plan(request, product_owner=True)


@pytest.mark.anyio
async def test_native_product_refinement_is_not_an_invented_skin_goal(monkeypatch):
    from app.schemas.chat import BeautyContext, BeautyFilters
    from app.services import compound_consultation_graph as graph

    monkeypatch.setattr(get_settings(), "g8_enabled", True)
    request = ChatRequest(
        message="크림의 예산만 바꾸고 설명은 빼줘.", locale="ko", request_type="beauty_consultation"
    )
    context = BeautyContext(issued_at=0, filters=BeautyFilters(query="크림", max_price_krw=20000))
    model = AsyncMock()
    model.configured = True
    model.complete_with_tools.return_value = (
        {
            "choices": [
                {
                    "message": {
                        "tool_calls": [
                            {
                                "function": {
                                    "name": "plan_skin_consultation",
                                    "arguments": json.dumps(
                                        {"scope": "consultation", "action": "other", "goal": None},
                                    ),
                                }
                            },
                        ]
                    }
                }
            ]
        },
        0,
    )
    assert await graph.interpret(request, model, None, product_context=context) is None
    material = json.loads(model.complete_with_tools.call_args.args[0][1]["content"])
    assert material["previousGoal"] is None
    assert material["existingProductFilters"]["query"] == "크림"
    assert material["existingProductFilters"]["maxPriceKRW"] == 20000


@pytest.mark.anyio
async def test_skin_report_request_returns_device_action_without_guessing(monkeypatch):
    proposal = SemanticProposal.model_validate(
        {
            "mode": "direct",
            "answer": "건성으로 나왔어요.",
            "device_report": {"kind": "skin_type", "quote": "리포트에 건성"},
        }
    )
    model = Model(proposal)
    catalog = AsyncMock()
    app = application(monkeypatch, model, catalog)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        result = await client.post(
            "/api/chat",
            headers=GUEST,
            json={"message": "나 리포트에 건성으로 나온 거 조회 가능해?", "locale": "ko"},
        )
    assert result.status_code == 200
    assert result.json()["deviceAction"] == "skin_report_type"
    assert result.json()["answer"] == "이 기기에 저장된 피부 리포트를 확인해 볼게요."
    assert not catalog.mock_calls
    assert "does not provide its value to the server" in model.calls[0][0]["content"]
    assert "ask the user to state it" in model.calls[0][0]["content"]


@pytest.mark.anyio
async def test_recommendation_reason_never_uses_the_models_guessed_reason(monkeypatch):
    question = "왜 이 제품들 추천 된거야?"
    model = Model(
        SemanticProposal.model_validate(
            {
                "mode": "direct",
                "answer": "피부에 맞아서 추천했어요.",
                "recommendation_reason": {"quote": question},
            }
        )
    )
    catalog = AsyncMock()
    app = application(monkeypatch, model, catalog)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        result = await client.post(
            "/api/chat", headers=GUEST, json={"message": question, "locale": "ko"}
        )
    assert result.status_code == 200
    assert "이전 추천 근거를 확인할 수 없어요" in result.json()["answer"]
    assert "피부에 맞아서" not in result.json()["answer"]
    assert result.json()["products"] == []
    assert not catalog.mock_calls


@pytest.mark.anyio
async def test_actual_chat_dependency_reaches_unified_without_legacy_reclassification(monkeypatch):
    model = Model(
        SemanticProposal(mode="direct", answer="세안과 보습, 낮에는 자외선 차단부터 시작해요.")
    )
    catalog = AsyncMock()
    app = application(monkeypatch, model, catalog)
    monkeypatch.setattr(ChatService, "_answer", AsyncMock(side_effect=AssertionError("legacy")))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        result = await client.post(
            "/api/chat",
            headers=GUEST,
            json={
                "message": "화장을 한 번도 해본 적 없는데 어디부터 시작해?",
                "locale": "ko",
            },
        )
    assert result.status_code == 200 and result.json()["answer"] == model.proposal.answer
    assert len(model.calls) == 1 and not catalog.mock_calls
    assert "polite 해요체" in model.calls[0][0]["content"]
    assert "반말" in model.calls[0][0]["content"]


@pytest.mark.anyio
@pytest.mark.parametrize("implicit_concern", [False, True])
@pytest.mark.parametrize(
    "identity,operation",
    [
        ("kind", "search"),
        ("name_term", "search"),
        ("missing", "search"),
        ("kind", "recommend_profile"),
    ],
)
async def test_combined_request_reaches_explanation_and_product_read(
    monkeypatch,
    identity,
    operation,
    implicit_concern,
):
    from datetime import datetime

    from app.repositories.chat_session_repository import ChatSessionRepository
    from tests.test_chat_sessions import RedisDouble

    explanation = "오후에 피부가 건조하고 화장이 들떠."
    if not implicit_concern:
        explanation += " 원인과 관리법을 설명하고"
    question = explanation + " 2만원 이하 크림도 찾아줘."

    class CombinedModel(Model):
        async def complete_with_usage(self, messages, **kwargs):
            if len(self.calls) == 1:
                self.calls.append(messages)
                assert messages[-1]["content"] == explanation
                return "건조할 때는 보습하고 충분히 흡수시켜 주세요.", {
                    "prompt_tokens": 100,
                    "completion_tokens": 20,
                }
            return await super().complete_with_usage(messages, **kwargs)

    model = CombinedModel(
        SemanticProposal(
            mode="tasks",
            new_tasks=(
                TaskProposal(
                    task_id="G",
                    capability="general",
                    operation="explain",
                    source_quotes=(explanation,),
                ),
                TaskProposal(
                    task_id="P",
                    capability="product",
                    operation=operation,
                    source_quotes=(("피부가 건조하고",) if operation == "recommend_profile" else ())
                    + ("2만원 이하 크림도 찾아줘.",),
                    conditions=(
                        {
                            "field": "max_price_krw",
                            "action": "set",
                            "value": 20000,
                            "quote": "2만원 이하",
                        },
                    )
                    + (
                        (
                            {
                                "field": "product_requirement",
                                "action": "set",
                                "value": {identity: "cream" if identity == "kind" else "크림"},
                                "quote": "크림",
                            },
                        )
                        if identity != "missing"
                        else ()
                    )
                    + (
                        (
                            {
                                "field": "skin_goals",
                                "action": "set",
                                "value": ["dryness"],
                                "quote": "피부가 건조하고",
                            },
                            {
                                "field": "category",
                                "action": "set",
                                "value": "skincare",
                                "quote": "크림",
                            },
                        )
                        if operation == "recommend_profile"
                        else ()
                    ),
                ),
            ),
        )
    )
    catalog = AsyncMock()
    raw = option_result(("크림",))
    raw.items[0].price.requested_basis = "catalog_reference"
    raw.items[0].price.observed_at_raw = datetime(2026, 11, 25, 1)
    price_check = next(c for c in raw.items[0].checks if c.condition == "price")
    price_check.reason = "registered_option_reference"
    price_check.source_ref = raw.items[0].price.source_ref
    price_check.source_version = raw.items[0].price.source_version
    catalog.search_options.return_value = raw
    catalog.get_product.return_value = raw.products[0]
    catalog.search_products.return_value = raw.products
    skincare = None
    if operation == "recommend_profile":
        from app.schemas.skincare_recommendation import SkincareRecommendation
        from tests.test_skincare_recommendation_tool import match, payload

        row = match("dryness")
        row["product"].update(raw.products[0].model_dump(by_alias=True))
        row["optionId"] = raw.items[0].option_id
        data = payload(("dryness",), matches=[row])
        data["byConcern"]["dryness"] = [row]
        skincare = AsyncMock()
        skincare.recommend.return_value = SkincareRecommendation.model_validate(data)
        monkeypatch.setattr(
            "app.services.chat_service.SkincareRecommendationTool", lambda _: skincare
        )
    app = application(monkeypatch, model, catalog)
    repository = ChatSessionRepository(RedisDouble())
    app.dependency_overrides[get_chat_sessions] = lambda: repository
    monkeypatch.setattr(get_settings(), "g8_enabled", True)
    monkeypatch.setattr(get_settings(), "g1_supervisor_enabled", True)
    legacy_answer = ChatService._answer
    monkeypatch.setattr(ChatService, "_answer", AsyncMock(side_effect=AssertionError("legacy")))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        result = await client.post(
            "/api/chat",
            headers=GUEST,
            json={
                "message": question,
                "locale": "ko",
                **(
                    {"requestType": "beauty_consultation"}
                    if implicit_concern
                    else {
                        "requestType": "style_consultation",
                        "styleSearch": True,
                    }
                ),
            },
        )
    assert result.status_code == 200, result.text
    assert result.json()["answer"] == "Final answer from actual read data"
    assert len(model.calls) == 3
    material = json.loads(model.calls[-1][1]["content"])
    assert material["original_request"] == question
    reads = {r["capability"]: r for r in material["reads"]}
    assert reads["general"]["data"]["general_guidance"].startswith("건조할 때는")
    conditions = {c["field"]: c["value"] for c in reads["product"]["conditions"]}
    assert conditions["max_price_krw"] == 20000
    if skincare is not None:
        assert skincare.recommend.await_count == 1
        assert conditions["skin_goals"] == ["dryness"]
    if identity == "missing":
        catalog.search_options.assert_not_awaited()
        assert reads["product"]["outcome"] == "needs_input"
    else:
        assert catalog.search_options.call_args.args[0].max_price_krw == 20000
        assert catalog.search_options.call_args.args[0].category == (
            "skincare" if identity == "kind" else None
        )
        assert conditions["product_requirement"] == {
            identity: "cream" if identity == "kind" else "크림",
        }
        public = result.json()["chatContext"]
        assert public["filters"]["query"] == "크림"
        assert public["filters"]["maxPriceKRW"] == 20000
        assert public["candidateIds"] == [p["id"] for p in result.json()["products"]]
        assert public["session"] and result.json()["sessionStatus"] == "stored"
        monkeypatch.setattr(ChatService, "_answer", legacy_answer)
        model.complete = AsyncMock(
            return_value=json.dumps(
                {
                    "intent": "refine",
                    "scope": "previous",
                    "maxPriceKRW": 30000,
                    "option_search": True,
                }
            )
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            followup = await client.post(
                "/api/chat",
                headers=GUEST,
                json={
                    "message": "예산을 3만원 이하로 바꾸고, 원인 설명은 이제 빼줘.",
                    "locale": "ko",
                    "requestType": "beauty_consultation",
                    "chatContext": public,
                    "recentMessages": [
                        {"id": "first-user", "role": "user", "text": question},
                        {
                            "id": "first-assistant",
                            "role": "assistant",
                            "text": result.json()["answer"],
                        },
                    ],
                },
            )
        assert followup.status_code == 200, followup.text
        assert catalog.search_options.call_args.args[0].max_price_krw == 30000
        assert catalog.search_options.call_args.args[0].query == "크림"
        assert len(model.calls) == 3
        if skincare is not None:
            assert skincare.recommend.await_count == 2
            assert all(c.args[0].goals == ["dryness"] for c in skincare.recommend.await_args_list)
            assert catalog.search_options.call_args.args[0].product_ids == [raw.products[0].id]
            model.complete.return_value = json.dumps(
                {
                    "intent": "search",
                    "scope": "catalog",
                    "query": "크림",
                    "category": "skincare",
                    "optionSearch": True,
                    "clearFilters": ["maxPriceKRW"],
                }
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                independent = await client.post(
                    "/api/chat",
                    headers=GUEST,
                    json={
                        "message": "앞 조건은 모두 빼고 크림을 새로 검색해줘.",
                        "locale": "ko",
                        "requestType": "beauty_consultation",
                        "chatContext": followup.json()["chatContext"],
                    },
                )
            assert independent.status_code == 200, independent.text
            assert skincare.recommend.await_count == 2
            assert catalog.search_options.call_args.args[0].product_ids is None
            assert catalog.search_options.call_args.args[0].max_price_krw is None
            session = ChatResponse.model_validate(independent.json()).chat_context.session
            from app.schemas.chat import ChatSessionState

            stored = ChatSessionState.model_validate_json(
                await repository.client.get(repository.key(session.session_id))
            )
            assert stored.native_product_read is None
    assert "conversation" not in result.json() and "memoryProposal" not in result.json()


@pytest.mark.anyio
@pytest.mark.parametrize("with_style", [False, True])
async def test_multiple_product_tasks_do_not_project_one_ambiguous_public_context(
    monkeypatch,
    with_style,
):
    from tests.test_style_recipe import video

    message = "크림과 로션을 각각 찾아줘."
    if with_style:
        message += " 눈화장이랑 립이 강조된 룩 각각 하나씩 보여줘."
    tasks = tuple(
        TaskProposal(
            task_id=key,
            capability="product",
            operation="search",
            source_quotes=(message,),
            conditions=(
                {
                    "field": "product_requirement",
                    "action": "set",
                    "value": {"name_term": name},
                    "quote": name,
                },
            ),
        )
        for key, name in (("P", "크림"), ("Q", "로션"))
    )
    if with_style:
        tasks += (
            TaskProposal(
                task_id="S",
                capability="style",
                operation="search",
                source_quotes=(message,),
            ),
        )

    class CompositeModel(Model):
        async def complete_with_tools(
            self, messages, tools, *, required_tool, max_output_tokens=None
        ):
            if required_tool != "select_looks":
                return await super().complete_with_tools(
                    messages,
                    tools,
                    required_tool=required_tool,
                    max_output_tokens=max_output_tokens,
                )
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

    model = CompositeModel(SemanticProposal(mode="tasks", new_tasks=tasks))
    catalog = AsyncMock()
    catalog.search_options.return_value = option_result(("크림", "로션"))
    catalog.fetch_style_looks.return_value = [video()]
    catalog.fetch_looks.return_value = []
    app = application(monkeypatch, model, catalog)
    monkeypatch.setattr(get_settings(), "g8_enabled", True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        result = await client.post(
            "/api/chat", headers=GUEST, json={"message": message, "locale": "ko"}
        )
    assert result.status_code == 200, result.text
    assert catalog.search_options.await_count == 2
    assert "chatContext" not in result.json()
    if with_style:
        assert "항목별 후보를 구분하지 못했어요" in result.json()["answer"]
        assert "요청을 나누어 다시 물어봐 주세요" in result.json()["answer"]
        assert "어느 요청의 결과부터 볼까요?" not in result.json()["answer"]
        assert not result.json().get("products")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "kind",
    [
        "toner",
        "cream",
        "lotion",
        "serum",
        "cleanser",
        "mask",
        "cleansing_cream",
        "eye_cream",
    ],
)
async def test_typed_skincare_kind_rejects_conflicting_category_before_catalog(monkeypatch, kind):
    model = Model(
        SemanticProposal(
            mode="tasks",
            new_tasks=(
                TaskProposal(
                    task_id="P",
                    capability="product",
                    operation="search",
                    source_quotes=("fixture",),
                    conditions=(
                        {
                            "field": "product_requirement",
                            "action": "set",
                            "value": {"kind": kind},
                            "quote": "fixture",
                        },
                        {"field": "category", "action": "set", "value": "lip", "quote": "fixture"},
                    ),
                ),
            ),
        )
    )
    catalog = AsyncMock()
    app = application(monkeypatch, model, catalog)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        result = await client.post(
            "/api/chat", headers=GUEST, json={"message": "fixture", "locale": "ko"}
        )
    assert result.status_code == 422 and result.json()["code"] == "consultation_plan_invalid"
    assert len(model.calls) == 1
    catalog.search_options.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("unresolved", [False, True])
async def test_selected_ingredient_question_reaches_native_catalog_read_through_actual_api(
    monkeypatch,
    unresolved,
):
    question = "향료가 들어 있어? 근거를 알려줘."
    model = Model(
        SemanticProposal(
            mode="tasks",
            new_tasks=(
                TaskProposal(
                    task_id="T1",
                    capability="product",
                    operation="ingredient_check",
                    source_quotes=(question,),
                    references=({"selector": "selected", "target": "product", "revision": 1},),
                    conditions=(
                        {
                            "field": "ingredient_conditions",
                            "action": "set",
                            "value": [{"ingredient_name": "향료", "operator": "includes"}],
                            "quote": "향료",
                        },
                    ),
                ),
            ),
        )
    )
    catalog = AsyncMock()
    catalog.get_product.return_value = product("a", 10000)
    catalog.get_ingredients.return_value = CatalogIngredients.model_validate(
        evidence(
            shade="real-shade",
            name="향료",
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
    )
    app = application(monkeypatch, model, catalog)
    monkeypatch.setattr(ChatService, "_answer", AsyncMock(side_effect=AssertionError("legacy")))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        result = await client.post(
            "/api/chat",
            headers=GUEST,
            json={
                "message": question,
                "locale": "ko",
                "requestType": "beauty_consultation",
                "screenContext": {
                    "screenId": "product-detail",
                    "productId": "a",
                    "shadeId": "real-shade",
                },
            },
        )
    assert result.status_code == 200, result.text
    assert len(model.calls) == 2
    assert result.json()["answer"] == "Final answer from actual read data"
    assert result.json()["ingredientResults"][0]["productId"] == "a"
    catalog.get_ingredients.assert_awaited_once_with(
        "a", "real-shade", ingredient_name="향료", operator="includes"
    )
    canonical = json.loads(model.calls[0][1]["content"])["canonical"]
    assert canonical["selected"]["product_id"] == "a"
    material = json.loads(model.calls[1][1]["content"])
    assert material["original_request"] == question
    assert material["reads"][0]["outcome"] == ("partial" if unresolved else "fulfilled")
    assert "polite 해요체" in model.calls[1][0]["content"]
    assert "반말" in model.calls[1][0]["content"]


def test_unified_is_opt_in_and_factory_off_preserves_existing_route(monkeypatch):
    assert Settings(_env_file=None).unified_consultation_enabled is False
    monkeypatch.setattr(get_settings(), "unified_consultation_enabled", False)
    service = get_chat_service(
        llm=object(), ar_llm=object(), catalog=object(), requests=None, sessions=None
    )
    assert service._unified is None


@pytest.mark.anyio
async def test_deployment_env_selects_unified_and_explicit_disable_restores_legacy(monkeypatch):
    monkeypatch.setenv("UNIFIED_CONSULTATION_ENABLED", "true")
    monkeypatch.setenv("UNIFIED_PRICING_MODEL", "synthetic-model")
    monkeypatch.setenv(
        "UNIFIED_MODEL_RATES_USD_PER_MILLION",
        json.dumps(
            {
                "input": 0.1,
                "cached_input": 0.01,
                "cache_write": 0.125,
                "output": 0.5,
            }
        ),
    )
    cfg = Settings(_env_file=None)
    for key in type(cfg).model_fields:
        monkeypatch.setattr(get_settings(), key, getattr(cfg, key))
    model = Model(SemanticProposal(mode="direct", answer="fixture unified response"))
    service = get_chat_service(
        llm=model, ar_llm=model, catalog=AsyncMock(), requests=None, sessions=None
    )
    monkeypatch.setattr(service, "_answer", AsyncMock(side_effect=AssertionError("legacy")))
    result = await service.answer(ChatRequest(message="fixture"), "guest:one")
    assert result.answer == "fixture unified response" and len(model.calls) == 1
    monkeypatch.setattr(get_settings(), "unified_consultation_enabled", False)
    legacy = get_chat_service(
        llm=model, ar_llm=model, catalog=AsyncMock(), requests=None, sessions=None
    )
    assert legacy._unified is None


@pytest.mark.anyio
async def test_public_legacy_budget_followup_reaches_catalog_with_prior_conditions(monkeypatch):
    import time

    from app.schemas.chat import BeautyContext, BeautyFilters
    from tests.test_beauty_consultation import PlanLlm

    class LegacyModel(PlanLlm):
        model = "synthetic-model"

        async def complete_with_usage(self, *args, **kwargs):
            pytest.fail("A legacy-context turn must not start unified interpretation")

    model = LegacyModel(intent="refine", scope="previous", maxPriceKRW=30000, option_search=True)
    catalog = AsyncMock()
    catalog.supports_product_facts = False
    catalog.search_options.return_value = option_result(("크림",))
    app = application(monkeypatch, model, catalog)
    monkeypatch.setattr(get_settings(), "g1_supervisor_enabled", True)
    previous = BeautyContext(
        issued_at=int(time.time()),
        filters=BeautyFilters(
            category="skincare",
            query="크림",
            max_price_krw=20000,
            ingredient_conditions=[{"ingredient_name": "세라마이드", "operator": "includes"}],
        ),
        candidate_ids=["p1"],
        scope_ids=["p1"],
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        result = await client.post(
            "/api/chat",
            headers=GUEST,
            json={
                "message": "예산을 3만원 이하로 바꿔줘.",
                "locale": "ko",
                "requestType": "beauty_consultation",
                "chatContext": previous.model_dump(mode="json", by_alias=True),
            },
        )
    assert result.status_code == 200, result.text
    assert catalog.search_options.call_args is not None, result.text
    sent = catalog.search_options.call_args.args[0]
    assert sent.max_price_krw == 30000 and sent.category == "skincare"
    assert sent.query == "크림"
    assert sent.ingredient_conditions[0].ingredient_name == "세라마이드"
    assert previous.filters.max_price_krw == 20000
    assert result.json()["products"][0]["id"] == "p1"


@pytest.mark.anyio
async def test_selected_product_with_legacy_filters_keeps_exact_ingredient_read(monkeypatch):
    import time

    from app.schemas.chat import BeautyContext, BeautyFilters
    from tests.test_beauty_consultation import PlanLlm

    class LegacyModel(PlanLlm):
        model = "synthetic-model"

        async def complete_with_usage(self, *args, **kwargs):
            pytest.fail("Do not reclassify legacy-context reads in unified")

    model = LegacyModel(
        intent="detail", scope="previous", ingredient_name="향료", ingredient_lookup=True
    )
    catalog = AsyncMock()
    catalog.get_product.return_value = product("a", 15000)
    catalog.get_ingredients.return_value = CatalogIngredients.model_validate(
        evidence(
            pid="a",
            shade="real-shade",
            name="향료",
            operator="includes",
        )
    )
    app = application(monkeypatch, model, catalog)
    previous = BeautyContext(
        issued_at=int(time.time()),
        filters=BeautyFilters(category="lip"),
        candidate_ids=["a"],
        selected_product_id="a",
        shade_selections={"a": "real-shade"},
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        result = await client.post(
            "/api/chat",
            headers=GUEST,
            json={
                "message": "이 제품에 향료 들어 있어?",
                "locale": "ko",
                "requestType": "beauty_consultation",
                "chatContext": previous.model_dump(mode="json", by_alias=True),
            },
        )
    assert result.status_code == 200, result.text
    args, kwargs = catalog.get_ingredients.call_args
    assert args[:2] == ("a", "real-shade")
    assert kwargs["ingredient_name"] == "향료"
    catalog.search_options.assert_not_awaited()


@pytest.mark.anyio
async def test_factory_knowledge_uses_real_internal_and_model_adapters_with_shared_budget(
    monkeypatch,
):
    from app.schemas.knowledge import Location
    from app.services import knowledge_service
    from tests.test_knowledge_service import Model as KnowledgeFixture
    from tests.test_knowledge_service import Retrieval

    message = "볼에 사용하나요?"
    model = Model(
        SemanticProposal(
            mode="tasks",
            new_tasks=(
                TaskProposal(
                    task_id="K",
                    capability="knowledge",
                    operation="consult",
                    source_quotes=(message,),
                ),
            ),
        )
    )
    app = application(monkeypatch, model, AsyncMock())
    cfg = get_settings()
    monkeypatch.setattr(cfg, "g5_enabled", True)
    monkeypatch.setattr(cfg, "g5_openai_api_key", "fixture-key")
    monkeypatch.setattr(cfg, "g5_internal_token", "fixture-token")
    for kind, name in (("knowledge", "gpt-6.1-terra"), ("embedding", "text-embedding-3-large")):
        monkeypatch.setattr(cfg, f"unified_{kind}_pricing_model", name)
        monkeypatch.setattr(
            cfg,
            f"unified_{kind}_rates_usd_per_million",
            dict(cfg.unified_model_rates_usd_per_million),
        )
    seen, clients = [], []

    async def respond(request):
        body = json.loads(request.content)
        seen.append((request.url.path, body))
        if request.url.path == "/search":
            found = await Retrieval().search(body["question"], body["strategy"])
            return httpx.Response(200, json=found.model_dump(mode="json", by_alias=True))
        if request.url.path == "/context":
            rows = await Retrieval().context([Location.model_validate(v) for v in body["evidence"]])
            return httpx.Response(
                200, json=[v.model_dump(mode="json", by_alias=True) for v in rows]
            )
        stage = body["text"]["format"]["name"].removeprefix("g5_")
        output = await KnowledgeFixture().run(stage)
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "usage": output.usage,
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {"type": "output_text", "text": json.dumps(output.content)},
                        ],
                    }
                ],
            },
        )

    def connect(settings, *, remote):
        client = httpx.AsyncClient(
            base_url="https://provider.test/" if remote else "http://catalog.test/",
            transport=httpx.MockTransport(respond),
        )
        clients.append(client)
        return client

    monkeypatch.setattr(knowledge_service, "_knowledge_http", connect)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        result = await client.post(
            "/api/chat", headers=GUEST, json={"message": message, "locale": "ko"}
        )
    assert result.status_code == 200, result.text
    assert [path for path, _ in seen].count("/responses") == 3
    assert [path for path, _ in seen].count("/search") == 1
    assert [path for path, _ in seen].count("/context") == 1
    assert all(client.is_closed for client in clients)
    material = json.loads(model.calls[-1][1]["content"])
    assert material["reads"][0]["capability"] == "knowledge"
    assert material["reads"][0]["outcome"] == "fulfilled"


@pytest.mark.anyio
async def test_actual_entry_connects_bounded_profile_and_quality_without_global_recommend(
    monkeypatch,
):
    from app.schemas.catalog import CatalogProductFactResponse
    from tests.test_specialist_read_boundary import bounded_profile_tools

    catalog, skincare, options, decisions = bounded_profile_tools(missing_review=False)
    original_read = catalog.search_product_facts.side_effect

    async def read(body):
        result = await original_read(body)
        assert body["productIds"] == ["p1"]
        if body.get("skincare") is not None:
            data = result.recommendation
            matches = [m for m in data["overallTop10"] if m["product"]["id"] == "p1"]
            return CatalogProductFactResponse(
                products=[],
                exhaustive=False,
                recommendation={
                    **data,
                    "overallTop5": matches,
                    "overallTop10": matches,
                    "byConcern": {
                        goal: [m for m in group if m["product"]["id"] == "p1"]
                        for goal, group in data["byConcern"].items()
                    },
                },
            )
        return result.model_copy(
            update={"products": [r for r in result.products if r.product.id == "p1"]}
        )

    class BoundedModel(Model):
        async def complete_with_usage(self, messages, **kwargs):
            if messages[0]["content"].startswith("Evaluate only the supplied product requirements"):
                self.calls.append(messages)
                return json.dumps({"decisions": [decisions[0]]}), {
                    "prompt_tokens": 100,
                    "completion_tokens": 20,
                }
            return await super().complete_with_usage(messages, **kwargs)

    catalog.search_product_facts.side_effect = read
    catalog.search_options.return_value = option_result()
    catalog.get_product.return_value = options.products[0]
    model = BoundedModel(
        SemanticProposal(
            mode="tasks",
            new_tasks=(
                TaskProposal(
                    task_id="T1",
                    capability="product",
                    operation="recommend_profile",
                    source_quotes=("fixture",),
                    references=({"selector": "selected", "target": "product", "revision": 1},),
                    conditions=(
                        {
                            "field": "category",
                            "action": "set",
                            "value": "skincare",
                            "quote": "fixture",
                        },
                        {
                            "field": "skin_goals",
                            "action": "set",
                            "value": ["dryness"],
                            "quote": "fixture",
                        },
                        {
                            "field": "max_price_krw",
                            "action": "set",
                            "value": 20000,
                            "quote": "fixture",
                        },
                        {
                            "field": "price_basis",
                            "action": "set",
                            "value": "collected_snapshot",
                            "quote": "fixture",
                        },
                        {
                            "field": "product_requirement",
                            "action": "set",
                            "value": {"kind": "cream"},
                            "quote": "fixture",
                        },
                    ),
                    unresolved_requirements=(
                        {"requirement_id": "R1", "text": "light finish", "quote": "fixture"},
                    ),
                ),
            ),
        )
    )
    monkeypatch.setattr("app.services.chat_service.SkincareRecommendationTool", lambda _: skincare)
    app = application(monkeypatch, model, catalog)
    monkeypatch.setattr(get_settings(), "g5_enabled", True)
    monkeypatch.setattr(get_settings(), "g8_enabled", True)
    monkeypatch.setattr(get_settings(), "g5_internal_token", "fixture")
    monkeypatch.setattr(ChatService, "_answer", AsyncMock(side_effect=AssertionError("legacy")))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        response = await client.post(
            "/api/chat",
            headers=GUEST,
            json={
                "message": "fixture",
                "locale": "ko",
                "screenContext": {"screenId": "product-detail", "productId": "p1"},
            },
        )
    assert response.status_code == 200, response.text
    assert [p["id"] for p in response.json()["products"]] == ["p1"]
    skincare.recommend.assert_not_awaited()
    assert catalog.search_options.call_args.args[0].product_ids == ["p1"]
    material = json.loads(model.calls[-1][1]["content"])
    result = material["reads"][0]
    assert result["operation"] == "recommend_profile"
    assert result["data"]["recommendation_candidates"][0]["quality_checks"][0]["verdict"] == "MATCH"
    assert {c["field"] for c in result["conditions"]} >= {
        "skin_goals",
        "product_requirement",
        "max_price_krw",
    }


@pytest.mark.anyio
async def test_unknown_prices_stop_before_any_model_transmission(monkeypatch):
    model = Model(SemanticProposal(mode="direct", answer="unused"))
    app = application(monkeypatch, model, AsyncMock())
    monkeypatch.setattr(get_settings(), "unified_pricing_model", None)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post("/api/chat", headers=GUEST, json={"message": "hello"})
    assert response.status_code == 503
    assert response.json()["code"] == "consultation_budget_exceeded"
    assert model.calls == []


@pytest.mark.anyio
async def test_enabled_factory_keeps_ar_on_its_protected_entry(monkeypatch):
    model = Model(SemanticProposal(mode="direct", answer="unused"))
    application(monkeypatch, model, AsyncMock())
    service = get_chat_service(
        llm=model, ar_llm=model, catalog=AsyncMock(), requests=None, sessions=None
    )
    legacy = AsyncMock(return_value=ChatResponse(answer="AR boundary", products=[]))
    monkeypatch.setattr(service, "_answer", legacy)
    request = ChatRequest.model_validate(ar_payload())
    response = await service.answer(request, "guest:one")
    assert response.answer == "AR boundary" and legacy.await_count == 1
    assert model.calls == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    "operation,focus,needle,trusted",
    [
        ("guide", {"operation": "guide"}, "아이섀도", False),
        ("registered_products", {"operation": "registered_products"}, "Listed only", False),
        ("registered_products", {"operation": "registered_products"}, "Listed only", True),
        (
            "registered_products",
            {"operation": "registered_products", "zone": "lip"},
            "Listed only",
            False,
        ),
        (
            "registered_products",
            {"operation": "registered_products", "zone": "lip"},
            "Listed only",
            True,
        ),
        (
            "advice",
            {
                "operation": "advice",
                "zone": "blush",
                "advice_kind": "position",
                "allow_general": True,
            },
            "바깥쪽",
            False,
        ),
        (
            "advice",
            {"operation": "advice", "zone": "blush", "advice_kind": "tool", "allow_general": True},
            "브러시",
            False,
        ),
    ],
)
async def test_style_request_uses_actual_factory_and_delivers_the_requested_specialist_data(
    monkeypatch,
    operation,
    focus,
    needle,
    trusted,
):
    from tests.test_style_recipe import StyleCatalog, video

    model = Model(
        SemanticProposal(
            mode="tasks",
            new_tasks=(
                TaskProposal(
                    task_id="T1",
                    capability="style",
                    operation=operation,
                    source_quotes=("fixture",),
                    references=({"selector": "selected", "target": "look", "revision": 1},),
                    style_focus=focus,
                ),
            ),
        )
    )
    look = video()
    if trusted:
        look.id = "-sEFzOlm5xg"
    app = application(monkeypatch, model, StyleCatalog(look))
    monkeypatch.setattr(ChatService, "_answer", AsyncMock(side_effect=AssertionError("legacy")))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/chat",
            headers=GUEST,
            json={
                "message": "fixture",
                "locale": "ko",
                "requestType": "style_consultation",
                "styleContext": {"kind": "video", "lookId": look.id, "currentStep": 1},
            },
        )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["styleRecipe"]["lookId"] == look.id
    assert body["styleContext"]["currentStep"] == 1
    if operation == "registered_products" and trusted:
        assert len(model.calls) == 2
        material = json.loads(model.calls[1][1]["content"])
        data = material["reads"][0]["data"]
        assert needle in json.dumps(data, ensure_ascii=False)
        assert "specialist_guidance" not in data
        assert "catalog_products" not in data and "products" not in data
        assert data["registered_product_count"] == len(data["style_recipe"]["products"])
        assert all(set(p) == {"label", "zone"} for p in data["style_recipe"]["products"])
        if focus.get("zone"):
            assert all(p["zone"] == focus["zone"] for p in data["style_recipe"]["products"])
        else:
            assert len(data["style_recipe"]["products"]) == 3
    elif operation == "registered_products":
        assert len(model.calls) == 1
        assert body["styleRecipe"]["productUsageTrusted"] is False
        assert "실제 사용 여부는 확인되지" in body["answer"]
        assert needle in body["answer"]
        products = body["styleRecipe"]["products"]
        if focus.get("zone"):
            assert len(products) == 1 and products[0]["zone"] == focus["zone"]
        else:
            assert len(products) == 3
    else:
        assert len(model.calls) == 1
        assert needle in body["answer"]
        assert body["styleRecipe"]["basis"] == "video_metadata"
        assert body["styleRecipe"]["videoAnalyzed"] is False


@pytest.mark.anyio
async def test_stale_recipe_step_is_not_executed_as_a_fresh_step(monkeypatch):
    from tests.test_style_recipe import StyleCatalog

    model = Model(
        SemanticProposal(
            mode="tasks",
            new_tasks=(
                TaskProposal(
                    task_id="T1",
                    capability="style",
                    operation="step",
                    source_quotes=("fixture",),
                    references=({"selector": "selected", "target": "look", "revision": 1},),
                    style_focus={"operation": "step", "step": 2},
                ),
            ),
        )
    )
    app = application(monkeypatch, model, StyleCatalog())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/chat",
            headers=GUEST,
            json={
                "message": "fixture",
                "locale": "ko",
                "styleContext": {
                    "kind": "video",
                    "lookId": "ST-A",
                    "currentStep": 1,
                    "recipeVersion": "stale-version",
                },
            },
        )
    assert response.status_code == 200, response.text
    assert response.json()["styleStatus"] == "clarification"
    material = json.loads(model.calls[1][1]["content"])
    assert material["reads"][0]["outcome"] == "needs_input"


@pytest.mark.anyio
async def test_style_search_keeps_metadata_selection_inside_the_existing_specialist(monkeypatch):
    from tests.test_style_recipe import video

    class SearchModel(Model):
        async def complete_with_tools(
            self,
            messages,
            tools,
            *,
            required_tool=None,
            max_output_tokens=None,
        ):
            assert tools, "No redundant acknowledgement model call is needed"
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
                                                "looks": [{"index": 0, "match": "fixture"}],
                                                "adjustments": [],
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

    look = video()
    look.title = "fixture style"
    catalog = AsyncMock()
    catalog.fetch_looks.return_value = []
    catalog.fetch_style_looks.return_value = [look]
    model = SearchModel(
        SemanticProposal(
            mode="tasks",
            new_tasks=(
                TaskProposal(
                    task_id="T1",
                    capability="style",
                    operation="search",
                    source_quotes=("fixture",),
                ),
            ),
        )
    )
    app = application(monkeypatch, model, catalog)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/chat", headers=GUEST, json={"message": "fixture", "locale": "ko"}
        )
    assert response.status_code == 200, response.text
    assert response.json()["styleCandidates"][0]["lookId"] == "ST-A"
    assert len(model.calls) == 3
    assert json.loads(model.calls[-1][1]["content"])["reads"][0]["operation"] == "search"


@pytest.mark.anyio
@pytest.mark.parametrize("with_general", [False, True])
async def test_unmatched_separate_topics_preserve_the_clarification(monkeypatch, with_general):
    from app.services import unified_response_service
    from tests.test_style_recipe import video

    read_data, original_read_data = [], unified_response_service._read_data

    def capture_read_data(*args, **kwargs):
        result = original_read_data(*args, **kwargs)
        read_data.append(result)
        return result

    monkeypatch.setattr(unified_response_service, "_read_data", capture_read_data)

    class SearchModel(Model):
        async def complete_with_usage(self, messages, **kwargs):
            if messages[0]["content"].startswith("You are VISHUE"):
                self.calls.append(messages)
                return "립은 얇게 바르고 농도를 조절해 보세요.", {
                    "prompt_tokens": 100,
                    "completion_tokens": 20,
                }
            return await super().complete_with_usage(messages, **kwargs)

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
                                        "arguments": json.dumps({"looks": [], "adjustments": []}),
                                    },
                                }
                            ]
                        },
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            }, 0.0

    question = "눈화장이 강조된 룩이랑 립이 강조된 룩이랑 각각 하나씩 보여줘"
    look = video()
    look.title = "스모키 눈확장 메이크업"
    catalog = AsyncMock()
    catalog.fetch_looks.return_value = []
    catalog.fetch_style_looks.return_value = [look]
    catalog.fetch_look_tags.return_value = []
    tasks = [
        TaskProposal(
            task_id="T1",
            capability="style",
            operation="search",
            source_quotes=(question,),
        )
    ]
    if with_general:
        tasks.insert(
            0,
            TaskProposal(
                task_id="G",
                capability="general",
                operation="explain",
                source_quotes=(question,),
            ),
        )
    model = SearchModel(SemanticProposal(mode="tasks", new_tasks=tuple(tasks)))
    app = application(monkeypatch, model, catalog)
    if with_general:
        monkeypatch.setattr(get_settings(), "g8_enabled", True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/chat", headers=GUEST, json={"message": question, "locale": "ko"}
        )
    assert response.status_code == 200, response.text
    assert response.json().get("styleCandidates") in (None, [])
    if not with_general:
        assert response.json()["styleStatus"] == "clarification"
    assert "항목별 후보를 구분하지 못했어요" in response.json()["answer"]
    if with_general:
        assert "립은 얇게 바르고 농도를 조절해 보세요" in response.json()["answer"]
    style_read = next(row for row in read_data[0]["reads"] if row["capability"] == "style")["data"][
        "style_search"
    ]
    assert style_read["topic_clarification"] in response.json()["answer"]
    assert len(model.calls) == (3 if with_general else 2)


@pytest.mark.anyio
async def test_empty_look_catalog_uses_existing_unified_writer_for_general_advice(monkeypatch):
    class EmptyWriterModel(Model):
        async def complete_with_usage(self, messages, **kwargs):
            if messages[0]["content"].startswith("Write the final"):
                self.calls.append(messages)
                material = json.loads(messages[1]["content"])
                return json.dumps(
                    {
                        "answer": "차분한 색으로 눈과 입술의 균형을 맞춰 보세요.",
                        "used_evidence_ids": [item["id"] for item in material["evidence"]],
                    }
                ), {"prompt_tokens": 100, "completion_tokens": 20}
            return await super().complete_with_usage(messages, **kwargs)

    question = "결혼식 하객룩 메이크업 추천해줘"
    model = EmptyWriterModel(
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
    catalog.fetch_style_looks.return_value = []
    app = application(monkeypatch, model, catalog)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/chat", headers=GUEST, json={"message": question, "locale": "ko"}
        )
    assert response.status_code == 200, response.text
    assert response.json()["styleCandidates"] == []
    assert "균형을 맞춰 보세요" in response.json()["answer"]
    material = json.loads(model.calls[-1][1]["content"])
    assert material["reads"][0]["outcome"] == "partial"
    assert material["reads"][0]["data"]["style_search"]["matched_count"] == 0
    assert len(model.calls) == 2


@pytest.mark.anyio
async def test_related_look_candidates_reach_final_response_as_partial(monkeypatch):
    from app.services import unified_response_service
    from tests.test_style_search import TOPIC_CHANGES, ReviewedTopicLooks, topic_look

    read_data, original_read_data = [], unified_response_service._read_data

    def capture_read_data(*args, **kwargs):
        result = original_read_data(*args, **kwargs)
        read_data.append(result)
        return result

    monkeypatch.setattr(unified_response_service, "_read_data", capture_read_data)

    class SearchModel(Model):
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

    question = "눈화장이 강조된 룩이랑 립이 강조된 룩이랑 각각 하나씩 보여줘"
    catalog = AsyncMock()
    catalog.fetch_looks.return_value = []
    catalog.fetch_style_looks.return_value = [
        topic_look("eye", "스모키 눈확장 메이크업"),
        topic_look("lip", "레드립 사진 메이크업"),
    ]
    catalog.fetch_look_tags.side_effect = ReviewedTopicLooks().fetch_look_tags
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
    app = application(monkeypatch, model, catalog)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/chat", headers=GUEST, json={"message": question, "locale": "ko"}
        )
    assert response.status_code == 200, response.text
    assert [
        (c["lookId"], c["matchType"], c["topic"]) for c in response.json()["styleCandidates"]
    ] == [
        ("eye", "related", "눈화장"),
        ("lip", "related", "립이"),
    ]
    assert "요청별 후보가 모두 확인되지 않았을 수" in response.json()["answer"]
    assert "실제 눈·립 표현은 영상에서 확인" in response.json()["answer"]
    assert read_data[0]["reads"][0]["data"]["style_search"]["topic_coverage"] == "unconfirmed"
    assert len(model.calls) == 2


def synthetic_shopping_result(*, reference=False, base=False):
    from app.schemas.catalog import OptionSearchResponse

    checks = [
        {"condition": "identity", "verdict": "MATCH", "reason": "verified_option"},
        {
            "condition": "price",
            "verdict": "MATCH",
            "reason": "registered_option_reference",
            "sourceRef": "/api/products/a",
            "sourceVersion": "price-v1",
        },
    ]
    if reference:
        checks.append(
            {
                "condition": "texture",
                "verdict": "UNKNOWN",
                "reason": "option_texture_unverified",
                "textureBasis": "product_name",
                "textureCode": "matte",
                "sourceRef": "https://catalog.test/product/a",
                "sourceVersion": "texture-v1",
            }
        )
    return OptionSearchResponse.model_validate(
        {
            "status": "PARTIAL" if reference else "SUCCESS",
            "items": [
                {
                    "productId": "a",
                    "shadeId": "real-shade",
                    "optionId": "option-a",
                    "sourceVersion": "option-v1",
                    **({"productType": "cushion"} if base else {}),
                    "group": "REFERENCE_ONLY" if reference else "ELIGIBLE",
                    "checks": checks,
                    "price": {
                        "requestedBasis": "catalog_reference",
                        "observedBasis": "collected_snapshot",
                        "amountKRW": 15000,
                        "observedAt": "2026-11-30T00:00:00Z",
                        "sourceRef": "/api/products/a",
                        "sourceVersion": "price-v1",
                        "checkedAt": "2026-12-01T00:00:00Z",
                    },
                }
            ],
            "products": [],
            "checkedScope": {
                "candidateProducts": 1,
                "candidateOptions": 1,
                "checkedOptions": 1,
                "unidentifiedOptions": 0,
                "exhaustive": True,
                "stoppedReason": "COMPLETE",
                "errors": 0,
            },
            "excludedCount": 0,
            "omittedCount": 0,
        }
    )


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["valid", "mismatch", "omitted", "empty", "combined"])
async def test_final_reference_card_identity_mismatch_uses_validated_fallback(monkeypatch, mode):
    from app.schemas.catalog import OptionCheck

    question = "보습 쿠션 3만원 이하로 두 개 보여줘"
    product_task = TaskProposal(
        task_id="P",
        capability="product",
        operation="search",
        source_quotes=(question,),
        conditions=(
            {"field": "category", "action": "set", "value": "base", "quote": question},
            {"field": "product_type", "action": "set", "value": "cushion", "quote": question},
            {"field": "max_price_krw", "action": "set", "value": 30000, "quote": question},
            {"field": "moisturizing", "action": "set", "value": True, "quote": question},
        ),
    )
    tasks = (
        (
            TaskProposal(
                task_id="G", capability="general", operation="explain", source_quotes=(question,)
            ),
        )
        if mode == "combined"
        else ()
    ) + (product_task,)
    proposal = SemanticProposal(mode="tasks", new_tasks=tasks)

    class WriterModel(Model):
        async def complete_with_usage(self, messages, **kwargs):
            if messages[0]["content"].startswith("You are VISHUE"):
                self.calls.append(messages)
                return "일반 설명입니다.", {"prompt_tokens": 100, "completion_tokens": 20}
            if messages[0]["content"].startswith("Write the final"):
                self.calls.append(messages)
                material = json.loads(messages[1]["content"])
                draft = {
                    "answer": "참고 상품 a의 보습 여부는 미확인이에요.",
                    "used_evidence_ids": [material["evidence"][0]["id"]],
                }
                if mode not in {"omitted", "combined"}:
                    draft["reference_product_ids"] = (
                        [] if mode == "empty" else ["b" if mode == "mismatch" else "a"]
                    )
                return json.dumps(draft), {"prompt_tokens": 100, "completion_tokens": 20}
            return await super().complete_with_usage(messages, **kwargs)

        async def complete_with_tools(self, messages, tools, **kwargs):
            schema = tools[0]["function"]["parameters"]
            assert "reference_product_ids" in schema["required"]
            return await super().complete_with_tools(messages, tools, **kwargs)

    search = synthetic_shopping_result(reference=True, base=True)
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
    catalog.search_options.return_value = search
    catalog.get_product.side_effect = lambda pid: product(pid, 15000, category="base")
    model = WriterModel(proposal)
    app = application(monkeypatch, model, catalog)
    monkeypatch.setattr(get_settings(), "g8_enabled", True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        result = await client.post(
            "/api/chat", headers=GUEST, json={"message": question, "locale": "ko"}
        )
    assert result.status_code == 200, result.text
    body = result.json()
    if mode == "mismatch":
        assert "참고 상품 a의 보습 여부는 미확인이에요." not in body["answer"]
        assert all(p["id"] != "b" for p in body["products"])
        assert body["consultation"]["status"] == "partial"
    elif mode == "combined":
        assert body["answer"] == "참고 상품 a의 보습 여부는 미확인이에요."
        assert body["products"] == []
    elif mode in {"omitted", "empty"}:
        assert "보습이 확인된 제품은 없어요" in body["answer"]
        assert body["products"] == []
        assert body["consultation"]["status"] == "partial"
    else:
        assert "일부 요청 특성은 확인되지 않았어요" in body["answer"]
        assert "Catalog Brand a" in body["answer"]
        assert [p["id"] for p in body["products"]] == ["a"]
        assert body["optionSearch"]["items"][0]["group"] == "REFERENCE_ONLY"


@pytest.mark.anyio
@pytest.mark.parametrize("base", [False, True])
async def test_product_search_handoff_enriches_same_product_and_preserves_unresolved_goal(
    monkeypatch,
    base,
):
    conditions = [
        {"field": "max_price_krw", "action": "set", "value": 30000, "quote": "fixture"},
    ]
    if base:
        conditions.append(
            {"field": "product_type", "action": "set", "value": "cushion", "quote": "fixture"}
        )
    else:
        conditions += [
            {"field": "category", "action": "set", "value": "lip", "quote": "fixture"},
            {"field": "texture", "action": "set", "value": "matte", "quote": "fixture"},
        ]
    model = Model(
        SemanticProposal(
            mode="tasks",
            new_tasks=(
                TaskProposal(
                    task_id="T1",
                    capability="product",
                    operation="search",
                    source_quotes=("fixture",),
                    conditions=conditions,
                    unresolved_requirements=(
                        {"requirement_id": "R1", "text": "quality information", "quote": "fixture"},
                    ),
                ),
            ),
        )
    )
    catalog = AsyncMock()
    raw = synthetic_shopping_result(reference=not base, base=base)
    catalog.search_options.return_value = raw
    catalog.get_product.return_value = product("a", 15000, category="base" if base else "lip")
    app = application(monkeypatch, model, catalog)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/chat", headers=GUEST, json={"message": "fixture", "locale": "ko"}
        )
    assert response.status_code == 200, response.text
    assert response.json()["products"] == []
    material = json.loads(model.calls[-1][1]["content"])
    read = material["reads"][0]
    assert read["unresolved_requirements"][0]["requirement_id"] == "R1"
    assert read["outcome"] == "partial"
    assert read["data"]["recommendation_candidates"] == []
    candidate = read["data"]["reference_candidates"][0]
    assert candidate["name"] == "a" and candidate["price"]["amountKRW"] == 15000
    wire = catalog.search_options.call_args.args[0]
    assert wire.category == ("base" if base else "lip")
    if base:
        assert wire.product_type == "cushion"
    else:
        assert raw.items[0].checks[-1].verdict == "UNKNOWN"


@pytest.mark.anyio
async def test_product_enrichment_rejects_another_products_metadata(monkeypatch):
    model = Model(
        SemanticProposal(
            mode="tasks",
            new_tasks=(
                TaskProposal(
                    task_id="T1",
                    capability="product",
                    operation="search",
                    source_quotes=("fixture",),
                    conditions=(
                        {"field": "category", "action": "set", "value": "lip", "quote": "fixture"},
                        {"field": "texture", "action": "set", "value": "matte", "quote": "fixture"},
                    ),
                ),
            ),
        )
    )
    catalog = AsyncMock()
    catalog.search_options.return_value = synthetic_shopping_result(reference=True)
    catalog.get_product.return_value = product("wrong-owner-product", 15000)
    app = application(monkeypatch, model, catalog)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/chat", headers=GUEST, json={"message": "fixture", "locale": "ko"}
        )
    assert response.status_code == 200, response.text
    material = json.loads(model.calls[-1][1]["content"])
    assert "wrong-owner-product" not in json.dumps(material)
    assert not material["reads"][0]["data"]["recommendation_candidates"]


@pytest.mark.anyio
@pytest.mark.parametrize("verdict", ["MATCH", "UNKNOWN"])
@pytest.mark.parametrize("combined", [False, True])
async def test_factory_connects_product_review_judgment_without_relaxing_requirements(
    monkeypatch,
    verdict,
    combined,
):
    from tests.test_product_quality_service import decision, source

    class QualityModel(Model):
        async def complete_with_usage(self, messages, **kwargs):
            if messages[0]["content"].startswith("Evaluate only the supplied product requirements"):
                self.calls.append(messages)
                return json.dumps(
                    {
                        "decisions": [
                            decision(
                                **(
                                    {}
                                    if verdict == "MATCH"
                                    else {
                                        "verdict": "UNKNOWN",
                                        "evidence_id": None,
                                        "quote": None,
                                    }
                                )
                            )
                        ]
                    }
                ), {"prompt_tokens": 100, "completion_tokens": 20}
            if combined and len(self.calls) == 1:
                self.calls.append(messages)
                return "Ordinary explanation", {"prompt_tokens": 100, "completion_tokens": 20}
            return await super().complete_with_usage(messages, **kwargs)

    proposal = SemanticProposal(
        mode="tasks",
        new_tasks=(
            (
                TaskProposal(
                    task_id="G",
                    capability="general",
                    operation="explain",
                    source_quotes=("fixture",),
                ),
            )
            if combined
            else ()
        )
        + (
            TaskProposal(
                task_id="T1",
                capability="product",
                operation="search",
                source_quotes=("fixture",),
                conditions=(
                    {"field": "category", "action": "set", "value": "lip", "quote": "fixture"},
                ),
                unresolved_requirements=(
                    {"requirement_id": "R1", "text": "quality information", "quote": "fixture"},
                ),
            ),
        ),
    )
    model, catalog = QualityModel(proposal), AsyncMock()
    catalog.supports_product_facts = True
    catalog.search_product_facts.return_value = source()
    catalog.search_options.return_value = synthetic_shopping_result()
    catalog.get_product.return_value = product("a", 15000)
    app = application(monkeypatch, model, catalog)
    monkeypatch.setattr(get_settings(), "g8_enabled", True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/chat", headers=GUEST, json={"message": "fixture", "locale": "ko"}
        )
    assert response.status_code == 200, response.text
    assert bool(response.json()["products"]) == (verdict == "MATCH")
    material = json.loads(model.calls[-1][1]["content"])
    read = next(r for r in material["reads"] if r["capability"] == "product")
    name = "recommendation_candidates" if verdict == "MATCH" else "reference_candidates"
    assert read["data"][name][0]["quality_checks"][0]["verdict"] == verdict
    assert read["data"]["product_review_facts"][0]["evidenceId"] == "f1"
    assert catalog.search_options.call_args.args[0].product_ids == ["a"]
    assert len(model.calls) == (4 if combined else 3)
    assert read["applied_memory"] == []
    assert {c["field"] for c in read["conditions"]} == {"category"}
    assert read["unresolved_requirements"][0]["requirement_id"] == "R1"
    if combined:
        general = next(r for r in material["reads"] if r["capability"] == "general")
        assert general["data"]["general_guidance"] == "Ordinary explanation"


@pytest.mark.anyio
@pytest.mark.parametrize("literal_kind", [False, True])
@pytest.mark.parametrize("combined", [False, True])
@pytest.mark.parametrize("reference", [False, True])
async def test_factory_connects_explicit_skin_goal_without_invented_memory(
    monkeypatch,
    literal_kind,
    combined,
    reference,
):
    from app.schemas.skincare_recommendation import SkincareRecommendation
    from tests.test_skincare_recommendation_tool import match, payload

    recommendation = SkincareRecommendation.model_validate(
        payload(
            ("dryness",),
            matches=[match("dryness")],
        )
    )
    skincare = AsyncMock()
    skincare.recommend.return_value = recommendation
    monkeypatch.setattr("app.services.chat_service.SkincareRecommendationTool", lambda _: skincare)

    class GoalModel(Model):
        async def complete_with_usage(self, messages, **kwargs):
            if reference and messages[0]["content"].startswith("Write the final"):
                self.calls.append(messages)
                material = json.loads(messages[1]["content"])
                return json.dumps(
                    {
                        "answer": "Actual skincare reference",
                        "used_evidence_ids": [material["evidence"][0]["id"]],
                        "reference_product_ids": ["product-1"],
                    }
                ), {
                    "prompt_tokens": 100,
                    "completion_tokens": 20,
                }
            if combined and len(self.calls) == 1:
                self.calls.append(messages)
                return "Ordinary concern explanation", {
                    "prompt_tokens": 100,
                    "completion_tokens": 20,
                }
            return await super().complete_with_usage(messages, **kwargs)

    model = GoalModel(
        SemanticProposal(
            mode="tasks",
            new_tasks=(
                (
                    TaskProposal(
                        task_id="G",
                        capability="general",
                        operation="explain",
                        source_quotes=("fixture",),
                    ),
                )
                if combined
                else ()
            )
            + (
                TaskProposal(
                    task_id="T1",
                    capability="product",
                    operation="recommend_profile",
                    source_quotes=("fixture",),
                    conditions=(
                        {
                            "field": "category",
                            "action": "set",
                            "value": "skincare",
                            "quote": "fixture",
                        },
                        {
                            "field": "skin_goals",
                            "action": "set",
                            "value": ["dryness"],
                            "quote": "fixture",
                        },
                        {
                            "field": "moisturizing",
                            "action": "set",
                            "value": True,
                            "quote": "fixture",
                        },
                        {
                            "field": "max_price_krw",
                            "action": "set",
                            "value": 20000,
                            "quote": "fixture",
                        },
                    )
                    + (
                        (
                            {
                                "field": "product_requirement",
                                "action": "set",
                                "value": {"name_term": "제품"},
                                "quote": "제품",
                            },
                        )
                        if literal_kind
                        else ()
                    ),
                ),
            ),
        )
    )
    raw = synthetic_shopping_result(reference=reference)
    raw.items[0].product_id, raw.items[0].option_id = "product-1", "option-1"
    raw.items[0].shade_id = None
    if reference:
        raw.items[0].group = "REFERENCE_ONLY"
    raw.products = [recommendation.overall_top10[0].product]
    catalog = AsyncMock()
    catalog.search_options.return_value = raw
    app = application(monkeypatch, model, catalog)
    monkeypatch.setattr(get_settings(), "g8_enabled", True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/chat", headers=GUEST, json={"message": "fixture 제품", "locale": "ko"}
        )
    assert response.status_code == 200, response.text
    assert response.json()["products"][0]["id"] == "product-1"
    supplied = skincare.recommend.call_args.args[0]
    assert supplied.goals == ["dryness"] and supplied.skin_type is None
    assert not response.json().get("appliedMemories")
    reads = json.loads(model.calls[-1][1]["content"])["reads"]
    data = next(r["data"] for r in reads if r["capability"] == "product")
    candidate = data["reference_candidates" if reference else "recommendation_candidates"][0]
    if reference:
        assert data["recommendation_candidates"] == []
        assert response.json()["optionSearch"]["items"][0]["group"] == "REFERENCE_ONLY"
    assert {"skin_goals", "moisturizing", "max_price_krw"} <= set(candidate["matched_conditions"])
    assert candidate["skincare_reasons"][0]["reasons"][0]["goal"] == "dryness"
    assert catalog.search_options.call_args.args[0].query == ("제품" if literal_kind else "")
    assert catalog.search_options.call_args.args[0].max_price_krw == 20000
    assert len(model.calls) == (3 if combined else 2)
    if combined:
        assert (
            next(r for r in reads if r["capability"] == "general")["data"]["general_guidance"]
            == "Ordinary concern explanation"
        )


@pytest.mark.anyio
async def test_guest_cannot_gain_saved_color_from_a_semantic_need(monkeypatch):
    from app.schemas.consultation_request import MemoryNeed

    message = "내 취향에 맞는 립 제품 추천해줘"
    model = Model(
        SemanticProposal(
            mode="tasks",
            new_tasks=(
                TaskProposal(
                    task_id="P",
                    capability="product",
                    operation="search",
                    source_quotes=(message,),
                    conditions=(
                        {"field": "category", "action": "set", "value": "lip", "quote": "립"},
                    ),
                    memory_needs=(MemoryNeed(key="makeup.color", area="lip"),),
                ),
            ),
        )
    )
    catalog = AsyncMock()
    app = application(monkeypatch, model, catalog)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/chat", headers=GUEST, json={"message": message, "locale": "ko"}
        )
    assert response.status_code == 503
    assert response.json()["code"] == "consultation_memory_unavailable"
    catalog.search_options.assert_not_awaited()
    assert len(model.calls) == 1


@pytest.mark.anyio
async def test_unified_recipe_moves_from_current_step_in_each_direction(monkeypatch):
    from tests.test_style_recipe import StyleCatalog

    model = Model(None)
    app = application(monkeypatch, model, StyleCatalog())
    style = {"kind": "video", "lookId": "ST-A"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for message, selector, expected in (
            ("두 번째 단계 알려줘", {"step": 2}, 1),
            ("다음 단계 알려줘", {"direction": "next"}, 2),
            ("이전 단계로 가줘", {"direction": "previous"}, 1),
        ):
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
            result = await client.post(
                "/api/chat",
                headers=GUEST,
                json={
                    "message": message,
                    "locale": "ko",
                    "requestType": "style_consultation",
                    "styleContext": style,
                },
            )
            assert result.status_code == 200, result.text
            style = result.json()["styleContext"]
            assert (style["lookId"], style["currentStep"]) == ("ST-A", expected)


@pytest.mark.anyio
async def test_two_named_prices_reach_catalog_comparison(monkeypatch):
    names = ("브랜드A 립틴트", "브랜드B 립틴트")
    basis_quote = "앱 등록 가격"
    message = f"{names[0]}와 {names[1]}의 {basis_quote} 차이는?"
    proposal = SemanticProposal(
        mode="tasks",
        new_tasks=tuple(
            TaskProposal(
                task_id=f"P{i}",
                capability="product",
                operation="price",
                source_quotes=(name, basis_quote),
                conditions=[
                    {
                        "field": "product_requirement",
                        "action": "set",
                        "value": {"name_term": name},
                        "quote": name,
                    },
                    {
                        "field": "price_basis",
                        "action": "set",
                        "value": "catalog_reference",
                        "quote": basis_quote,
                    },
                ],
            )
            for i, name in enumerate(names, 1)
        ),
    )
    products = {}
    for i, (name, price) in enumerate(zip(names, (9900, 15200), strict=True), 1):
        row = product(f"p{i}", price)
        row.name = row.name_ko = name
        row.brand = name.split()[0]
        products[name] = row
    catalog = AsyncMock()
    catalog.search_products.side_effect = lambda *, q, **kwargs: [products[q]]
    catalog.get_product.side_effect = {p.id: p for p in products.values()}.get
    model = Model(proposal)
    app = application(monkeypatch, model, catalog)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        reply = await client.post(
            "/api/chat", headers=GUEST, json={"message": message, "locale": "ko"}
        )
    assert reply.status_code == 200, reply.text
    assert [call.kwargs["q"] for call in catalog.search_products.await_args_list] == list(names)
    read = json.loads(model.calls[-1][1]["content"])["reads"][0]
    assert read["operation"] == "compare"
    assert {(row["id"], row["price_krw"]) for row in read["data"]["catalog_products"]} == {
        ("p1", 9900),
        ("p2", 15200),
    }


@pytest.mark.anyio
async def test_try_on_search_only_cards_with_matching_app_option(monkeypatch):
    from app.schemas.catalog import CatalogProductOption, CatalogShade

    message = "연한 코랄 립 두 개만 보여줘. 카메라로 발라볼 수 있는 걸로."
    model = Model(
        SemanticProposal(
            mode="tasks",
            new_tasks=(
                TaskProposal(
                    task_id="P1",
                    capability="product",
                    operation="search",
                    source_quotes=(message,),
                    conditions=[
                        {"field": "category", "action": "set", "value": "lip", "quote": "립"},
                        {
                            "field": "ar_option",
                            "action": "set",
                            "value": {"color_family": "coral", "prefer_lighter": True, "limit": 2},
                            "quote": message,
                        },
                    ],
                ),
            ),
        )
    )
    result = option_result(("코랄1", "코랄2", "코랄3"))
    for i, (row, item) in enumerate(zip(result.products, result.items, strict=True), 1):
        shade = CatalogShade(
            id=f"coral-{i}",
            name=f"코랄{i}",
            hex="#FAA299",
            color_family="coral",
            color_source="option_chip",
            measure_method="estimated",
        )
        row.category = "lip"
        row.shades = [shade, shade.model_copy(update={"id": "other-shade"})]
        item.shade_id = shade.id
    catalog = AsyncMock()
    catalog.search_options.return_value = result
    catalog.get_product_option.side_effect = [
        CatalogProductOption(
            product_id="p1", option_id="sale-1", name="코랄1", ar_shade_id="coral-1"
        ),
        CatalogProductOption(
            product_id="p2", option_id="sale-2", name="코랄2", ar_shade_id="other-shade"
        ),
        None,
    ]
    app = application(monkeypatch, model, catalog)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        reply = await client.post(
            "/api/chat", headers=GUEST, json={"message": message, "locale": "ko"}
        )
    assert reply.status_code == 200, reply.text
    assert [call.args for call in catalog.get_product_option.await_args_list] == [
        ("p1", "sale-1"),
        ("p2", "sale-2"),
        ("p3", "sale-3"),
    ]
    body = reply.json()
    assert [card["id"] for card in body["products"]] == ["p1"]
    items = body["optionSearch"]["items"]
    assert [(item["productId"], item["shadeId"]) for item in items] == [("p1", "coral-1")]
    assert any(
        check["condition"] == "ar_option" and check["verdict"] == "MATCH"
        for check in items[0]["checks"]
    )
