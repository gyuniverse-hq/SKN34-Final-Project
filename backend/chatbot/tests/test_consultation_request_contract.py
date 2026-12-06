"""I-01A structured fixtures, NOT natural-language/model/service quality evaluation."""

from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.schemas.chat import ChatRequest
from app.schemas.consultation_parent import (
    ConsultationChange,
    ConsultationIntent,
    ConsultationParent,
    ParentTask,
)
from app.schemas.consultation_request import (
    CanonicalRequestState,
    Condition,
    ConditionDelta,
    MemoryNeed,
    OutputRequirements,
    ProductReference,
    QuestionTarget,
    RequestEnvelope,
    RequirementDelta,
    ResultSetReference,
    ResultSnapshot,
    SelectedReference,
    SemanticProposal,
    TaskDelta,
    TaskProposal,
    TaskSnapshot,
    ValidatedRequestDecision,
)
from app.schemas.supervisor import ScreenContext
from app.services.consultation_intent_service import validate_intent
from app.services.consultation_request_contract import (
    ContractViolation,
    bind_reference,
    compile_request,
)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Request contract compilation must not perform network I/O")

    monkeypatch.setattr("socket.socket.connect", forbidden)


def envelope(message="fixture", **state):
    return RequestEnvelope(
        ChatRequest(message=message, request_id=uuid4()), CanonicalRequestState(**state)
    )


def test_device_report_requires_an_exact_current_user_quote():
    request = "나 리포트에 건성으로 나온 거 조회 가능해?"
    proposal = SemanticProposal.model_validate(
        {
            "mode": "direct",
            "answer": "확인할게요.",
            "device_report": {"kind": "skin_type", "quote": "리포트에 건성으로 나온 거"},
        }
    )
    assert compile_request(proposal, envelope(request)).device_report == "skin_type"
    changed = proposal.model_copy(
        update={"device_report": proposal.device_report.model_copy(update={"quote": "없는 요청"})}
    )
    with pytest.raises(ContractViolation):
        compile_request(changed, envelope(request))
    with pytest.raises(ValidationError):
        SemanticProposal.model_validate(
            {
                "mode": "tasks",
                "device_report": {"kind": "skin_type", "quote": "리포트"},
            }
        )


def test_recommendation_reason_requires_current_user_quote_and_direct_mode():
    request = "왜 이 제품들 추천 된거야?"
    proposal = SemanticProposal.model_validate(
        {
            "mode": "direct",
            "answer": "추측한 이유",
            "recommendation_reason": {"quote": "왜 이 제품들 추천 된거야"},
        }
    )
    assert compile_request(proposal, envelope(request)).recommendation_reason is True
    changed = proposal.model_copy(
        update={
            "recommendation_reason": proposal.recommendation_reason.model_copy(
                update={"quote": "다른 요청"}
            )
        }
    )
    with pytest.raises(ContractViolation):
        compile_request(changed, envelope(request))
    with pytest.raises(ValidationError):
        SemanticProposal.model_validate(
            {
                "mode": "direct",
                "answer": "안내",
                "device_report": {"kind": "skin_type", "quote": "리포트"},
                "recommendation_reason": {"quote": "추천 이유"},
            }
        )


@pytest.mark.parametrize("fault", [None, "duplicate", "foreign", "quote"])
def test_owned_declarations_are_bound_typed_transient_commands(fault):
    from app.schemas.consultation_request import OwnedZoneChange

    env = envelope(selected=ScreenContext(style_id="fixture-look"), selection_revision=1)
    change = OwnedZoneChange(zone="blush", status="missing", quote="fixture")
    task = TaskProposal(
        task_id="owned",
        capability="owned_look",
        operation="recommend_missing",
        source_quotes=("fixture",),
        references=(SelectedReference(target="look", revision=1),),
        memory_needs=(MemoryNeed(key="inventory.product"),),
        owned_changes=(change,),
    )
    if fault == "duplicate":
        task = task.model_copy(update={"owned_changes": (change, change)})
    elif fault == "foreign":
        task = task.model_copy(update={"capability": "style", "operation": "guide"})
    elif fault == "quote":
        task = task.model_copy(
            update={"owned_changes": (change.model_copy(update={"quote": "absent quote"}),)}
        )
    proposal = SemanticProposal(mode="tasks", new_tasks=(task,))
    if fault:
        with pytest.raises(ContractViolation):
            compile_request(proposal, env)
    else:
        validated = compile_request(proposal, env).new_tasks[0]
        assert validated.owned_changes == (change,)
        assert validated.memory_needs[0].key == "inventory.product"
        # Persistent task snapshots do not replay one-turn declarations.
        assert "owned_changes" not in TaskSnapshot.model_fields


@pytest.mark.parametrize(
    "payload",
    [
        {"action": "set"},
        {"action": "clear", "status": "missing"},
        {"status": "unknown"},
        {"zone": "invalid", "status": "present"},
    ],
)
def test_owned_declaration_rejects_ambiguous_combinations(payload):
    from app.schemas.consultation_request import OwnedZoneChange

    with pytest.raises(ValidationError):
        OwnedZoneChange.model_validate({"zone": "blush", "quote": "fixture", **payload})


