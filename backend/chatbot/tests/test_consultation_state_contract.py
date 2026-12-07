"""Offline state/receipt fixtures only; no persistence, native service or model calls."""

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.repositories.checkpoint_repository import _FreshCheckpointWriter
from app.schemas.chat import (
    BeautyContext,
    BeautyFilters,
    ChatRequest,
    ChatResponse,
    ChatSessionState,
)
from app.schemas.consultation_parent import ConsultationParent, ParentTask
from app.schemas.consultation_request import (
    Condition,
    OutputRequirements,
    ProductReference,
    RequestEnvelope,
    ResultSetReference,
    SemanticProposal,
    TaskDelta,
    TaskProposal,
    TaskSnapshot,
)
from app.schemas.consultation_state import (
    CheckpointEvidence,
    CompletionReceipt,
    MemoryFence,
    SessionCompletionBinding,
    StoredConversationContextV2,
    StoredParentV2,
    StoredResultSnapshot,
    StoredTaskV2,
)
from app.schemas.conversation import StoredConversationContext, StoredMemoryRef
from app.services.consultation_request_contract import bind_reference, compile_request
from app.services.consultation_state_contract import (
    StateContractViolation,
    bind_server_context,
    checked_next_context,
    prepare_state_transition,
    read_compatible_state,
    rollback_candidate,
    stage_next_context,
    task_contract_fingerprint,
    validate_server_context,
    verify_completion_binding,
)
from app.services.consultation_task_adapter import fingerprint
from app.services.conversation_context import display_payload, read_context, restore_response
from app.services.conversation_service import _safe_context
from tests.test_consultation_execution_contract import no_network as no_network
from tests.test_consultation_request_contract import envelope


def test_staged_reg_t05_keeps_recommendation_inputs_when_explanation_is_withdrawn():
    room, first_id = uuid4(), uuid4()
    first = ChatRequest(
        message="피부가 건조해. 2만원 이하 크림과 원인 설명을 부탁해.",
        locale="ko",
        request_id=first_id,
        conversation_id=room,
        expected_conversation_version=0,
    )
    raw = {"schemaVersion": 1}
    proof = bind_server_context(raw, first, "owner", 0, MemoryFence(epoch=0))
    proposal = SemanticProposal(
        mode="tasks",
        new_tasks=(
            TaskProposal(
                task_id="P",
                capability="product",
                operation="recommend_profile",
                source_quotes=(first.message,),
                conditions=(
                    {"field": "skin_goals", "action": "set", "value": ["dryness"], "quote": "건조"},
                    {
                        "field": "product_requirement",
                        "action": "set",
                        "value": {"kind": "cream"},
                        "quote": "크림",
                    },
                    {
                        "field": "max_price_krw",
                        "action": "set",
                        "value": 20000,
                        "quote": "2만원 이하",
                    },
                ),
            ),
        ),
    )
    decision = compile_request(proposal, RequestEnvelope(first, proof.request_state))
    candidate = stage_next_context(
        proof,
        decision,
        (),
        ChatResponse(answer="fixture", products=[]),
        plan_id=uuid4(),
    )
    saved = raw_context(checked_next_context(candidate, raw))
    assert raw == {"schemaVersion": 1}
    restored = read(saved, version=1).request_state
    second = ChatRequest(
        message="예산을 3만원 이하로 바꾸고, 원인 설명은 이제 빼줘.",
        locale="ko",
        request_id=uuid4(),
        conversation_id=room,
        expected_conversation_version=1,
    )
    proof2 = bind_server_context(saved, second, "owner", 1, MemoryFence(epoch=0))
    decision2 = compile_request(
        SemanticProposal(
            mode="tasks",
            plan_id=restored.plan_id,
            version=restored.version,
            changes=(
                TaskDelta(
                    task_id="P",
                    operation="update",
                    quote=second.message,
                    condition_changes=(
                        {
                            "field": "max_price_krw",
                            "action": "set",
                            "value": 30000,
                            "quote": "3만원 이하",
                        },
                    ),
                    requirement_changes=(
                        {
                            "field": "include_explanation",
                            "value": False,
                            "quote": "원인 설명은 이제 빼줘",
                        },
                    ),
                ),
            ),
        ),
        RequestEnvelope(second, proof2.request_state),
    )
    task = decision2.changes[0].task
    assert task.knowledge_for_recommendation == "as_needed"
    candidate2 = stage_next_context(
        proof2,
        decision2,
        (),
        ChatResponse(answer="fixture", products=[]),
        plan_id=restored.plan_id,
    )
    final = read(raw_context(candidate2.context), version=2).request_state.tasks[0]
    values = {c.field: c.value for c in final.conditions}
    assert values == {
        "skin_goals": ["dryness"],
        "product_requirement": {"kind": "cream"},
        "max_price_krw": 30000,
    }
    assert not final.requirements.include_explanation and final.requirements.include_products
    with pytest.raises(ValidationError):
        read_context(saved)  # The original v1 decoder remains strict.
    candidate.context.consultation_parent.tasks[0].conditions[0].value.append("pores")
    failure("next_contract_changed", checked_next_context, candidate, raw)


def test_pending_selection_question_survives_general_turn_and_is_removed_on_withdrawal():
    from app.schemas.consultation_parent import ParentQuestion

    task = stored_task().model_copy(update={"status": "waiting_user"})
    context = v2_context(task)
    parent = context.consultation_parent
    parent.pending_questions = [
        ParentQuestion(
            task_id=task.task_id,
            goal=task.goal,
            version=parent.version,
            text="Which shade?",
            input_key="selection",
        )
    ]
    raw = raw_context(context)
    req = ChatRequest(
        message="ordinary",
        locale="ko",
        request_id=uuid4(),
        conversation_id=uuid4(),
        expected_conversation_version=5,
    )
    proof = bind_server_context(raw, req, "owner", 5, MemoryFence(epoch=0))
    direct = compile_request(
        SemanticProposal(mode="direct", answer="ordinary reply"),
        RequestEnvelope(req, proof.request_state),
    )
    staged = stage_next_context(
        proof,
        direct,
        (),
        ChatResponse(answer="ordinary reply", products=[]),
        plan_id=parent.plan_id,
    )
    assert staged.context.consultation_parent.pending_questions == parent.pending_questions
    assert staged.context.consultation_parent.tasks[0].conditions == task.conditions
    withdrawn = compile_request(
        SemanticProposal(
            mode="tasks",
            plan_id=parent.plan_id,
            version=parent.version,
            changes=(TaskDelta(task_id=task.task_id, operation="withdraw", quote="ordinary"),),
        ),
        RequestEnvelope(req, proof.request_state),
    )
    staged = stage_next_context(
        proof, withdrawn, (), ChatResponse(answer="done", products=[]), plan_id=parent.plan_id
    )
    assert staged.context.consultation_parent.pending_questions == []


@pytest.mark.parametrize("zone", ["eyeliner", "blush", None])
@pytest.mark.parametrize(
    "text", ["Actual stored ownership question", "", "x" * 2100], ids=["normal", "empty", "long"]
)
def test_pending_question_metadata_is_projected_from_stored_facts_without_storage_change(
    zone,
    text,
):
    from app.schemas.consultation_parent import ParentQuestion

    task = stored_task(goal="owned_look", operation="recommend_missing").model_copy(
        update={"status": "waiting_user"},
    )
    context = v2_context(task)
    parent = context.consultation_parent
    parent.pending_questions = [
        ParentQuestion(
            task_id=task.task_id,
            goal=task.goal,
            version=parent.version,
            input_key="ownership",
            need_id="actual-need",
            text=text,
            zone=zone,
        )
    ]
    raw = raw_context(context)
    before = deepcopy(raw)
    restored = read(raw)
    assert restored.status == "complete"
    question = restored.request_state.pending_questions[0]
    assert question.text == text and question.zone == zone
    assert question.need_id == "actual-need" and question.parent_version == parent.version
    assert raw == before and raw_context(context) == before
    assert not restored.grants_execution


def test_ambiguous_completed_task_choice_restores_as_a_versioned_pending_question():
    from app.schemas.conversation import StoredProductContext
    from app.services.consultation_request_contract import prepare_selection_change
    from tests.test_consultation_request_contract import alternate_selection_fixture

    env, proposal = alternate_selection_fixture()
    original = env.state.tasks[0]
    task = stored_task(
        task_id="P",
        operation="ingredient_check",
        conditions=original.conditions,
        bound_references=original.references,
    )
    context = v2_context(task)
    context.product = StoredProductContext(selected_product_id="a", selected_shade_id="real-shade")
    context.selection_revision = 1
    env.request.conversation_id = uuid4()
    env.request.expected_conversation_version = 5
    proof = bind_server_context(raw_context(context), env.request, "owner", 5, MemoryFence(epoch=0))
    proposal = proposal.model_copy(
        update={"plan_id": proof.request_state.plan_id, "version": proof.request_state.version}
    )
    clean, _, _ = prepare_selection_change(
        proposal,
        RequestEnvelope(env.request, proof.request_state),
    )
    decision = compile_request(clean, RequestEnvelope(env.request, proof.request_state))
    candidate = stage_next_context(
        proof,
        decision,
        (),
        ChatResponse(answer="Choose an actual shade", products=[]),
        plan_id=proof.request_state.plan_id,
        pending_selection=("P", "Alternative A or B?"),
    )
    restored = read_compatible_state(
        raw_context(candidate.context), conversation_version=6, memory_fence=proof.memory_fence
    )
    assert restored.status == "complete"
    parent = candidate.context.consultation_parent
    assert restored.request_state.pending_questions[0].parent_version == parent.version
    assert candidate.context.consultation_parent.tasks[0].status == "waiting_user"
    assert restored.request_state.selected.shade_id == "real-shade"
    assert restored.request_state.tasks[0].conditions == original.conditions


@pytest.mark.parametrize("current_version", [1, 2])
def test_retained_memory_input_is_a_dependency_without_product_application(current_version):
    from app.services.consultation_request_contract import resolve_task_memory_input

    memory_id = uuid4()
    req = ChatRequest(
        message="fixture",
        request_id=uuid4(),
        conversation_id=uuid4(),
        expected_conversation_version=0,
    )
    proof = bind_server_context(
        {},
        req,
        "owner",
        0,
        MemoryFence(
            epoch=0,
            versions={str(memory_id): current_version},
        ),
    )
    decision = compile_request(
        SemanticProposal(
            mode="tasks",
            new_tasks=(
                TaskProposal(
                    task_id="P",
                    capability="product",
                    operation="recommend_profile",
                    source_quotes=(req.message,),
                    memory_needs=({"key": "skin.type"},),
                ),
            ),
        ),
        RequestEnvelope(req, proof.request_state),
    )
    resolved = resolve_task_memory_input(
        decision.new_tasks[0],
        Condition(
            field="skin_type",
            value="dry",
            origin="approved_memory",
            strength="preference",
            source_ref=str(memory_id),
            source_version=1,
        ),
        proof.request_state,
    )
    record = SimpleNamespace(
        task_id="P",
        inputs={"task": resolved.model_dump()},
        status="waiting_user",
        missing_inputs=[],
        memory_use=[],
        capability="product",
        operation="recommend_profile",
    )
    arguments = (
        proof,
        decision,
        (SimpleNamespace(result=record),),
        ChatResponse(answer="fixture", products=[]),
    )
    if current_version != 1:
        failure("stored_memory_dependency_changed", stage_next_context, *arguments, plan_id=uuid4())
        return
    staged = stage_next_context(*arguments, plan_id=uuid4())
    saved = raw_context(staged.context)
    assert saved["memoryRefs"] == [{"memoryId": str(memory_id), "version": 1}]
    restored = read_compatible_state(saved, conversation_version=1, memory_fence=proof.memory_fence)
    assert restored.status == "complete"
    assert staged.context.consultation_parent.tasks[0].status == "waiting_user"
    assert record.memory_use == []