def pending_selection_fixture(message="Catalog Shade"):
    from app.schemas.consultation_parent import QuestionChange
    from app.schemas.consultation_request import BoundReference

    state = CanonicalRequestState(
        plan_id=uuid4(),
        version=3,
        selection_revision=1,
        selected=ScreenContext(product_id="a"),
        tasks=(
            TaskSnapshot(
                task_id="P",
                capability="product",
                operation="ingredient_check",
                conditions_known=True,
                conditions=(
                    Condition(
                        field="ingredient_conditions",
                        value=[{"ingredient_name": "향료", "operator": "includes"}],
                        origin="prior_user",
                        strength="required",
                        source_ref="first",
                        source_quote="향료",
                    ),
                ),
                references=(
                    BoundReference(
                        selector="selected", revision=1, entity=ProductReference(product_id="a")
                    ),
                ),
            ),
        ),
        pending_questions=(QuestionTarget(task_id="P", input_key="selection", parent_version=3),),
    )
    env = RequestEnvelope(ChatRequest(message=message, request_id=uuid4(), locale="ko"), state)
    proposal = SemanticProposal(
        mode="tasks",
        plan_id=state.plan_id,
        version=3,
        question_changes=(
            QuestionChange(task_id="P", input_key="selection", operation="answer", quote=message),
        ),
    )
    return env, proposal


def alternate_selection_fixture(mode="other", message="other shade"):
    from app.schemas.consultation_request import BoundReference, SelectionChange

    env, _ = pending_selection_fixture(message)
    old = env.state.tasks[0]
    previous = old.model_copy(
        update={
            "references": (
                BoundReference(
                    selector="selected",
                    revision=1,
                    entity=ProductReference(product_id="a", shade_id="real-shade"),
                ),
            )
        }
    )
    env = RequestEnvelope(
        env.request,
        env.state.model_copy(
            update={
                "tasks": (previous,),
                "pending_questions": (),
                "selected": ScreenContext(product_id="a", shade_id="real-shade"),
            }
        ),
    )
    proposal = SemanticProposal(
        mode="tasks",
        plan_id=env.state.plan_id,
        version=env.state.version,
        changes=(
            TaskDelta(
                task_id="P",
                operation="update",
                quote=message,
                selection_change=SelectionChange(
                    mode=mode,
                    selection_revision=1,
                    quote=message,
                ),
            ),
        ),
    )
    return env, proposal


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "plan",
        "selection",
        "product",
        "quote",
        "mixed",
        "same_operation",
        "other_operation",
    ],
)
def test_alternate_choice_requires_server_resolution_and_preserves_fact_conditions(fault):
    from app.services.consultation_request_contract import (
        bind_selection_change,
        prepare_selection_change,
    )

    env, proposal = alternate_selection_fixture()
    delta = proposal.changes[0]
    if fault == "plan":
        proposal = proposal.model_copy(update={"version": 2})
    elif fault == "selection":
        choice = delta.selection_change.model_copy(update={"selection_revision": 2})
        proposal = proposal.model_copy(
            update={"changes": (delta.model_copy(update={"selection_change": choice}),)}
        )
    elif fault == "product":
        env = RequestEnvelope(
            env.request,
            env.state.model_copy(
                update={
                    "selected": ScreenContext(product_id="other", shade_id="real-shade"),
                }
            ),
        )
    elif fault == "quote":
        choice = delta.selection_change.model_copy(update={"quote": "invented"})
        proposal = proposal.model_copy(
            update={"changes": (delta.model_copy(update={"selection_change": choice}),)}
        )
    elif fault == "mixed":
        proposal = proposal.model_copy(
            update={
                "changes": (
                    delta.model_copy(
                        update={
                            "condition_changes": (
                                ConditionDelta(
                                    field="max_price_krw",
                                    action="set",
                                    value=10000,
                                    quote=env.request.message,
                                ),
                            ),
                        }
                    ),
                )
            }
        )
    elif fault in {"same_operation", "other_operation"}:
        proposal = proposal.model_copy(
            update={
                "changes": (
                    delta.model_copy(
                        update={
                            "read_operation": "ingredient_check"
                            if fault == "same_operation"
                            else "detail",
                        }
                    ),
                )
            }
        )
    with pytest.raises(ContractViolation):
        compile_request(proposal, env)
    before = env.state.model_dump_json()
    if fault and fault != "same_operation":
        with pytest.raises(ContractViolation):
            prepare_selection_change(proposal, env)
    else:
        clean, task, choice = prepare_selection_change(proposal, env)
        assert choice.mode == "other" and task.conditions == env.state.tasks[0].conditions
        updated, resolved = bind_selection_change(
            clean,
            env,
            ScreenContext(product_id="a", shade_id="actual-alternative"),
        )
        compiled = compile_request(updated, resolved).changes[0].task
        assert compiled.references[0].entity.shade_id == "actual-alternative"
        assert compiled.conditions == task.conditions
    assert env.state.model_dump_json() == before


@pytest.mark.parametrize("fault", [None, "product", "current_selection", "version", "quote"])
def test_pending_selection_answer_retains_original_condition_and_rejects_stale_scope(fault):
    from app.services.consultation_request_contract import resolve_selection_answer

    env, proposal = pending_selection_fixture()
    selection = ScreenContext(product_id="a", shade_id="real-shade")
    if fault == "product":
        selection.product_id = "other"
    elif fault == "current_selection":
        env = RequestEnvelope(
            env.request,
            env.state.model_copy(update={"selected": ScreenContext(product_id="other")}),
        )
    elif fault == "version":
        proposal = proposal.model_copy(update={"version": 2})
    elif fault == "quote":
        proposal = proposal.model_copy(
            update={
                "question_changes": (
                    proposal.question_changes[0].model_copy(update={"quote": "not in request"}),
                )
            }
        )
    before = env.state.model_dump_json()
    if fault:
        with pytest.raises(ContractViolation):
            resolve_selection_answer(proposal, env, proposal.question_changes[0], selection)
    else:
        updated, resolved = resolve_selection_answer(
            proposal,
            env,
            proposal.question_changes[0],
            selection,
        )
        task = compile_request(updated, resolved).changes[0].task
        assert task.conditions == env.state.tasks[0].conditions
        assert task.references[0].entity.shade_id == "real-shade"
        assert resolved.state.selection_revision == 2
    assert env.state.model_dump_json() == before