@pytest.mark.parametrize("operation", ["advice", "search"])
def test_current_style_focus_search_conditions_and_unresolved_requirements_roundtrip(operation):
    unresolved = ({"requirement_id": "R", "text": "pending property", "quote": "fixture"},)
    task = stored_task(
        goal="style",
        operation=operation,
        style_focus={
            "operation": "advice",
            "zone": "blush",
            "advice_kind": "tool",
            "allow_general": True,
        }
        if operation == "advice"
        else None,
        style_conditions=({"slot": "occasion", "value": "출근"},)
        if operation == "search"
        else None,
        unresolved_requirements=unresolved,
    )
    restored = read(raw_context(v2_context(task))).request_state.tasks[0]
    assert restored.style_focus == task.style_focus
    assert restored.style_conditions == task.style_conditions
    assert restored.unresolved_requirements == task.unresolved_requirements


@pytest.mark.parametrize("mismatch", ["owner", "version", "request", "raw", "message", "fence"])
def test_server_context_is_bound_to_g7_owner_request_version_and_exact_input(mismatch):
    req = ChatRequest(
        message="fixture",
        request_id=uuid4(),
        conversation_id=uuid4(),
        expected_conversation_version=0,
    )
    req._g7_execution = SimpleNamespace(
        owner_id="owner", conversation_id=req.conversation_id, request_id=req.request_id
    )
    proof = bind_server_context({}, req, "owner", 0, MemoryFence(epoch=0))
    principal = "user:owner"
    if mismatch == "owner":
        principal = "user:other"
    elif mismatch == "version":
        req.expected_conversation_version = 1
    elif mismatch == "request":
        req.request_id = uuid4()
    elif mismatch == "raw":
        proof.raw["memoryRevocationEpoch"] = 1
    elif mismatch == "fence":
        proof.memory_fence.versions["forged"] = 1
    else:
        req.message = "changed"
    failure("stored_contract_scope_mismatch", validate_server_context, proof, req, principal)


def test_nonfresh_v1_is_not_migrated_from_guessed_conditions():
    req = ChatRequest(
        message="fixture",
        request_id=uuid4(),
        conversation_id=uuid4(),
        expected_conversation_version=4,
    )
    failure(
        "legacy_contract_migration_not_authorized",
        bind_server_context,
        {},
        req,
        "owner",
        4,
        MemoryFence(epoch=0),
    )


@pytest.mark.parametrize("bad", ["v1_extension", "v2_unknown", "runtime", "version"])
def test_repository_context_validation_is_versioned_and_never_accepts_runtime_authority(bad):
    from app.repositories.conversation_repository import _check_context

    raw = raw_context(v2_context())
    _check_context(raw)
    _check_context({"schemaVersion": 1})
    if bad == "v1_extension":
        raw["schemaVersion"] = 1
    elif bad == "v2_unknown":
        raw["unknown"] = True
    elif bad == "runtime":
        raw["consultationParent"]["tasks"][0]["scopeSnapshot"] = {"requestBudget": {"limit": 1}}
    else:
        raw["schemaVersion"] = 3
    with pytest.raises(ValueError):
        _check_context(raw)


def prior_condition(name, value, **extra):
    return Condition(
        field=name,
        value=value,
        origin="prior_user",
        strength="required",
        source_ref="fixture-turn-1",
        source_quote="fixture clause",
        **extra,
    )


def stored_task(task_id="P1", goal="product", operation="search", conditions=(), **extra):
    requirements = extra.pop("requirements", OutputRequirements())
    reference = TaskSnapshot(
        task_id=task_id,
        capability=goal,
        operation=operation,
        conditions_known=True,
        conditions=conditions,
        requirements=requirements,
        depends_on=tuple(extra.get("depends_on", ())),
        references=tuple(extra.get("bound_references", ())),
        style_focus=extra.get("style_focus"),
        style_conditions=extra.get("style_conditions"),
        unresolved_requirements=extra.get("unresolved_requirements", ()),
    )
    return StoredTaskV2(
        task_id=task_id,
        goal=goal,
        version=7,
        status="completed",
        operation=operation,
        conditions=conditions,
        requirements=requirements,
        contract_fingerprint=task_contract_fingerprint(reference),
        **extra,
    )


def v2_context(task=None, *, results=False, selected=False, **extra):
    task = task or stored_task()
    parent = StoredParentV2(plan_id=uuid4(), version=9, tasks=[task])
    snapshots = ()
    if results:
        snapshots = (
            StoredResultSnapshot(
                snapshot_id="list-1",
                revision=2,
                display_unit="product_card",
                entities=(ProductReference(product_id="p1"), ProductReference(product_id="p2")),
                source_task_id=task.task_id,
                source_turn_id=uuid4(),
                origin_conversation_version=2,
                plan_id=parent.plan_id,
                source_task_version=6,
                task_contract_fingerprint=task.contract_fingerprint,
            ),
        )
    return StoredConversationContextV2(
        consultation_parent=parent,
        reference_results=snapshots,
        active_reference_snapshot_id="list-1" if results else None,
        product={"selectedProductId": "selected-other"} if selected else None,
        selection_revision=4 if selected else None,
        **extra,
    )