def proposed(capability="product", operation="search", **kwargs):
    return TaskProposal(
        task_id="P1",
        capability=capability,
        operation=operation,
        source_quotes=kwargs.pop("source_quotes", ("fixture",)),
        **kwargs,
    )


def new_task(task=None, env=None):
    return compile_request(
        SemanticProposal(mode="tasks", new_tasks=(task or proposed(),)), env or envelope()
    ).new_tasks[0]


def condition(field, value, **kwargs):
    return Condition(
        field=field,
        value=value,
        origin="prior_user",
        strength="required",
        source_ref="turn-1",
        source_quote="original clause",
        **kwargs,
    )


def existing_task(**kwargs):
    return TaskSnapshot(
        task_id="P1",
        capability="skin",
        operation="consult",
        conditions_known=True,
        conditions=(
            condition("product_requirement", {"kind": "cream"}),
            condition("max_price_krw", 20000),
            condition("skin_goals", ["dryness"]),
        ),
        **kwargs,
    )


def update(task=None, changes=None, message="fixture", **state):
    env = envelope(message, plan_id=uuid4(), version=3, tasks=(task or existing_task(),), **state)
    proposal = SemanticProposal(
        mode="tasks",
        plan_id=env.state.plan_id,
        version=3,
        changes=changes or (TaskDelta(task_id="P1", operation="update", quote=message),),
    )
    return compile_request(proposal, env), env, proposal


def rejected(code, function, *args, **kwargs):
    with pytest.raises(ContractViolation) as caught:
        function(*args, **kwargs)
    assert caught.value.code == code


def test_reg_t02_selected_product_ingredient_contract_preserves_shade_not_option():
    env = envelope(
        "fixture",
        selected=ScreenContext(product_id="oy-a000000148167", shade_id="a000000148167-009"),
        selection_revision=4,
    )
    task = new_task(
        proposed(
            operation="ingredient_check",
            references=(SelectedReference(target="product", revision=4),),
        ),
        env,
    )
    assert task.capability == "product" and task.operation == "ingredient_check"
    assert task.references[0].entity == ProductReference(
        product_id="oy-a000000148167", shade_id="a000000148167-009"
    )
    assert task.references[0].entity.option_id is None
    assert not task.conditions and not task.memory_needs


def test_reg_t04_memory_category_and_pending_recommendation_input_only():
    task = new_task(proposed(operation="recommend_profile", memory_needs=(MemoryNeed(),)))
    profile = task.recommendation_input
    assert profile.goals == () and profile.skin_type is None and profile.skin_type_source is None
    assert profile.pending_memory == MemoryNeed(key="skin.type", purpose="recommendation_input")
    assert task.conditions == ()  # No invented dryness concern or claimed memory use.
    assert task.recommendation_verification == "required"
    assert task.knowledge_for_recommendation == "as_needed"
    assert (
        "memory_id" not in task.model_dump_json()
        and "execution_handle" not in task.model_dump_json()
    )


def test_reg_t05_explanation_withdrawal_keeps_recommendation_knowledge_and_other_conditions():
    message = "예산은 3만원으로 바꾸고 원인 설명은 빼줘"
    change = TaskDelta(
        task_id="P1",
        operation="update",
        quote=message,
        condition_changes=(
            ConditionDelta(field="max_price_krw", action="set", value=30000, quote="예산은 3만원"),
        ),
        requirement_changes=(
            RequirementDelta(field="include_explanation", value=False, quote="원인 설명은 빼줘"),
        ),
    )
    result, env, proposal = update(changes=(change,), message=message)
    assert (result.request_id, result.plan_id, result.version) == (
        env.request.request_id,
        env.state.plan_id,
        env.state.version,
    )
    normalized = result.changes[0]
    task = normalized.task
    assert normalized.lifecycle.operation == "update" and len(result.changes) == 1
    assert task.requirements == OutputRequirements(include_explanation=False, include_products=True)
    assert task.recommendation_verification == "required"
    assert task.knowledge_for_recommendation == "as_needed"
    assert task.recommendation_input.goals == ("dryness",)
    assert task.recommendation_input.product_requirement.kind == "cream"
    fields = {c.field: c for c in task.conditions}
    assert fields["max_price_krw"].value == 30000
    assert fields["max_price_krw"].origin == "current_user"
    assert fields["product_requirement"].origin == "prior_user"
    assert all(c.strength == "required" for c in task.conditions)
    # Existing strict parent validator accepts ONE lifecycle update; it is not weakened.
    parent = ConsultationParent(
        plan_id=env.state.plan_id,
        version=3,
        tasks=[ParentTask(task_id="P1", goal="skin", version=3)],
    )
    req = env.request.model_copy(deep=True)
    req._consultation_parent = parent
    intent = ConsultationIntent(
        plan_id=parent.plan_id, version=3, action="continue", changes=[normalized.lifecycle]
    )
    assert validate_intent(intent, req).changes[0].operation == "update"
    assert env.state.tasks[0].requirements.include_explanation
    assert proposal.changes[0].condition_changes[0].value == 30000


def ordered_env(**kwargs):
    return envelope(
        selected=ScreenContext(product_id="selected-other"),
        selection_revision=8,
        result_snapshots=(
            ResultSnapshot(
                snapshot_id="results-1",
                revision=2,
                display_unit="product_card",
                source_task_id="search-1",
                entities=(ProductReference(product_id="p1"), ProductReference(product_id="p2")),
            ),
        ),
        **kwargs,
    )


def test_u_s09_01_ordered_result_reference_is_not_current_selection_or_task_position():
    env = ordered_env()
    task = new_task(
        proposed(
            operation="price",
            references=(
                ResultSetReference(
                    snapshot_id="results-1", revision=2, display_unit="product_card", position=2
                ),
            ),
        ),
        env,
    )
    ref = task.references[0]
    assert ref.entity.product_id == "p2" and ref.selector == "result_set" and ref.position == 2
    assert env.state.selected.product_id == "selected-other"
    assert (
        len(env.state.result_snapshots[0].entities) == 2
    )  # No replacing search order with detail.


@pytest.mark.parametrize(
    "operation,needs_look", [("search", False), ("guide", True), ("registered_products", True)]
)
def test_style_search_guide_and_registered_products_stay_distinct(operation, needs_look):
    env = envelope(selected=ScreenContext(look_id="look-1"), selection_revision=1)
    refs = (SelectedReference(target="look", revision=1),) if needs_look else ()
    task = new_task(proposed("style", operation, references=refs), env)
    assert task.operation == operation and bool(task.references) == needs_look


@pytest.mark.parametrize(
    "mode,answer,work",
    [
        ("direct", "answer", True),
        ("direct", None, False),
        ("tasks", "answer", True),
        ("tasks", None, False),
    ],
)
def test_direct_response_and_work_are_exclusive(mode, answer, work):
    with pytest.raises(ValidationError):
        SemanticProposal(mode=mode, answer=answer, new_tasks=(proposed(),) if work else ())


def test_validated_response_cannot_also_execute_and_forged_proposal_is_revalidated():
    direct = SemanticProposal(mode="direct", answer="ordinary explanation")
    assert compile_request(direct, envelope()).answer == "ordinary explanation"
    forged = direct.model_copy(update={"new_tasks": (proposed(),)})
    with pytest.raises(ValidationError):
        compile_request(forged, envelope())
    with pytest.raises(ValidationError):
        ValidatedRequestDecision(mode="tasks", answer="answer")


@pytest.mark.parametrize(
    "capability,operation",
    [
        ("knowledge", "search"),
        ("general", "ingredient_check"),
        ("general", "guide"),
        ("product", "registered_products"),
        ("style", "detail"),
    ],
)
def test_cross_capability_operations_rejected(capability, operation):
    rejected("unsupported_capability_operation", new_task, proposed(capability, operation))


@pytest.mark.parametrize(
    "field,value",
    [("operation", "ar_command"), ("operation", "memory_write"), ("capability", "unknown")],
)
def test_no_write_or_unknown_capability_in_proposal(field, value):
    data = proposed().model_dump()
    data[field] = value
    with pytest.raises(ValidationError):
        TaskProposal.model_validate(data)


@pytest.mark.parametrize(
    "payload",
    [{"owner": "other"}, {"memory_id": "guessed"}, {"execution_handle": "token"}, {"budget": 100}],
)
def test_model_cannot_supply_authority_memory_identity_or_budget(payload):
    with pytest.raises(ValidationError):
        SemanticProposal(mode="direct", answer="answer", **payload)
    with pytest.raises(ValidationError):
        MemoryNeed(**payload)


def test_source_quotes_are_actual_contiguous_substrings():
    rejected("ungrounded_quote", new_task, proposed(source_quotes=("joined false quote",)))


def test_structured_contract_does_not_depend_on_natural_language_keyword_recognition():
    task = TaskProposal(
        task_id="P1",
        capability="product",
        operation="recommend_profile",
        source_quotes=("opaque-meaning-fixture",),
        memory_needs=(MemoryNeed(),),
    )
    assert new_task(task, envelope("opaque-meaning-fixture")).operation == "recommend_profile"


@pytest.mark.parametrize(
    "field,value",
    [
        ("max_price_krw", True),
        ("max_price_krw", "30000"),
        ("max_price_krw", -1),
        ("max_price_krw", 100000001),
        ("texture", "glossy"),
        ("category", "bad"),
        ("product_type", "cream"),
        ("fragrance_free", "yes"),
        ("product_requirement", {"kind": "foundation"}),
        ("product_requirement", {"kind": "cream", "name_term": "essence"}),
        ("ingredient_conditions", [{"ingredient_name": "x", "operator": "excludes"}] * 7),
        ("skin_goals", ["dryness", "dryness"]),
    ],
)
def test_existing_native_field_limits_and_taxonomies_preserved(field, value):
    with pytest.raises(ValidationError):
        ConditionDelta(field=field, action="set", value=value, quote="fixture")


def test_narrow_product_name_term_requires_literal_evidence_not_broader_serum():
    task = proposed(
        conditions=(
            ConditionDelta(
                field="product_requirement",
                action="set",
                value={"name_term": "에센스"},
                quote="에센스 fixture",
            ),
        )
    )
    result = new_task(task, envelope("에센스 fixture"))
    assert result.effective_conditions[0].value == {"name_term": "에센스"}
    invalid = task.model_copy(
        update={
            "conditions": (
                ConditionDelta(
                    field="product_requirement",
                    action="set",
                    value={"name_term": "에센스"},
                    quote="fixture",
                ),
            )
        }
    )
    rejected("product_requirement_needs_input", new_task, invalid)


def test_conflicting_field_deltas_and_duplicate_task_changes_are_not_collapsed():
    deltas = tuple(
        ConditionDelta(field="max_price_krw", action="set", value=v, quote="fixture")
        for v in (30000, 40000)
    )
    change = TaskDelta(task_id="P1", operation="update", quote="fixture", condition_changes=deltas)
    rejected("conflicting_field_changes", update, changes=(change,))
    change = TaskDelta(task_id="P1", operation="update", quote="fixture")
    rejected("conflicting_task_changes", update, changes=(change, change))


def test_existing_parent_duplicate_change_rejection_is_unchanged():
    req = ChatRequest(message="fixture")
    req._consultation_parent = ConsultationParent(tasks=[ParentTask(goal="product", version=1)])
    intent = ConsultationIntent(
        plan_id=req._consultation_parent.plan_id,
        version=1,
        action="continue",
        changes=[ConsultationChange(task_id="product", operation="update", quote="fixture")] * 2,
    )
    with pytest.raises(ValueError, match="Conflicting task changes"):
        validate_intent(intent, req)