def raw_context(context):
    return context.model_dump(mode="json", by_alias=True, exclude_none=True)


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "wrong_products",
        "wrong_order",
        "missing_products",
        "invalid_guard",
        "wrong_version",
        "missing_history",
        "wrong_turn",
    ],
)
def test_guard_v2_list_requires_the_committed_display_and_valid_source(case):
    from unittest.mock import AsyncMock

    from app.services.persistent_input_guard_service import (
        _verified_product_list_size,
        _verified_v2_product_display,
    )

    context = v2_context(results=True)
    raw = raw_context(context)
    snapshot = context.reference_results[0]
    room_id, message_id, request_id = uuid4(), uuid4(), uuid4()
    room = SimpleNamespace(id=room_id, context_json=raw, conversation_version=5)
    owner = SimpleNamespace(owner_id="owner", revocation_epoch=0)
    message = SimpleNamespace(
        id=message_id,
        request_id=request_id,
        role="assistant",
        display_payload={
            "products": [{"id": "p1"}, {"id": "p2"}],
            "optionSearch": {
                "items": [
                    {
                        "productId": "p1",
                        "group": "ELIGIBLE",
                        "checks": [{"condition": "price", "verdict": "MATCH"}],
                    },
                ]
            },
        },
    )
    turn = SimpleNamespace(
        operation="chat",
        status="COMMITTED",
        guard_contract_version=0,
        result_payload=None,
        conversation_id=room_id,
        turn_id=snapshot.source_turn_id,
        committed_version=snapshot.origin_conversation_version,
        response_message_id=message_id,
    )
    if case == "wrong_products":
        message.display_payload["products"][1]["id"] = "another"
    elif case == "wrong_order":
        message.display_payload["products"].reverse()
    elif case == "missing_products":
        message.display_payload = {}
    elif case == "invalid_guard":
        turn.guard_contract_version = 4
    elif case == "wrong_version":
        turn.committed_version += 1
    elif case == "wrong_turn":
        turn.turn_id = uuid4()
    history = [] if case == "missing_history" else [SimpleNamespace(id=str(message_id))]
    repo = SimpleNamespace(get_turn=AsyncMock(return_value=turn))
    size = asyncio.run(_verified_product_list_size(repo, room, owner, raw, {}, [message], history))
    assert size == (2 if case == "valid" else 0)
    source = asyncio.run(
        _verified_v2_product_display(
            repo, room, owner, raw, {}, [message], {item.id for item in history}
        )
    )
    if case == "valid":
        assert source == (snapshot, message)
        assert source[1].display_payload["optionSearch"]["items"][0]["productId"] == "p1"
    else:
        assert source is None


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "out_of_order",
        "no_visible_items",
        "duplicate",
        "invalid_group",
        "missing",
        "display_mismatch",
        "invalid_guard",
    ],
)
def test_guard_v2_recommendation_evidence_is_filtered_and_validated(case):
    from unittest.mock import AsyncMock

    from app.services.persistent_input_guard_service import _verified_v2_recommendation_evidence
    from tests.test_unified_app_wiring import synthetic_shopping_result

    context = v2_context(results=True)
    raw = raw_context(context)
    snapshot = context.reference_results[0]
    room_id, message_id, request_id = uuid4(), uuid4(), uuid4()
    room = SimpleNamespace(id=room_id, context_json=raw, conversation_version=5)
    owner = SimpleNamespace(owner_id="owner", revocation_epoch=0)
    search = synthetic_shopping_result(reference=True).model_dump(mode="json", by_alias=True)
    item = search["items"][0]
    item["productId"] = "p1"
    item["price"]["sourceRef"] = "/api/products/p1"
    next(check for check in item["checks"] if check["condition"] == "price")["sourceRef"] = (
        "/api/products/p1"
    )
    excluded = deepcopy(item)
    excluded["optionId"] = "excluded"
    excluded["group"] = "EXCLUDED"
    excluded["checks"][0]["verdict"] = "NOT_MATCH"
    foreign = deepcopy(item)
    foreign["productId"], foreign["optionId"] = "foreign", "foreign-option"
    search["items"].extend([excluded, foreign])
    if case == "out_of_order":
        second = deepcopy(item)
        second["productId"], second["optionId"] = "p2", "option-b"
        second["price"]["sourceRef"] = "/api/products/p2"
        next(check for check in second["checks"] if check["condition"] == "price")["sourceRef"] = (
            "/api/products/p2"
        )
        search["items"].insert(0, second)
    elif case == "no_visible_items":
        search["items"] = [excluded, foreign]
    elif case == "duplicate":
        search["items"].append(deepcopy(item))
    elif case == "invalid_group":
        item["group"] = "ELIGIBLE"
    display = {"products": [{"id": "p1"}, {"id": "p2"}], "optionSearch": search}
    if case == "missing":
        display.pop("optionSearch")
    elif case == "display_mismatch":
        display["products"].reverse()
    message = SimpleNamespace(
        id=message_id, request_id=request_id, role="assistant", display_payload=display
    )
    turn = SimpleNamespace(
        operation="chat",
        status="COMMITTED",
        guard_contract_version=0,
        result_payload=None,
        conversation_id=room_id,
        turn_id=snapshot.source_turn_id,
        committed_version=snapshot.origin_conversation_version,
        response_message_id=message_id,
    )
    if case == "invalid_guard":
        turn.guard_contract_version = 4
    repo = SimpleNamespace(get_turn=AsyncMock(return_value=turn))
    evidence = asyncio.run(
        _verified_v2_recommendation_evidence(
            repo, room, owner, raw, {}, [message], {str(message_id)}
        )
    )
    if case == "out_of_order":
        assert [(row.product_id, row.option_id) for row in evidence.items] == [
            ("p1", "option-a"),
            ("p2", "option-b"),
        ]
    elif case == "valid":
        assert [(row.product_id, row.option_id, row.group) for row in evidence.items] == [
            ("p1", "option-a", "REFERENCE_ONLY")
        ]
        assert any(check.verdict == "UNKNOWN" for check in evidence.items[0].checks)
    else:
        assert evidence is None