def test_required_condition_cannot_be_downgraded_by_model_preference():
    change = TaskDelta(
        task_id="P1",
        operation="update",
        quote="fixture",
        condition_changes=(
            ConditionDelta(
                field="max_price_krw",
                action="set",
                value=30000,
                strength="preference",
                quote="fixture",
            ),
        ),
    )
    rejected("required_condition_downgrade", update, changes=(change,))


def test_clear_is_explicit_and_does_not_drop_other_fields_or_whole_task():
    change = TaskDelta(
        task_id="P1",
        operation="update",
        quote="fixture",
        condition_changes=(ConditionDelta(field="max_price_krw", action="clear", quote="fixture"),),
    )
    result, _, _ = update(changes=(change,))
    fields = {c.field for c in result.changes[0].task.conditions}
    assert fields == {"product_requirement", "skin_goals"}
    assert result.changes[0].lifecycle.operation == "update"


@pytest.mark.parametrize("action", ["keep", "clear", "unknown"])
def test_no_silent_invention_when_condition_is_missing_or_unknown(action):
    change = TaskDelta(
        task_id="P1",
        operation="update",
        quote="fixture",
        condition_changes=(ConditionDelta(field="texture", action=action, quote="fixture"),),
    )
    rejected(
        "condition_needs_input" if action == "unknown" else "condition_missing",
        update,
        changes=(change,),
    )


@pytest.mark.parametrize("action", ["withdraw", "preserve"])
def test_task_lifecycle_cannot_also_modify_inner_requirements(action):
    change = TaskDelta(
        task_id="P1",
        operation=action,
        quote="fixture",
        requirement_changes=(
            RequirementDelta(field="include_explanation", value=False, quote="fixture"),
        ),
    )
    rejected("lifecycle_field_conflict", update, changes=(change,))


def test_task_withdrawal_is_separate_from_explanation_delta():
    result, _, _ = update(changes=(TaskDelta(task_id="P1", operation="withdraw", quote="fixture"),))
    assert result.changes[0].task is None
    assert result.changes[0].lifecycle.operation == "withdraw"


def test_user_memory_knowledge_precedence_keeps_provenance_without_promoting_advice():
    memory = Condition(
        field="skin_type",
        value="oily",
        origin="approved_memory",
        strength="preference",
        source_ref="approved-fixture",
        source_version=2,
    )
    advisory = Condition(
        field="max_price_krw",
        value=50000,
        origin="knowledge_proposal",
        strength="advisory",
        source_ref="evidence-fixture",
        source_version=1,
    )
    task = TaskSnapshot(
        task_id="P1",
        capability="product",
        operation="recommend_profile",
        conditions_known=True,
        conditions=(
            memory,
            advisory,
            condition("max_price_krw", 20000),
            condition("skin_type", "dry"),
        ),
    )
    result, _, _ = update(task)
    task = result.changes[0].task
    assert len(task.conditions) == 4
    assert {c.field: c.value for c in task.effective_conditions} == {
        "skin_type": "dry",
        "max_price_krw": 20000,
    }
    assert task.recommendation_input.skin_type_source == "user"
    assert task.recommendation_input.goals == ()
    assert (
        next(c for c in task.conditions if c.origin == "knowledge_proposal").strength == "advisory"
    )


@pytest.mark.parametrize(
    "origin,strength", [("knowledge_proposal", "required"), ("approved_memory", "required")]
)
def test_non_user_sources_cannot_become_user_required(origin, strength):
    with pytest.raises(ValidationError):
        Condition(
            field="skin_type",
            value="dry",
            origin=origin,
            strength=strength,
            source_ref="fixture",
            source_version=1,
        )


@pytest.mark.parametrize(
    "ingredients",
    [
        [
            {"ingredient_name": "fragrance", "operator": "includes"},
            {"ingredient_name": "Parfum", "operator": "excludes"},
        ],
        [
            {"ingredient_name": "A B", "operator": "includes"},
            {"ingredient_name": "ＡＢ", "operator": "excludes"},
        ],
    ],
)
def test_existing_ingredient_normalization_cannot_hide_conflicts(ingredients):
    task = proposed(
        conditions=(
            ConditionDelta(
                field="ingredient_conditions", action="set", value=ingredients, quote="fixture"
            ),
        )
    )
    rejected("conflicting_ingredient_conditions", new_task, task)


def test_fragrance_free_and_explicit_fragrance_include_conflict():
    task = proposed(
        conditions=(
            ConditionDelta(field="fragrance_free", action="set", value=True, quote="fixture"),
            ConditionDelta(
                field="ingredient_conditions",
                action="set",
                quote="fixture",
                value=[{"ingredient_name": "parfum", "operator": "includes"}],
            ),
        )
    )
    rejected("conflicting_ingredient_conditions", new_task, task)


def test_duplicate_canonical_user_conditions_are_rejected_not_resolved_arbitrarily():
    task = TaskSnapshot(
        task_id="P1",
        capability="product",
        operation="search",
        conditions_known=True,
        conditions=(condition("max_price_krw", 20000), condition("max_price_krw", 30000)),
    )
    rejected("conflicting_conditions", update, task)


@pytest.mark.parametrize(
    "field,value,code",
    [
        ("revision", 9, "result_order_missing_or_stale"),
        ("position", 3, "result_order_missing_or_stale"),
        ("display_unit", "task_result", "result_order_missing_or_stale"),
        ("snapshot_id", "legacy-unordered-ids", "result_order_missing_or_stale"),
    ],
)
def test_unconfirmed_or_wrong_result_order_is_not_inferred(field, value, code):
    data = dict(snapshot_id="results-1", revision=2, display_unit="product_card", position=2)
    data[field] = value
    rejected(code, bind_reference, ResultSetReference(**data), ordered_env().state)