def test_request_local_recommendation_evidence_is_bound_and_tamper_checked():
    from dataclasses import replace

    from app.services.consultation_state_contract import bind_recommendation_evidence
    from tests.test_unified_app_wiring import synthetic_shopping_result

    req = ChatRequest(
        message="왜 이 제품을 추천했어?",
        request_id=uuid4(),
        conversation_id=uuid4(),
        expected_conversation_version=0,
    )
    req._g7_execution = SimpleNamespace(
        owner_id="owner", conversation_id=req.conversation_id, request_id=req.request_id
    )
    source = bind_server_context({}, req, "owner", 0, MemoryFence(epoch=0))
    bound = bind_recommendation_evidence(source, synthetic_shopping_result(reference=True))
    validate_server_context(bound, req, "user:owner")
    assert bound.recommendation_evidence_json is not None
    assert "recommendation_evidence" not in str(req.model_dump())
    assert source.recommendation_evidence_json is None
    for forged in (
        replace(bound, recommendation_evidence_json=bound.recommendation_evidence_json + " "),
        replace(bound, recommendation_evidence_fingerprint=None),
    ):
        failure(
            "stored_contract_scope_mismatch", validate_server_context, forged, req, "user:owner"
        )


def read(raw, *, version=5, fence=None):
    return read_compatible_state(
        raw, conversation_version=version, memory_fence=fence or MemoryFence(epoch=0)
    )


def failure(code, function, *args, **kwargs):
    with pytest.raises(StateContractViolation) as caught:
        function(*args, **kwargs)
    assert caught.value.code == code


def test_v1_empty_context_is_read_without_writing_or_adding_fields_to_public_output():
    raw = {}
    result = read(raw)
    assert result.status == "complete" and result.public_context == raw == {}
    assert result.request_state.tasks == () and not result.grants_execution


def test_v1_preserves_native_parent_ids_status_display_questions_and_extra_native_metadata():
    parent = ConsultationParent(
        version=2,
        tasks=[
            ParentTask(
                task_id="look-task",
                goal="style",
                version=2,
                status="waiting_user",
                objective="fixture",
                display_result={"answer": "fixture", "budget": 20000},
                scope_snapshot={"version": 2, "fixture": "preserved"},
            )
        ],
        pending_questions=[
            {
                "taskId": "look-task",
                "goal": "style",
                "version": 2,
                "text": "Which look?",
                "inputKey": "selection",
                "needId": "look-need",
            }
        ],
    )
    raw = raw_context(StoredConversationContext(consultation_parent=parent))
    before = deepcopy(raw)
    result = read(raw)
    assert raw == before == result.public_context
    assert result.context.consultation_parent.pending_questions[0].need_id == "look-need"
    assert result.status == "partial" and result.request_state is None
    assert result.legacy_tasks[0].operation is None
    assert result.legacy_tasks[0].conditions is result.legacy_tasks[0].requirements is None


@pytest.mark.parametrize("operation", ["search", "detail", "compare"])
def test_v1_explicit_product_operation_is_retained_without_inventing_condition_provenance(
    operation,
):
    raw = raw_context(
        StoredConversationContext(
            consultation_parent=ConsultationParent(
                tasks=[
                    ParentTask(
                        task_id="P1",
                        goal="product",
                        product_operation=operation,
                        version=1,
                        product_requirement={"kind": "cream"},
                    )
                ]
            )
        )
    )
    result = read(raw)
    assert result.legacy_tasks[0].operation == operation
    assert result.legacy_tasks[0].conditions is None and result.request_state is None
    assert (
        result.public_context["consultationParent"]["tasks"][0]["productRequirement"]["kind"]
        == "cream"
    )


@pytest.mark.parametrize("goal", ["style", "skin", "knowledge", "owned_look"])
def test_v1_capability_alone_never_recovers_an_operation(goal):
    raw = raw_context(
        StoredConversationContext(
            consultation_parent=ConsultationParent(
                tasks=[ParentTask(task_id="T1", goal=goal, version=1)]
            )
        )
    )
    assert read(raw).legacy_tasks[0].operation is None


def test_reg_t02_legacy_product_and_shade_are_retained_without_option_or_revision_guessing():
    raw = {"schemaVersion": 1, "product": {"selectedProductId": "p1", "selectedShadeId": "s1"}}
    restored = read(raw)
    selected = restored.request_state.selected
    assert selected.product_id == "p1" and selected.shade_id == "s1" and selected.option_id is None
    assert restored.request_state.selection_revision is None
    assert "selection_revision_unconfirmed" in restored.issues


def test_legacy_candidate_ids_are_not_assumed_to_be_confirmed_display_order():
    raw = {"schemaVersion": 1, "product": {"historicalCandidateRefs": ["p2", "p1"]}}
    restored = read(raw)
    assert restored.request_state.result_snapshots == ()
    assert restored.public_context == raw
    assert "legacy_product_display_order_unconfirmed" in restored.issues


def test_v2_restores_explicit_contract_without_touching_native_v1_reader():
    raw = raw_context(v2_context())
    before = deepcopy(raw)
    result = read(raw)
    assert result.status == "complete" and result.request_state.tasks[0].operation == "search"
    assert result.public_context["schemaVersion"] == 1
    assert "operation" not in result.public_context["consultationParent"]["tasks"][0]
    assert "contractFingerprint" not in result.public_context["consultationParent"]["tasks"][0]
    assert raw == before and not result.grants_execution
    with pytest.raises(ValidationError):
        read_context(raw)