def test_legacy_selection_and_client_candidates_do_not_establish_display_order():
    rejected(
        "result_order_missing_or_stale",
        bind_reference,
        ResultSetReference(
            snapshot_id="missing", revision=1, display_unit="product_card", position=1
        ),
        envelope(selected=ScreenContext(product_id="legacy-selected"), selection_revision=1).state,
    )


def test_inactive_snapshot_and_stale_selection_are_rejected():
    state = ordered_env().state
    inactive = state.result_snapshots[0].model_copy(update={"active": False})
    rejected(
        "result_order_missing_or_stale",
        bind_reference,
        ResultSetReference(
            snapshot_id="results-1", revision=2, display_unit="product_card", position=1
        ),
        state.model_copy(update={"result_snapshots": (inactive,)}),
    )
    rejected(
        "selection_missing_or_stale",
        bind_reference,
        SelectedReference(target="product", revision=1),
        state,
    )


def test_option_display_requires_option_id_and_does_not_substitute_shade():
    with pytest.raises(ValidationError):
        ResultSnapshot(
            snapshot_id="x",
            revision=1,
            display_unit="option_row",
            source_task_id="P1",
            entities=(ProductReference(product_id="p", shade_id="shade"),),
        )


def test_unknown_legacy_operation_and_conditions_require_explicit_recovery():
    rejected(
        "legacy_operation_unknown",
        update,
        TaskSnapshot(task_id="P1", capability="product", operation=None),
    )
    rejected(
        "legacy_conditions_unknown",
        update,
        TaskSnapshot(
            task_id="P1", capability="product", operation="search", conditions_known=False
        ),
    )


def test_stale_plan_and_legacy_operation_projection_conflicts_are_rejected():
    _, env, proposal = update()
    rejected("stale_plan", compile_request, proposal.model_copy(update={"version": 2}), env)
    rejected(
        "legacy_operation_conflict",
        update,
        TaskSnapshot(task_id="P1", capability="product", operation="search"),
        changes=(
            TaskDelta(
                task_id="P1",
                operation="update",
                quote="fixture",
                read_operation="ingredient_check",
                product_operation="detail",
            ),
        ),
    )


def test_question_answer_is_bound_to_exact_pending_need_and_parent_revision():
    question = QuestionTarget(
        task_id="P1", input_key="selection", need_id="shade-1", parent_version=3
    )
    env = envelope(
        plan_id=uuid4(), version=3, tasks=(existing_task(),), pending_questions=(question,)
    )
    data = dict(
        task_id="P1", input_key="selection", need_id="shade-1", operation="answer", quote="fixture"
    )
    proposal = SemanticProposal(
        mode="tasks", plan_id=env.state.plan_id, version=3, question_changes=(data,)
    )
    result = compile_request(proposal, env)
    assert result.question_changes[0].need_id == "shade-1"
    data["need_id"] = "wrong"
    rejected(
        "invalid_question_target",
        compile_request,
        SemanticProposal(
            mode="tasks", plan_id=env.state.plan_id, version=3, question_changes=(data,)
        ),
        env,
    )
    with pytest.raises(ValidationError):
        CanonicalRequestState(
            plan_id=env.state.plan_id,
            version=4,
            tasks=env.state.tasks,
            pending_questions=(question,),
        )


@pytest.mark.parametrize(
    "depends,code",
    [(("missing",), "dependency_missing_or_withdrawn"), (("P1",), "dependency_cycle")],
)
def test_dependencies_must_be_known_and_acyclic(depends, code):
    rejected(code, new_task, proposed(depends_on=depends))


def test_atomic_request_does_not_mutate_state_on_second_task_failure():
    env = envelope(plan_id=uuid4(), version=3, tasks=(existing_task(),))
    before = env.state.model_dump_json()
    change = TaskDelta(
        task_id="P1",
        operation="update",
        quote="fixture",
        condition_changes=(
            ConditionDelta(field="max_price_krw", action="set", value=30000, quote="fixture"),
        ),
    )
    proposal = SemanticProposal(
        mode="tasks",
        plan_id=env.state.plan_id,
        version=3,
        changes=(change, TaskDelta(task_id="missing", operation="withdraw", quote="fixture")),
    )
    rejected("task_missing", compile_request, proposal, env)
    assert env.state.model_dump_json() == before


def test_clear_does_not_reintroduce_advisory_budget_and_explicit_set_can_restore_it():
    advice = Condition(
        field="max_price_krw",
        value=50000,
        origin="knowledge_proposal",
        strength="advisory",
        source_ref="evidence-1",
        source_version=1,
    )
    task = TaskSnapshot(
        task_id="P1",
        capability="product",
        operation="search",
        conditions_known=True,
        conditions=(condition("max_price_krw", 20000), advice),
    )
    clear = TaskDelta(
        task_id="P1",
        operation="update",
        quote="fixture",
        condition_changes=(ConditionDelta(field="max_price_krw", action="clear", quote="fixture"),),
    )
    result, _, _ = update(task, changes=(clear,))
    cleared = result.changes[0].task
    assert cleared.effective_conditions == ()
    assert cleared.conditions == (advice,)  # Evidence survives without becoming an input filter.
    assert cleared.cleared_condition_fields == ("max_price_krw",)
    restored = TaskSnapshot.model_validate(
        cleared.model_dump(
            exclude={
                "source_quotes",
                "effective_conditions",
                "knowledge_for_recommendation",
                "recommendation_verification",
                "recommendation_input",
            }
        )
    )
    change = clear.model_copy(
        update={
            "condition_changes": (
                ConditionDelta(field="max_price_krw", action="set", value=30000, quote="fixture"),
            )
        }
    )
    result, _, _ = update(restored, changes=(change,))
    assert result.changes[0].task.cleared_condition_fields == ()
    assert result.changes[0].task.effective_conditions[0].value == 30000