def test_u_s09_01_confirmed_order_is_restored_across_later_unrelated_conversation_versions():
    context = v2_context(results=True, selected=True)
    raw = raw_context(context)
    restored = read(raw, version=50)
    assert restored.status == "complete"
    ref = bind_reference(
        ResultSetReference(
            snapshot_id="list-1", revision=2, display_unit="product_card", position=2
        ),
        restored.request_state,
    )
    assert (
        ref.entity.product_id == "p2"
        and restored.request_state.selected.product_id == "selected-other"
    )
    assert raw_context(context) == raw
    assert restored.request_state.version == 9  # Parent version is not conversation version 50.


def test_reg_t05_conditions_and_explanation_withdrawal_survive_a_v2_round_trip():
    task = stored_task(
        goal="skin",
        operation="consult",
        product_requirement={"kind": "cream"},
        conditions=(
            prior_condition("product_requirement", {"kind": "cream"}),
            prior_condition("max_price_krw", 30000),
            prior_condition("skin_goals", ["dryness"]),
        ),
        requirements=OutputRequirements(include_explanation=False, include_products=True),
    )
    restored = read(raw_context(v2_context(task)))
    state = restored.request_state
    proposal = SemanticProposal(
        mode="tasks",
        plan_id=state.plan_id,
        version=state.version,
        changes=(TaskDelta(task_id="P1", operation="update", quote="fixture"),),
    )
    decision = compile_request(proposal, envelope("fixture", **state.model_dump()))
    task = decision.changes[0].task
    assert not task.requirements.include_explanation and task.requirements.include_products
    assert task.recommendation_verification == "required"
    assert task.recommendation_input.product_requirement.kind == "cream"
    assert {c.field: c.value for c in task.effective_conditions}["max_price_krw"] == 30000


@pytest.mark.parametrize(
    "mutation,issue",
    [
        ("version", "stored_task_contract_changed"),
        ("scope", "stored_result_binding_changed"),
        ("future-conversation", "stored_result_binding_changed"),
        ("future-task", "stored_result_binding_changed"),
        ("plan", "stored_result_binding_changed"),
    ],
)
def test_changed_task_or_result_binding_is_rejected(mutation, issue):
    raw = raw_context(v2_context(results=True))
    if mutation == "version":
        raw["consultationParent"]["tasks"][0]["requirements"]["include_explanation"] = False
    else:
        snapshot = raw["referenceResults"][0]
        key, value = {
            "scope": ("taskContractFingerprint", "0" * 64),
            "future-conversation": ("originConversationVersion", 6),
            "future-task": ("sourceTaskVersion", 8),
            "plan": ("planId", str(uuid4())),
        }[mutation]
        snapshot[key] = value
    result = read(raw)
    assert result.status == "blocked" and result.request_state is None and issue in result.issues


@pytest.mark.parametrize("version", [True, "1", 0, 3, -1])
def test_unknown_or_coerced_schema_versions_are_not_read_as_v1(version):
    result = read({"schemaVersion": version})
    assert result.status == "blocked" and result.issues == ("unsupported_state_version",)


def test_conflicting_schema_aliases_and_unknown_fields_are_not_silently_dropped():
    assert read({"schemaVersion": 1, "schema_version": 2}).issues == (
        "conflicting_schema_versions",
    )
    assert read({"schemaVersion": 1, "unexpected": "value"}).status == "blocked"


@pytest.mark.parametrize(
    "key", ["executionHandle", "execution_authority", "requestBudget", "principal_key"]
)
def test_runtime_authority_cannot_be_smuggled_inside_legacy_json_slots(key):
    raw = raw_context(
        StoredConversationContext(
            consultation_parent=ConsultationParent(
                tasks=[
                    ParentTask(
                        goal="product", version=1, product_context={key: "not-a-storage-capability"}
                    )
                ]
            )
        )
    )
    assert read(raw).issues == ("runtime_authority_in_stored_state",)


def test_general_v2_goal_does_not_get_relabelled_as_a_legacy_goal_for_public_projection():
    raw = raw_context(v2_context(stored_task(goal="general", operation="explain")))
    restored = read(raw)
    assert restored.request_state.tasks[0].capability == "general"
    assert "consultationParent" not in restored.public_context
    assert restored.issues == ("parent_not_representable_in_public_v1",)


@pytest.mark.parametrize("status", ["cancelled", "superseded"])
def test_inactive_v2_tasks_do_not_lose_their_control_state_and_become_executable(status):
    context = v2_context()
    context.consultation_parent.tasks[0].status = status
    result = read(raw_context(context))
    assert (
        result.request_state is None and "inactive_task_requires_explicit_control" in result.issues
    )
    assert result.public_context["consultationParent"]["tasks"][0]["status"] == status


@pytest.mark.parametrize(
    "version,epoch,active", [(1, 0, False), (1, 1, True), (2, 0, False), (2, 1, True)]
)
def test_reg_t04_memory_revocation_preserves_the_existing_conservative_fence(
    version, epoch, active
):
    memory_id = uuid4()
    raw = raw_context(
        StoredConversationContext(memory_refs=[{"memoryId": str(memory_id), "version": 2}])
    )
    if version == 2:
        raw["schemaVersion"] = 2
    before = deepcopy(raw)
    fence = MemoryFence(epoch=epoch, versions={str(memory_id): 2} if active else {})
    result = read(raw, fence=fence)
    expected = _safe_context({**raw, "schemaVersion": 1}, epoch, fence.versions)
    assert result.public_context == expected == {"schemaVersion": 1, "memoryRevocationEpoch": epoch}
    assert result.request_state is None and result.issues == ("memory_fence_changed",)
    assert raw == before