@pytest.mark.parametrize(
    "user_field,advice_field",
    [("fragrance_free", "ingredient_conditions"), ("ingredient_conditions", "fragrance_free")],
)
def test_user_condition_precedes_conflicting_cross_field_knowledge_advice(user_field, advice_field):
    values = {
        "fragrance_free": True,
        "ingredient_conditions": [{"ingredient_name": "fragrance", "operator": "includes"}],
    }
    advice = Condition(
        field=advice_field,
        value=values[advice_field],
        origin="knowledge_proposal",
        strength="advisory",
        source_ref="evidence-1",
        source_version=1,
    )
    task = TaskSnapshot(
        task_id="P1",
        capability="product",
        operation="search",
        conditions_known=True,
        conditions=(condition(user_field, values[user_field]), advice),
    )
    result, _, _ = update(task)
    assert [c.field for c in result.changes[0].task.effective_conditions] == [user_field]
    assert advice in result.changes[0].task.conditions


def test_absent_legacy_conditions_are_unknown_not_an_empty_filter_set():
    task = TaskSnapshot(task_id="P1", capability="product", operation="search")
    assert not task.conditions_known
    rejected("legacy_conditions_unknown", update, task)


def test_unknown_profile_is_not_a_successful_profile_only_recommendation_input():
    task = TaskSnapshot(
        task_id="P1",
        capability="product",
        operation="recommend_profile",
        conditions_known=True,
        conditions=(condition("skin_type", "unknown"),),
    )
    rejected("recommendation_input_missing", update, task)


def test_duplicate_entity_via_selection_and_result_is_not_a_two_product_comparison():
    env = ordered_env()
    selected = env.state.selected.model_copy(update={"product_id": "p2"})
    env = RequestEnvelope(env.request, env.state.model_copy(update={"selected": selected}))
    task = proposed(
        operation="ingredient_compare",
        references=(
            SelectedReference(target="product", revision=8),
            ResultSetReference(
                snapshot_id="results-1", revision=2, display_unit="product_card", position=2
            ),
        ),
    )
    rejected("duplicate_comparison_entity", new_task, task, env)


def test_withdrawing_dependency_does_not_silently_preserve_dependent_execution():
    one = TaskSnapshot(
        task_id="P1", capability="product", operation="search", conditions_known=True
    )
    two = TaskSnapshot(
        task_id="P2",
        capability="knowledge",
        operation="consult",
        conditions_known=True,
        depends_on=("P1",),
    )
    env = envelope(plan_id=uuid4(), version=1, tasks=(one, two))
    proposal = SemanticProposal(
        mode="tasks",
        plan_id=env.state.plan_id,
        version=1,
        changes=(TaskDelta(task_id="P1", operation="withdraw", quote="fixture"),),
    )
    rejected("dependency_missing_or_withdrawn", compile_request, proposal, env)


def test_canonical_clear_marker_cannot_hide_a_required_user_condition():
    with pytest.raises(ValidationError):
        TaskSnapshot(
            task_id="P1",
            capability="product",
            operation="search",
            conditions_known=True,
            conditions=(condition("max_price_krw", 20000),),
            cleared_condition_fields=("max_price_krw",),
        )


def test_ar_command_cannot_be_compiled_as_a_consultation_read_or_direct_response():
    env = envelope()
    ar = env.request.model_copy(update={"request_type": "ar_command"})
    proposal = SemanticProposal(mode="direct", answer="fixture")
    rejected("ar_execution_out_of_scope", compile_request, proposal, RequestEnvelope(ar, env.state))


def test_knowledge_source_version_retains_native_string_version_without_conversion():
    advice = Condition(
        field="max_price_krw",
        value=30000,
        origin="knowledge_proposal",
        strength="advisory",
        source_ref="evidence-1",
        source_version="openai-3072-title-body-v1",
    )
    task = TaskSnapshot(
        task_id="P1",
        capability="product",
        operation="search",
        conditions_known=True,
        conditions=(advice,),
    )
    result, _, _ = update(task)
    assert result.changes[0].task.conditions[0].source_version == "openai-3072-title-body-v1"


def test_memory_source_version_stays_native_integer_revision():
    with pytest.raises(ValidationError):
        Condition(
            field="skin_type",
            value="dry",
            origin="approved_memory",
            strength="preference",
            source_ref="memory-fixture",
            source_version="2",
        )


@pytest.mark.parametrize(
    "operation,focus",
    [
        ("guide", {"operation": "guide"}),
        ("step", {"operation": "step", "step": 2}),
        ("advice", {"operation": "advice", "zone": "blush", "advice_kind": "tool"}),
        ("registered_products", {"operation": "registered_products", "zone": "lip"}),
    ],
)
def test_style_work_uses_existing_typed_focus_without_reclassifying_the_request(operation, focus):
    env = envelope(selected=ScreenContext(style_id="ST-A"), selection_revision=1)
    value = new_task(
        proposed(
            "style",
            operation,
            references=(SelectedReference(target="look", revision=1),),
            style_focus=focus,
        ),
        env,
    )
    assert value.operation == operation
    assert value.style_focus.model_dump(exclude_defaults=True) == {
        key: item for key, item in focus.items() if item is not None
    }
    assert value.references[0].entity.look_id == "ST-A"


@pytest.mark.parametrize(
    "capability,operation,focus,conditions,code",
    [
        ("product", "search", {"operation": "guide"}, None, "style_focus_operation_mismatch"),
        ("style", "search", {"operation": "guide"}, None, "style_focus_operation_mismatch"),
        ("style", "guide", None, (), "unexpected_style_search_conditions"),
        (
            "style",
            "search",
            None,
            ({"slot": "mood", "value": "fixture"},) * 2,
            "conflicting_style_conditions",
        ),
    ],
)
def test_style_only_fields_cannot_be_reused_for_another_operation(
    capability,
    operation,
    focus,
    conditions,
    code,
):
    env = envelope(selected=ScreenContext(style_id="ST-A"), selection_revision=1)
    rejected(
        code,
        new_task,
        proposed(
            capability,
            operation,
            style_focus=focus,
            style_conditions=conditions,
            references=(SelectedReference(target="look", revision=1),),
        ),
        env,
    )


def test_style_search_conditions_require_current_quotes_and_preserve_lifecycle_changes():
    value = new_task(
        proposed(
            "style",
            "search",
            style_conditions=({"slot": "mood", "value": "fixture"},),
        )
    )
    assert value.style_conditions[0].value == "fixture"
    rejected(
        "ungrounded_quote",
        new_task,
        proposed(
            "style",
            "search",
            style_conditions=({"slot": "mood", "value": "invented"},),
        ),
    )
    env = envelope(selected=ScreenContext(style_id="ST-A"), selection_revision=1)
    prior = new_task(
        proposed(
            "style",
            "advice",
            references=(SelectedReference(target="look", revision=1),),
            style_focus={"operation": "advice", "zone": "blush", "advice_kind": "position"},
        ),
        env,
    )
    result, _, _ = update(
        task=prior,
        selected=env.state.selected,
        selection_revision=1,
        changes=(
            TaskDelta(
                task_id="P1",
                operation="update",
                read_operation="registered_products",
                quote="fixture",
            ),
        ),
    )
    changed = result.changes[0].task
    assert changed.operation == "registered_products" and changed.style_focus is None
    assert changed.references == prior.references
    rejected(
        "lifecycle_field_conflict",
        update,
        task=prior,
        selected=env.state.selected,
        selection_revision=1,
        changes=(
            TaskDelta(
                task_id="P1",
                operation="withdraw",
                quote="fixture",
                style_focus={"operation": "guide"},
            ),
        ),
    )


def test_unresolved_requirements_are_grounded_and_preserved_until_explicit_change():
    value = new_task(
        proposed(
            unresolved_requirements=(
                {"requirement_id": "R1", "text": "coverage quality", "quote": "fixture"},
            ),
        )
    )
    result, _, _ = update(
        task=value,
        changes=(
            TaskDelta(
                task_id="P1",
                operation="update",
                quote="fixture",
                condition_changes=(
                    ConditionDelta(
                        field="max_price_krw", action="set", value=30000, quote="fixture"
                    ),
                ),
            ),
        ),
    )
    assert result.changes[0].task.unresolved_requirements == value.unresolved_requirements
    result, _, _ = update(
        task=value,
        changes=(
            TaskDelta(
                task_id="P1",
                operation="update",
                quote="fixture",
                unresolved_changes=(
                    {"requirement_id": "R1", "action": "clear", "quote": "fixture"},
                ),
            ),
        ),
    )
    assert result.changes[0].task.unresolved_requirements == ()
    rejected(
        "unresolved_requirement_missing",
        update,
        task=value,
        changes=(
            TaskDelta(
                task_id="P1",
                operation="update",
                quote="fixture",
                unresolved_changes=(
                    {"requirement_id": "different", "action": "clear", "quote": "fixture"},
                ),
            ),
        ),
    )


def test_unresolved_requirement_cannot_be_invented_or_mixed_with_task_withdrawal():
    rejected(
        "ungrounded_quote",
        new_task,
        proposed(
            unresolved_requirements=(
                {"requirement_id": "R1", "text": "quality", "quote": "not in input"},
            )
        ),
    )
    rejected(
        "lifecycle_field_conflict",
        update,
        changes=(
            TaskDelta(
                task_id="P1",
                operation="withdraw",
                quote="fixture",
                unresolved_changes=(
                    {
                        "requirement_id": "R1",
                        "action": "set",
                        "text": "quality",
                        "quote": "fixture",
                    },
                ),
            ),
        ),
    )
    rejected(
        "base_product_category_conflict",
        new_task,
        proposed(
            conditions=(
                ConditionDelta(
                    field="product_type", action="set", value="cushion", quote="fixture"
                ),
                ConditionDelta(field="category", action="set", value="lip", quote="fixture"),
            )
        ),
    )


@pytest.mark.parametrize(
    "capability,operation,category,area,valid",
    [
        ("product", "search", "lip", "lip", True),
        ("product", "search", "cheek", "cheek", True),
        ("product", "search", "lip", "cheek", False),
        ("product", "search", "base", "lip", False),
        ("general", "explain", None, "lip", False),
    ],
)
def test_color_memory_need_is_scoped_to_product_ranking(
    capability,
    operation,
    category,
    area,
    valid,
):
    proposal = SemanticProposal(
        mode="tasks",
        new_tasks=(
            TaskProposal(
                task_id="P",
                capability=capability,
                operation=operation,
                source_quotes=("fixture",),
                conditions=(
                    {"field": "category", "action": "set", "value": category, "quote": "fixture"},
                )
                if category
                else (),
                memory_needs=(MemoryNeed(key="makeup.color", area=area),),
            ),
        ),
    )
    if valid:
        decision = compile_request(proposal, envelope())
        assert decision.new_tasks[0].recommendation_input is None
        assert decision.new_tasks[0].memory_needs[0].area == area
    else:
        with pytest.raises(ContractViolation):
            compile_request(proposal, envelope())


@pytest.mark.parametrize(
    "value",
    [
        {"key": "makeup.color"},
        {"key": "skin.type", "area": "lip"},
        {"key": "makeup.color", "area": "eye"},
        {"key": "makeup.color", "area": "lip", "family": "coral"},
    ],
)
def test_semantic_memory_need_cannot_assert_a_saved_color(value):
    with pytest.raises(ValidationError):
        MemoryNeed.model_validate(value)