def test_reg_t04_approved_memory_origin_needs_a_matching_stored_dependency():
    memory_id = uuid4()
    task = stored_task(
        operation="recommend_profile",
        conditions=(
            Condition(
                field="skin_type",
                value="dry",
                origin="approved_memory",
                strength="preference",
                source_ref=str(memory_id),
                source_version=2,
            ),
        ),
    )
    context = v2_context(task)
    fence = MemoryFence(epoch=0, versions={str(memory_id): 2})
    assert read(raw_context(context), fence=fence).issues == ("stored_memory_dependency_missing",)
    context.memory_refs = [StoredMemoryRef(memory_id=memory_id, version=2)]
    context = StoredConversationContextV2.model_validate(raw_context(context))
    restored = read(raw_context(context), fence=fence)
    assert restored.request_state.tasks[0].conditions[0].origin == "approved_memory"
    assert not restored.grants_execution


def test_transition_and_rollback_are_data_only_and_preserve_the_exact_original():
    candidate = raw_context(v2_context())
    original = read(candidate).public_context
    plan = prepare_state_transition(
        original, candidate, conversation_version=5, memory_fence=MemoryFence(epoch=0)
    )
    assert (
        not plan.activation_performed and plan.original == original and plan.candidate == candidate
    )
    rollback = rollback_candidate(plan, current=candidate, current_version=6)
    assert rollback == original and rollback is not plan.original
    assert read_context(rollback).schema_version == 1
    assert read(candidate).context.schema_version == 2
    failure(
        "rollback_would_overwrite_newer_state",
        rollback_candidate,
        plan,
        current=candidate,
        current_version=7,
    )


def test_transition_does_not_change_existing_selection_or_hide_missing_contracts():
    candidate = raw_context(v2_context(selected=True))
    original = read(candidate).public_context
    original["product"]["selectedProductId"] = "different"
    failure(
        "transition_changes_existing_state",
        prepare_state_transition,
        original,
        candidate,
        conversation_version=5,
        memory_fence=MemoryFence(epoch=0),
    )
    unknown = deepcopy(candidate)
    del unknown["consultationParent"]["tasks"][0]["operation"]
    failure(
        "transition_state_not_validated",
        prepare_state_transition,
        original,
        unknown,
        conversation_version=5,
        memory_fence=MemoryFence(epoch=0),
    )


def test_mutated_transition_plan_cannot_be_used_as_a_rollback_source():
    candidate = raw_context(v2_context())
    plan = prepare_state_transition(
        read(candidate).public_context,
        candidate,
        conversation_version=5,
        memory_fence=MemoryFence(epoch=0),
    )
    plan.original["memoryRefs"] = [{"memoryId": str(uuid4()), "version": 1}]
    failure(
        "transition_plan_changed", rollback_candidate, plan, current=candidate, current_version=6
    )


def receipt_fixture():
    raw = {"schemaVersion": 1}
    receipt = CompletionReceipt(
        owner_id="fixture-owner",
        conversation_id=uuid4(),
        thread_id=uuid4(),
        request_id=uuid4(),
        status="COMMITTED",
        base_version=3,
        committed_version=4,
        turn_id=uuid4(),
        context_fingerprint=fingerprint(raw),
        memory_epoch=0,
    )
    return receipt, raw


def completion(receipt, raw, **kwargs):
    values = dict(
        context=raw,
        owner_id=receipt.owner_id,
        conversation_id=receipt.conversation_id,
        request_id=receipt.request_id,
        current_version=4,
        memory_fence=MemoryFence(epoch=0),
        now=100,
    )
    values.update(kwargs)
    return verify_completion_binding(receipt, **values)


@pytest.mark.parametrize("status", ["IN_PROGRESS", "INTERRUPTED", "FAILED"])
def test_redis_or_checkpoint_success_cannot_complete_an_uncommitted_g7_turn(status):
    receipt, raw = receipt_fixture()
    receipt = receipt.model_copy(update={"status": status})
    failure("turn_not_committed", completion, receipt, raw)


@pytest.mark.parametrize(
    "field,value",
    [
        ("owner_id", "other"),
        ("conversation_id", uuid4()),
        ("request_id", uuid4()),
        ("current_version", 2),
    ],
)
def test_committed_receipt_is_bound_to_owner_room_request_and_version(field, value):
    receipt, raw = receipt_fixture()
    failure("committed_receipt_mismatch", completion, receipt, raw, **{field: value})


def test_completion_does_not_compare_parent_or_session_versions_to_conversation_versions():
    receipt, raw = receipt_fixture()
    result = completion(receipt, raw, current_version=20)
    assert result.display_replay_allowed and not result.grants_execution
    assert result.session_status == "unavailable"
    changed = receipt.model_copy(update={"committed_version": 8})
    failure("committed_receipt_mismatch", completion, changed, raw, current_version=20)


def checkpoint_for(receipt):
    return CheckpointEvidence(
        checkpoint_id="checkpoint-1",
        thread_id=receipt.thread_id,
        request_id=receipt.request_id,
        execution_status="done",
    )


def test_checkpoint_needs_accepted_id_version_request_thread_and_done_status():
    receipt, raw = receipt_fixture()
    receipt = receipt.model_copy(
        update={"checkpoint_id": "checkpoint-1", "accepted_checkpoint_version": 4}
    )
    checkpoint = checkpoint_for(receipt)
    assert completion(receipt, raw, checkpoint=checkpoint).display_replay_allowed
    for field, value in (
        ("checkpoint_id", "other"),
        ("thread_id", uuid4()),
        ("request_id", uuid4()),
        ("execution_status", "running"),
    ):
        failure(
            "checkpoint_not_bound_to_committed_turn",
            completion,
            receipt,
            raw,
            checkpoint=checkpoint.model_copy(update={field: value}),
        )
    failure("checkpoint_not_bound_to_committed_turn", completion, receipt, raw)


def test_unaccepted_latest_checkpoint_is_not_used_for_replay():
    receipt, raw = receipt_fixture()
    failure("unaccepted_checkpoint", completion, receipt, raw, checkpoint=checkpoint_for(receipt))


def test_native_completed_checkpoint_rule_agrees_without_database_io():
    receipt, raw = receipt_fixture()

    class Saver:
        serde = None

        def get_tuple(self, config):
            return SimpleNamespace(
                checkpoint={
                    "channel_values": {
                        "request_id": str(receipt.request_id),
                        "execution_status": "done",
                    }
                }
            )

    writer = _FreshCheckpointWriter(Saver())
    writer.last_config = {"configurable": {"checkpoint_id": "checkpoint-1"}}
    assert asyncio.run(writer.completed_id(receipt.request_id)) == "checkpoint-1"
    receipt = receipt.model_copy(
        update={"checkpoint_id": "checkpoint-1", "accepted_checkpoint_version": 4}
    )
    assert completion(receipt, raw, checkpoint=checkpoint_for(receipt)).display_replay_allowed


def session_for(receipt):
    return ChatSessionState(
        owner="user:fixture",
        owner_kind="user",
        conversation_id=receipt.conversation_id,
        session_id=uuid4(),
        result_set_id=uuid4(),
        state_version=12,
        token_hash="0" * 64,
        context=BeautyContext(issued_at=0, filters=BeautyFilters()),
        created_at=0,
        result_created_at=0,
        expires_at=200,
        last_request_id=receipt.request_id,
        last_fingerprint="fixture",
        last_response={},
    )


def test_valid_redis_metadata_still_requires_native_token_owner_ttl_and_cas_authorization():
    receipt, raw = receipt_fixture()
    session = session_for(receipt)
    receipt = receipt.model_copy(
        update={
            "session": SessionCompletionBinding(
                session_id=session.session_id, result_set_id=session.result_set_id, state_version=12
            )
        }
    )
    result = completion(receipt, raw, session=session, session_owner="user:fixture")
    assert result.session_status == "requires_native_authorization" and not result.grants_execution
    assert "token" not in repr(result).lower()


@pytest.mark.parametrize(
    "field,value",
    [
        ("owner", "other"),
        ("owner_kind", "guest"),
        ("conversation_id", uuid4()),
        ("last_request_id", uuid4()),
        ("state_version", 13),
        ("result_set_id", uuid4()),
        ("expires_at", 100),
        ("memory_epoch", 1),
        ("memory_generation", "revoked"),
    ],
)
def test_wrong_or_expired_redis_state_is_not_promoted_from_a_committed_receipt(field, value):
    receipt, raw = receipt_fixture()
    session = session_for(receipt)
    receipt = receipt.model_copy(
        update={
            "session": SessionCompletionBinding(
                session_id=session.session_id, result_set_id=session.result_set_id, state_version=12
            )
        }
    )
    result = completion(
        receipt,
        raw,
        session=session.model_copy(update={field: value}),
        session_owner="user:fixture",
    )
    assert result.session_status == "unavailable" and result.display_replay_allowed
    assert not result.grants_execution


def test_changed_memory_fence_or_context_digest_blocks_completion_replay():
    receipt, raw = receipt_fixture()
    failure(
        "completion_memory_fence_changed",
        completion,
        receipt,
        raw,
        memory_fence=MemoryFence(epoch=1),
    )
    failure("committed_receipt_mismatch", completion, receipt, {"schemaVersion": 1, "product": {}})


def test_native_display_restore_does_not_mint_a_redis_capability():
    receipt, raw = receipt_fixture()
    response = ChatResponse(answer="fixture", products=[])
    payload = display_payload(response)
    replay = restore_response(response.answer, payload)
    assert completion(receipt, raw).display_replay_allowed
    assert replay.chat_context is None
    assert "sessionToken" not in replay.model_dump_json()


def test_receipt_cannot_hide_revoked_dependencies_retained_in_the_saved_context():
    receipt, raw = receipt_fixture()
    raw["memoryRefs"] = [{"memoryId": str(uuid4()), "version": 2}]
    receipt = receipt.model_copy(update={"context_fingerprint": fingerprint(raw)})
    assert receipt.memory_refs == ()
    failure("completion_memory_fence_changed", completion, receipt, raw)


def test_matching_receipt_digest_does_not_make_an_unknown_state_schema_restorable():
    receipt, raw = receipt_fixture()
    raw["schemaVersion"] = 99
    receipt = receipt.model_copy(update={"context_fingerprint": fingerprint(raw)})
    failure("completion_context_not_restorable", completion, receipt, raw)


def test_legacy_empty_parent_identity_is_preserved_for_future_plan_version_checks():
    parent = ConsultationParent(version=12)
    restored = read(raw_context(StoredConversationContext(consultation_parent=parent)))
    assert (restored.request_state.plan_id, restored.request_state.version) == (parent.plan_id, 12)


def test_color_memory_need_survives_internal_task_storage_without_inventing_a_value():
    from app.schemas.consultation_request import MemoryNeed

    saved = stored_task(memory_needs=(MemoryNeed(key="makeup.color", area="lip"),))
    restored = StoredTaskV2.model_validate_json(saved.model_dump_json())
    assert restored.memory_needs[0].key == "makeup.color"
    assert restored.memory_needs[0].area == "lip"
    assert "family" not in restored.memory_needs[0].model_dump()
    assert restored.conditions == ()
