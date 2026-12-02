"""Structured I-01B contracts with fake authority/readers; no service/model evaluation."""

import asyncio
import socket
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.core.errors import ApiError
from app.core.request_budget import BudgetExceeded, BudgetLimits, CallUsage, RequestBudget
from app.schemas.chat import ChatIngredientResult, ChatRequest, ChatResponse
from app.schemas.consultation_execution import (
    ConditionEvidence,
    DisplayAgreement,
    ExecutionAuthority,
    ExecutionScope,
    MemorySelection,
    MemoryUse,
    Provenance,
    ResultCoverage,
    SpecialistReadInput,
    SpecialistResult,
)
from app.schemas.consultation_request import (
    CanonicalRequestState,
    Condition,
    ConditionDelta,
    MemoryNeed,
    ProductReference,
    RequestEnvelope,
    RequirementDelta,
    ResultSetReference,
    ResultSnapshot,
    SelectedReference,
    SemanticProposal,
    TaskDelta,
    TaskProposal,
    TaskSnapshot,
)
from app.schemas.consultation_task import ProductRequirement, TaskBinding, TaskInputNeed
from app.schemas.memory import AppliedSkinTypeMemory, MemoryProposal
from app.schemas.style_recipe import StyleRecipe
from app.schemas.supervisor import ScreenContext
from app.services.consultation_execution_contract import (
    execute_read,
    guard_execution,
    prepare_executions,
    validate_specialist_result,
)
from app.services.consultation_request_contract import ContractViolation
from app.services.consultation_task_adapter import fingerprint
from tests.test_consultation_request_contract import existing_task
from tests.test_ingredient_consultation import context, evidence

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    original = socket.socket.connect

    def denied(connection, address):
        # Windows asyncio creates its own loopback socket pair before running the test.
        if isinstance(address, tuple) and address[0] in {"127.0.0.1", "::1"}:
            return original(connection, address)
        pytest.fail("Only fake readers and guards are authorized in these tests")

    monkeypatch.setattr("socket.socket.connect", denied)


class Runtime:
    def __init__(self, envelope, allowed=None, *, seconds=80, calls=20):
        state, request = envelope.state, envelope.request
        scope = ExecutionScope(
            request.request_id or uuid4(),
            state.plan_id or uuid4(),
            state.version,
            "private-test-principal",
            request.conversation_id,
            request.expected_conversation_version,
        )
        self.clock = [0.0]
        self.budget = RequestBudget(
            scope.request_id,
            BudgetLimits(seconds, calls, 5, 1000, Decimal("1"), 1, 1),
            clock=lambda: self.clock[0],
        )
        self.active_calls = 0
        self.read_checks = []
        self.revoked = False
        self.authority = ExecutionAuthority(
            scope,
            allowed or frozenset({("general", "explain")}),
            self.check_active,
            self.validate_read,
        )

    async def check_active(self):
        self.active_calls += 1
        if self.revoked:
            raise ApiError(409, "synthetic revoked execution", "request_interrupted")

    async def validate_read(self, read, budget):
        assert budget is self.budget
        self.read_checks.append(read.task.task_id)


def envelope(message="fixture", **state):
    return RequestEnvelope(
        ChatRequest(message=message, request_id=uuid4()), CanonicalRequestState(**state)
    )


def task(capability="general", operation="explain", task_id="G1", **kwargs):
    return TaskProposal(
        task_id=task_id,
        capability=capability,
        operation=operation,
        source_quotes=("fixture",),
        **kwargs,
    )


async def prepared(proposed=None, env=None, runtime=None, **kwargs):
    env = env or envelope()
    proposed = proposed or task()
    runtime = runtime or Runtime(env, frozenset({(proposed.capability, proposed.operation)}))
    if isinstance(proposed, TaskProposal):
        proposed = SemanticProposal(mode="tasks", new_tasks=(proposed,))
    result = await prepare_executions(proposed, env, runtime.authority, runtime.budget, **kwargs)
    return result, runtime, env


def result_for(request, payload=None, **changes):
    values = dict(
        request_id=request.request_id,
        plan_id=request.plan_id,
        plan_version=request.plan_version,
        task_id=request.task_id,
        capability=request.capability,
        operation=request.operation,
        execution_scope_fingerprint=request.execution_scope_fingerprint,
        family="independent",
        status="completed",
        outcome="fulfilled",
        attempt=request.attempt,
        inputs=request.inputs,
        input_fingerprint=request.input_fingerprint,
        depends_on=request.depends_on,
        bindings=request.inputs.get("bindings", []),
        payload=payload or ChatResponse(answer="fixture response", products=[]),
    )
    values.update(changes)
    return SpecialistResult(**values)


async def expect(code, function, *args, **kwargs):
    with pytest.raises(ContractViolation) as caught:
        value = function(*args, **kwargs)
        if hasattr(value, "__await__"):
            await value
    assert caught.value.code == code


def catalog_provenance():
    return (
        Provenance(
            id="catalog-1",
            source_kind="catalog_api",
            source_ref="/api/products/p1",
            source_version="fixture-v1",
        ),
    )


def product_response(**changes):
    return ChatResponse(
        answer="synthetic products",
        products=[
            {"id": "p1", "brand": "fixture", "name": "fixture cream", "category": "skincare"}
        ],
        **changes,
    )


def positive_product_result(execution):
    checks = []
    reference = ProductReference(product_id="p1", option_id="option-p1")
    for condition in execution.input.task.effective_conditions:
        if condition.strength != "required":
            continue
        checks.append(
            ConditionEvidence(
                field=condition.field,
                value_fingerprint=fingerprint(condition.value),
                subject=reference,
                check={
                    "condition": condition.field,
                    "verdict": "MATCH",
                    "reason": "synthetic check",
                    "evidence_id": "catalog-1",
                    "source_ref": "/api/products/p1",
                    "source_version": "fixture-v1",
                },
            )
        )
    return result_for(
        execution.request,
        product_response(),
        condition_checks=tuple(checks),
        provenance=catalog_provenance(),
        display=DisplayAgreement(eligible=(reference,)),
    )


async def product_execution():
    proposal = task(
        "product",
        "search",
        "P1",
        conditions=(
            ConditionDelta(
                field="product_requirement", action="set", value={"kind": "cream"}, quote="fixture"
            ),
            ConditionDelta(field="max_price_krw", action="set", value=30000, quote="fixture"),
        ),
    )
    prepared_result, runtime, env = await prepared(proposal)
    return prepared_result.executions[0], runtime, env


async def test_i01a_to_specialist_request_preserves_identity_and_shared_budget():
    bundle, runtime, env = await prepared()
    execution = bundle.executions[0]
    assert execution.budget is runtime.budget
    assert execution.request.request_id == runtime.authority.scope.request_id
    assert execution.request.operation == "explain"
    assert fingerprint(execution.request.inputs) == execution.input_fingerprint
    payload = execution.request.model_dump_json()
    assert "private-test-principal" not in payload and "check_active" not in payload
    assert "private-test-principal" not in repr(execution)

    async def reader(request, budget):
        assert budget is runtime.budget
        return result_for(request)

    accepted = await execute_read(execution, reader)
    assert accepted.result.outcome == "fulfilled" and runtime.active_calls >= 3
    assert runtime.budget.snapshot().calls == 1


async def test_two_tasks_cannot_reset_request_deadline_or_model_budget():
    env = envelope()
    runtime = Runtime(env)
    proposal = SemanticProposal(mode="tasks", new_tasks=(task(task_id="G1"), task(task_id="G2")))
    bundle = await prepare_executions(proposal, env, runtime.authority, runtime.budget)
    first, second = bundle.executions
    assert first.budget is second.budget and first.budget.deadline == 80
    call = first.budget.reserve("model", task_id="G1", tokens=1000, cost_usd=Decimal("1"))
    with pytest.raises(BudgetExceeded):
        second.budget.reserve("embedding", task_id="G2", tokens=1, cost_usd=Decimal("0.01"))
    first.budget.settle(call, CallUsage(500, 100, Decimal("0.5")))
    assert second.budget.snapshot().model_calls == 1


async def test_direct_answer_and_lifecycle_control_do_not_invoke_a_specialist():
    env = envelope()
    runtime = Runtime(env)
    direct = await prepare_executions(
        SemanticProposal(mode="direct", answer="fixture"), env, runtime.authority, runtime.budget
    )
    assert direct.executions == () and runtime.budget.snapshot().calls == 0
    env = envelope(plan_id=uuid4(), tasks=(existing_task(),))
    runtime = Runtime(env)
    withdraw = SemanticProposal(
        mode="tasks",
        plan_id=env.state.plan_id,
        version=1,
        changes=(TaskDelta(task_id="P1", operation="withdraw", quote="fixture"),),
    )
    result = await prepare_executions(withdraw, env, runtime.authority, runtime.budget)
    assert result.executions == () and env.state.tasks


async def test_reg_t02_selected_product_is_an_ingredient_read_not_a_search():
    env = envelope(selected=ScreenContext(product_id="a", shade_id="a-03"), selection_revision=4)
    proposal = task(
        "product",
        "ingredient_check",
        "P1",
        references=(SelectedReference(target="product", revision=4),),
    )
    bundle, runtime, _ = await prepared(proposal, env)
    execution = bundle.executions[0]
    native = execution.input.product_plan
    assert native.intent == "detail" and native.ingredient_lookup
    assert not native.persist_ingredient_conditions and native.fragrance_free is None
    assert execution.input.task.references[0].entity.option_id is None
    payload = ChatResponse(
        answer="synthetic ingredient listing",
        products=[{"id": "a", "brand": "fixture", "name": "fixture", "category": "lip"}],
        chat_context=context(),
        ingredient_results=[ChatIngredientResult.model_validate(evidence())],
    )
    accepted = validate_specialist_result(
        execution,
        result_for(
            execution.request,
            payload,
            provenance=(
                Provenance(
                    id="synthetic-a",
                    source_kind="catalog_api",
                    source_ref="https://synthetic.test/notice",
                    source_version="synthetic-v1",
                ),
            ),
            display=DisplayAgreement(
                requested=(ProductReference(product_id="a", shade_id="a-03"),)
            ),
        ),
    )
    assert accepted.result.operation == "ingredient_check"
    assert runtime.read_checks == ["P1"]


async def test_reg_t04_unresolved_memory_is_not_read_or_fabricated_by_compiler():
    proposal = task("product", "recommend_profile", "P1", memory_needs=(MemoryNeed(),))
    env = envelope()
    runtime = Runtime(env, frozenset({("product", "recommend_profile")}))
    await expect("memory_input_unresolved", prepared, proposal, env, runtime)
    assert runtime.read_checks == [] and runtime.budget.snapshot().calls == 0


async def memory_execution():
    memory_id = uuid4()
    selected = MemorySelection(memory_id=memory_id, version=2, value_fingerprint=fingerprint("dry"))
    canonical = TaskSnapshot(
        task_id="P1",
        capability="product",
        operation="recommend_profile",
        conditions_known=True,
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
    env = envelope(plan_id=uuid4(), tasks=(canonical,))
    runtime = Runtime(env, frozenset({("product", "recommend_profile")}))
    proposal = SemanticProposal(
        mode="tasks",
        plan_id=env.state.plan_id,
        version=1,
        changes=(TaskDelta(task_id="P1", operation="update", quote="fixture"),),
    )
    bundle, _, _ = await prepared(proposal, env, runtime, memory_selection=(selected,))
    return bundle.executions[0], selected


async def test_reg_t04_selected_memory_and_actual_application_are_separate():
    execution, selected = await memory_execution()
    assert execution.input.task.recommendation_input.goals == ()
    assert execution.input.task.recommendation_input.skin_type == "dry"
    result = positive_product_result(execution)
    result.memory_use = (MemoryUse(selection=selected, prompt_dependency=True),)
    accepted = validate_specialist_result(execution, result)
    assert accepted.result.memory_use[0].application is None
    application = AppliedSkinTypeMemory(memory_id=selected.memory_id, version=2)
    result.memory_use = (MemoryUse(selection=selected, application=application),)
    await expect("memory_application_not_observed", validate_specialist_result, execution, result)
    result.payload.applied_memories = [application]
    assert (
        validate_specialist_result(execution, result).result.memory_use[0].application
        == application
    )


async def test_reg_t05_explanation_output_and_recommendation_verification_stay_separate():
    message = "예산은 3만원으로 바꾸고 원인 설명은 빼줘"
    env = envelope(message, plan_id=uuid4(), version=3, tasks=(existing_task(),))
    runtime = Runtime(env, frozenset({("skin", "consult")}))
    proposal = SemanticProposal(
        mode="tasks",
        plan_id=env.state.plan_id,
        version=3,
        changes=(
            TaskDelta(
                task_id="P1",
                operation="update",
                quote=message,
                condition_changes=(
                    ConditionDelta(
                        field="max_price_krw", action="set", value=30000, quote="예산은 3만원"
                    ),
                ),
                requirement_changes=(
                    RequirementDelta(
                        field="include_explanation", value=False, quote="원인 설명은 빼줘"
                    ),
                ),
            ),
        ),
    )
    bundle, _, _ = await prepared(proposal, env, runtime)
    execution = bundle.executions[0]
    assert not execution.input.task.requirements.include_explanation
    assert execution.input.task.recommendation_verification == "required"
    assert execution.input.task.knowledge_for_recommendation == "as_needed"
    assert execution.input.task.recommendation_input.product_requirement == ProductRequirement(
        kind="cream"
    )
    assert {c.field: c.value for c in execution.input.task.effective_conditions}[
        "max_price_krw"
    ] == 30000
    validated = validate_specialist_result(execution, positive_product_result(execution))
    assert validated.result.outcome == "fulfilled"


async def test_u_s09_01_price_read_preserves_original_order_and_ui_selection():
    env = envelope(
        selected=ScreenContext(product_id="selected-other"),
        selection_revision=8,
        result_snapshots=(
            ResultSnapshot(
                snapshot_id="list-1",
                revision=2,
                display_unit="product_card",
                source_task_id="search",
                entities=(ProductReference(product_id="p1"), ProductReference(product_id="p2")),
            ),
        ),
    )
    before = env.state.model_dump_json()
    proposal = task(
        "product",
        "price",
        "P1",
        references=(
            ResultSetReference(
                snapshot_id="list-1", revision=2, display_unit="product_card", position=2
            ),
        ),
    )
    bundle, _, _ = await prepared(proposal, env)
    execution = bundle.executions[0]
    assert execution.input.product_plan.intent == "price"
    assert execution.input.task.references[0].entity.product_id == "p2"
    result = result_for(
        execution.request,
        ChatResponse(
            answer="fixture",
            products=[{"id": "p2", "brand": "fixture", "name": "fixture", "category": "skincare"}],
        ),
        provenance=catalog_provenance(),
        display=DisplayAgreement(requested=(ProductReference(product_id="p2"),)),
    )
    assert validate_specialist_result(execution, result).result.display.eligible == ()
    assert env.state.model_dump_json() == before


@pytest.mark.parametrize("field", ["request_id", "plan_id", "plan_version", "conversation_version"])
async def test_authority_scope_cannot_be_rebound_to_another_request_or_revision(field):
    env = envelope(plan_id=uuid4(), tasks=(existing_task(),))
    runtime = Runtime(env, frozenset({("skin", "consult")}))
    value = uuid4() if field.endswith("_id") else 9
    if field == "conversation_version":
        scope = replace(runtime.authority.scope, conversation_id=uuid4(), conversation_version=9)
    else:
        scope = replace(runtime.authority.scope, **{field: value})
    runtime.authority = replace(runtime.authority, scope=scope)
    proposal = SemanticProposal(
        mode="tasks",
        plan_id=env.state.plan_id,
        version=1,
        changes=(TaskDelta(task_id="P1", operation="update", quote="fixture"),),
    )
    await expect("execution_scope_mismatch", prepared, proposal, env, runtime)


async def test_missing_guard_and_unapproved_operation_are_not_silently_allowed():
    env = envelope()
    runtime = Runtime(env)
    with pytest.raises(ValueError):
        replace(runtime.authority, check_active=None)
    await expect("read_not_authorized", prepared, task("product", "search"), env, runtime)


async def test_false_guard_result_is_rejection_not_success():
    bundle, runtime, _ = await prepared()

    async def false_guard():
        return False

    execution = replace(
        bundle.executions[0], authority=replace(runtime.authority, check_active=false_guard)
    )
    await expect("invalid_active_guard_result", guard_execution, execution)


async def test_revoked_execution_before_read_never_calls_reader():
    bundle, runtime, _ = await prepared()
    runtime.revoked = True
    called = []

    async def reader(request, budget):
        called.append(request)
        return result_for(request)

    with pytest.raises(ApiError) as caught:
        await execute_read(bundle.executions[0], reader)
    assert caught.value.code == "request_interrupted" and not called
    assert runtime.budget.snapshot().calls == 0


async def test_revocation_during_read_discards_result_and_keeps_call_count():
    bundle, runtime, _ = await prepared()

    async def reader(request, budget):
        runtime.revoked = True
        return result_for(request)

    with pytest.raises(ApiError):
        await execute_read(bundle.executions[0], reader)
    assert runtime.budget.snapshot().calls == 1


async def test_input_mutation_after_authorization_is_rejected_before_execution():
    bundle, _, _ = await prepared()
    execution = bundle.executions[0]
    execution.request.inputs["message"] = "tampered"
    await expect("execution_input_changed", guard_execution, execution)


@pytest.mark.parametrize(
    "field,value",
    [
        ("request_id", uuid4()),
        ("plan_version", 99),
        ("task_id", "other"),
        ("operation", "price"),
        ("attempt", 2),
        ("input_fingerprint", "wrong"),
        ("execution_scope_fingerprint", "wrong"),
    ],
)
async def test_result_must_match_exact_request_operation_and_input(field, value):
    bundle, _, _ = await prepared()
    execution = bundle.executions[0]
    await expect(
        "specialist_result_identity_mismatch",
        validate_specialist_result,
        execution,
        result_for(execution.request).model_copy(update={field: value}),
    )


async def test_none_and_untyped_results_cannot_be_success():
    bundle, _, _ = await prepared()
    execution = bundle.executions[0]
    await expect("typed_specialist_result_required", validate_specialist_result, execution, None)
    await expect(
        "completed_result_without_payload",
        validate_specialist_result,
        execution,
        result_for(execution.request, payload=None).model_copy(update={"payload": None}),
    )


async def test_status_and_outcome_cannot_disagree():
    bundle, _, _ = await prepared()
    execution = bundle.executions[0]
    await expect(
        "specialist_result_status_mismatch",
        validate_specialist_result,
        execution,
        result_for(execution.request, outcome="error"),
    )


@pytest.mark.parametrize(
    "mutation,code",
    [
        ("missing", "required_condition_unverified"),
        ("unknown", "required_condition_unverified"),
        ("old-value", "required_condition_unverified"),
        ("wrong-source", "condition_provenance_missing"),
        ("knowledge-only", "condition_source_not_product_evidence"),
    ],
)
async def test_recommendation_needs_exact_required_condition_evidence(mutation, code):
    execution, _, _ = await product_execution()
    result = positive_product_result(execution)
    if mutation == "missing":
        result.condition_checks = result.condition_checks[:-1]
    elif mutation == "unknown":
        result.condition_checks[0].check.verdict = "UNKNOWN"
    elif mutation == "old-value":
        result.condition_checks = (
            result.condition_checks[0].model_copy(update={"value_fingerprint": "old"}),
            *result.condition_checks[1:],
        )
    elif mutation == "wrong-source":
        result.provenance = ()
    else:
        result.provenance = (result.provenance[0].model_copy(update={"source_kind": "knowledge"}),)
    await expect(code, validate_specialist_result, execution, result)


async def test_reference_only_products_are_not_merged_into_recommendation_cards():
    execution, _, _ = await product_execution()
    result = positive_product_result(execution)
    result.display = DisplayAgreement(reference_only=result.display.eligible)
    await expect("unverified_product_cards", validate_specialist_result, execution, result)


async def test_no_match_requires_complete_matching_scope_and_evidence():
    execution, _, _ = await product_execution()
    result = result_for(execution.request, outcome="no_match", provenance=catalog_provenance())
    await expect("unproven_no_match", validate_specialist_result, execution, result)
    result.coverage = ResultCoverage(scope_fingerprint=execution.input_fingerprint, complete=True)
    assert validate_specialist_result(execution, result).result.outcome == "no_match"
    result.coverage = result.coverage.model_copy(update={"scope_fingerprint": "other-scope"})
    await expect("result_coverage_scope_changed", validate_specialist_result, execution, result)


async def test_incomplete_native_result_cannot_be_promoted_to_fulfilled():
    bundle, _, _ = await prepared()
    execution = bundle.executions[0]
    payload = ChatResponse(answer="failure", products=[], style_status="error")
    await expect(
        "incomplete_native_result_promoted",
        validate_specialist_result,
        execution,
        result_for(execution.request, payload),
    )


async def test_needs_input_requires_an_exact_question_contract():
    bundle, _, _ = await prepared()
    execution = bundle.executions[0]
    result = result_for(execution.request, status="waiting_user", outcome="needs_input")
    await expect("missing_question_target", validate_specialist_result, execution, result)
    result.missing_inputs = [
        TaskInputNeed(key="selection", question="Which product?", need_id="n1")
    ]
    assert validate_specialist_result(execution, result).result.outcome == "needs_input"


async def test_reader_internal_models_use_the_same_ledger_and_fake_measured_usage():
    bundle, runtime, _ = await prepared()

    async def reader(request, shared):
        call = shared.reserve("model", task_id=request.task_id, tokens=100, cost_usd=Decimal("0.1"))
        shared.settle(call, CallUsage(40, 10, Decimal("0.03"), cached_input_tokens=20))
        return result_for(request)

    await execute_read(bundle.executions[0], reader)
    state = runtime.budget.snapshot()
    assert state.calls == 2 and state.model_calls == 1 and state.cost_usd == Decimal("0.03")
    assert state.cached_input_tokens == 20
    assert dict(state.calls_by_kind) == {"specialist": 1, "model": 1}


async def test_explicit_transient_retry_does_not_create_a_new_budget():
    bundle, runtime, env = await prepared()

    async def failure(request, shared):
        raise TimeoutError("synthetic read failure")

    with pytest.raises(TimeoutError):
        await execute_read(bundle.executions[0], failure)
    second, _, _ = await prepared(env=env, runtime=runtime, attempt=2)

    async def reader(request, shared):
        return result_for(request)

    assert (await execute_read(second.executions[0], reader)).result.attempt == 2
    third, _, _ = await prepared(env=env, runtime=runtime, attempt=3)
    with pytest.raises(BudgetExceeded) as caught:
        await execute_read(third.executions[0], reader)
    assert caught.value.code == "read_retry_limit" and runtime.budget.snapshot().calls == 2


async def test_expired_read_does_not_start_and_cancellation_is_propagated():
    bundle, runtime, _ = await prepared()
    runtime.clock[0] = 80

    async def reader(request, shared):
        raise AssertionError("must not execute")

    with pytest.raises(BudgetExceeded):
        await execute_read(bundle.executions[0], reader)
    bundle, runtime, _ = await prepared()

    async def cancelled(request, shared):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await execute_read(bundle.executions[0], cancelled)
    assert runtime.budget.snapshot().calls == 1


async def test_dependency_inputs_accept_only_validated_unchanged_same_scope_artifacts():
    env = envelope()
    runtime = Runtime(env)
    source_bundle, _, _ = await prepared(task(task_id="G1"), env, runtime)
    source = validate_specialist_result(
        source_bundle.executions[0], result_for(source_bundle.executions[0].request)
    )
    binding = TaskBinding(
        source_task="G1",
        source_field="products",
        target_input="products",
        value_fingerprint=fingerprint([]),
    )
    target = task(task_id="G2", depends_on=("G1",))
    # The canonical request includes the dependency identity; no legacy operation is inferred.
    canonical = TaskSnapshot(
        task_id="G1", capability="general", operation="explain", conditions_known=True
    )
    env = RequestEnvelope(
        env.request,
        CanonicalRequestState(plan_id=runtime.authority.scope.plan_id, tasks=(canonical,)),
    )
    proposal = SemanticProposal(
        mode="tasks", plan_id=env.state.plan_id, version=1, new_tasks=(target,)
    )
    target_bundle, _, _ = await prepared(
        proposal, env, runtime, sources={"G1": source}, bindings={"G2": (binding,)}
    )
    assert target_bundle.executions[0].input.bound_values == {"products": []}
    await expect(
        "unvalidated_or_changed_binding_source",
        prepared,
        proposal,
        env,
        runtime,
        sources={"G1": source.result},
        bindings={"G2": (binding,)},
    )
    source.result.payload.answer = "tampered"
    await expect(
        "unvalidated_or_changed_binding_source",
        prepared,
        proposal,
        env,
        runtime,
        sources={"G1": source},
        bindings={"G2": (binding,)},
    )


async def test_unsupported_required_condition_is_not_dropped_from_native_search():
    proposal = task(
        "product",
        "search",
        "P1",
        conditions=(ConditionDelta(field="skin_type", action="set", value="dry", quote="fixture"),),
    )
    await expect("condition_not_supported_by_operation", prepared, proposal)


async def test_display_groups_and_private_handles_cannot_enter_model_inputs():
    reference = ProductReference(product_id="p1")
    with pytest.raises(ValidationError):
        DisplayAgreement(eligible=(reference,), reference_only=(reference,))
    bundle, runtime, _ = await prepared()
    values = bundle.executions[0].input.model_dump()
    values["authority"] = runtime.authority
    with pytest.raises(ValidationError):
        SpecialistReadInput.model_validate(values)


async def test_revocation_while_validating_read_scope_blocks_the_actual_reader():
    env = envelope()
    runtime = Runtime(env)

    async def revoke_during_scope_check(read, shared):
        runtime.revoked = True

    runtime.authority = replace(runtime.authority, validate_read=revoke_during_scope_check)
    with pytest.raises(ApiError):
        await prepared(env=env, runtime=runtime)
    assert runtime.budget.snapshot().calls == 0


async def test_missing_dependency_blocks_execution_even_without_a_value_binding():
    env = envelope(
        plan_id=uuid4(),
        tasks=(
            TaskSnapshot(
                task_id="G1", capability="general", operation="explain", conditions_known=True
            ),
        ),
    )
    runtime = Runtime(env)
    proposal = SemanticProposal(
        mode="tasks",
        plan_id=env.state.plan_id,
        version=1,
        new_tasks=(task(task_id="G2", depends_on=("G1",)),),
    )
    await expect("dependency_result_missing", prepared, proposal, env, runtime)


async def test_dependent_tasks_can_be_prepared_in_order_with_one_shared_budget():
    env = envelope()
    runtime = Runtime(env)
    proposal = SemanticProposal(
        mode="tasks", new_tasks=(task(task_id="G1"), task(task_id="G2", depends_on=("G1",)))
    )
    one, _, _ = await prepared(proposal, env, runtime, task_ids=frozenset({"G1"}))
    assert [execution.request.task_id for execution in one.executions] == ["G1"]

    async def reader(request, shared):
        return result_for(request)

    source = await execute_read(one.executions[0], reader)
    two, _, _ = await prepared(
        proposal, env, runtime, task_ids=frozenset({"G2"}), sources={"G1": source}
    )
    await execute_read(two.executions[0], reader)
    assert runtime.budget.snapshot().calls == 2


def registered_recipe():
    return StyleRecipe(
        look_id="look-1",
        source_look_id="look-1",
        kind="video",
        recipe_id="recipe-1",
        recipe_version="fixture-v1",
        title="fixture",
        basis="video_metadata",
        review_status="unreviewed",
        product_usage_trusted=False,
        product_question=True,
        source="/api/style/looks/look-1",
        features=[],
        steps=[],
        current_step=0,
        products=[
            {
                "label": "fixture",
                "zone": "lip",
                "product_id": "p1",
                "mapping_status": "product_only",
                "catalog_valid": True,
            }
        ],
        ar_eligible=False,
        reason="video_not_analyzed",
        synthetic=True,
    )


async def style_execution(operation):
    env = envelope(selected=ScreenContext(style_id="look-1"), selection_revision=1)
    references = () if operation == "search" else (SelectedReference(target="look", revision=1),)
    bundle, _, _ = await prepared(task("style", operation, "S1", references=references), env)
    return bundle.executions[0]


@pytest.mark.parametrize("operation", ["search", "guide", "registered_products"])
async def test_style_operations_are_not_reclassified_by_specialist_input_compiler(operation):
    execution = await style_execution(operation)
    assert execution.input.task.operation == operation and execution.input.product_plan is None
    assert bool(execution.input.task.references) == (operation != "search")


async def test_registered_products_keep_metadata_basis_without_claiming_video_observation():
    execution = await style_execution("registered_products")
    payload = product_response(style_recipe=registered_recipe(), style_status="ready")
    metadata = Provenance(
        id="registered-1",
        source_kind="registered_metadata",
        source_ref="/api/style/looks/look-1",
        source_version="fixture-v1",
    )
    result = result_for(
        execution.request,
        payload,
        provenance=(metadata,),
        display=DisplayAgreement(requested=(ProductReference(product_id="p1"),)),
    )
    accepted = validate_specialist_result(execution, result)
    assert not accepted.result.payload.style_recipe.video_analyzed
    assert not accepted.result.payload.style_recipe.product_usage_trusted
    reviewed = metadata.model_copy(update={"id": "review-1", "source_kind": "reviewed_recipe"})
    result.provenance = (metadata, reviewed)
    await expect("unreviewed_recipe_promoted", validate_specialist_result, execution, result)


async def test_style_not_found_is_no_match_not_fulfilled():
    execution = await style_execution("search")
    result = result_for(
        execution.request, ChatResponse(answer="none", products=[], style_status="not_found")
    )
    await expect("native_result_outcome_mismatch", validate_specialist_result, execution, result)


async def test_read_result_cannot_smuggle_a_memory_write_proposal():
    bundle, _, _ = await prepared()
    execution = bundle.executions[0]
    proposal = MemoryProposal(
        proposal_id=uuid4(),
        version=1,
        kind="profile",
        value="fixture",
        expires_at=datetime.now(UTC),
    )
    payload = ChatResponse(answer="fixture", products=[], memory_proposal=proposal)
    await expect(
        "non_read_specialist_result",
        validate_specialist_result,
        execution,
        result_for(execution.request, payload),
    )


async def test_running_read_timeout_is_bounded_without_automatic_retry():
    env = envelope()
    runtime = Runtime(env, seconds=0.05)
    bundle, _, _ = await prepared(env=env, runtime=runtime)
    attempts = []

    async def slow_reader(request, shared):
        attempts.append(request.attempt)
        await asyncio.sleep(0.2)
        return result_for(request)

    with pytest.raises(TimeoutError):
        await execute_read(bundle.executions[0], slow_reader)
    assert attempts == [1] and runtime.budget.snapshot().calls == 1


async def test_native_private_observations_are_preserved_without_public_projection_changes():
    bundle, _, _ = await prepared()
    execution = bundle.executions[0]
    payload = ChatResponse(answer="fixture", products=[])
    payload._parent_trace = [{"reason": "synthetic-observation"}]
    before = payload.model_dump()
    accepted = validate_specialist_result(execution, result_for(execution.request, payload))
    assert accepted.result.payload._parent_trace == payload._parent_trace
    assert accepted.result.payload.model_dump() == before


async def test_two_reference_comparison_is_not_projected_to_a_single_detail_plan():
    env = envelope(
        result_snapshots=(
            ResultSnapshot(
                snapshot_id="list-1",
                revision=1,
                display_unit="product_card",
                source_task_id="search",
                entities=(ProductReference(product_id="p1"), ProductReference(product_id="p2")),
            ),
        )
    )
    proposed = task(
        "product",
        "ingredient_compare",
        "P1",
        references=tuple(
            ResultSetReference(
                snapshot_id="list-1", revision=1, display_unit="product_card", position=i
            )
            for i in (1, 2)
        ),
    )
    bundle, _, _ = await prepared(proposed, env)
    read = bundle.executions[0].input
    assert read.product_plan is None and read.task.operation == "ingredient_compare"
    assert [r.entity.product_id for r in read.task.references] == ["p1", "p2"]


async def test_style_focus_and_versioned_context_are_included_in_the_guarded_input():
    from app.schemas.specialist_read import NativeReadContext
    from app.schemas.style_recipe import StyleContext
    from app.services.consultation_specialist_service import compile_consultation_task_input

    env = envelope(selected=ScreenContext(style_id="ST-A"), selection_revision=1)
    proposal = task(
        "style",
        "step",
        references=(SelectedReference(target="look", revision=1),),
        style_focus={"operation": "step", "step": 3},
    )
    style = StyleContext(kind="video", look_id="ST-A", recipe_version="v1", current_step=1)
    bundle, _, _ = await prepared(
        proposal,
        env,
        native_contexts={"G1": NativeReadContext(style=style)},
    )
    execution = bundle.executions[0]
    assert execution.input.native_context.style_focus.step == 3
    compiled = compile_consultation_task_input(execution)
    assert compiled.request.style_context == style
    assert compiled.request.style_context is not style
    assert compiled.focus.operation == "step"
    execution.input.native_context.style.current_step = 2
    await expect("execution_input_changed", guard_execution, execution)


async def test_server_and_model_style_focus_cannot_silently_replace_each_other():
    from app.schemas.specialist_read import NativeReadContext, StyleReadFocus

    env = envelope(selected=ScreenContext(style_id="ST-A"), selection_revision=1)
    proposal = task(
        "style",
        "advice",
        references=(SelectedReference(target="look", revision=1),),
        style_focus={"operation": "advice", "zone": "blush", "advice_kind": "tool"},
    )
    await expect(
        "native_style_input_mismatch",
        prepared,
        proposal,
        env,
        native_contexts={
            "G1": NativeReadContext(
                style_focus=StyleReadFocus(
                    operation="advice",
                    zone="lip",
                    advice_kind="tool",
                )
            )
        },
    )


async def test_color_selection_requires_matching_area_value_and_is_never_a_skin_profile():
    from app.schemas.consultation_request import MemoryNeed
    from app.services.consultation_task_adapter import fingerprint
    from tests.test_specialist_read_boundary import condition

    value = {"area": "lip", "family": "coral"}
    selection = MemorySelection(
        memory_id=uuid4(),
        version=2,
        key="makeup.color",
        area="lip",
        family="coral",
        value_fingerprint=fingerprint(value),
    )
    proposal = task(
        "product",
        "search",
        "P",
        conditions=(condition("category", "lip"),),
        memory_needs=(MemoryNeed(key="makeup.color", area="lip"),),
    )
    bundle, _, _ = await prepared(proposal, memory_selection=(selection,))
    assert bundle.executions[0].input.memory_selection == (selection,)
    changed = selection.model_copy(update={"family": "pink"})
    with pytest.raises(ContractViolation, match="memory_snapshot_missing_or_changed"):
        await prepared(proposal, memory_selection=(changed,))
    unrelated = selection.model_copy(
        update={
            "area": "cheek",
            "value_fingerprint": fingerprint({"area": "cheek", "family": "coral"}),
        }
    )
    bundle, _, _ = await prepared(proposal, memory_selection=(unrelated,))
    assert not bundle.executions[0].input.memory_selection


@pytest.mark.parametrize("tamper", ["none", "shade", "product", "reference_only"])
def test_color_application_requires_visible_eligible_matching_shade(tamper):
    from types import SimpleNamespace

    from app.schemas.memory import AppliedColorMemory
    from app.services.consultation_execution_contract import _check_memory
    from app.services.consultation_task_adapter import fingerprint
    from tests.test_unified_consultation_service import color_memory, color_tools

    memory = color_memory()
    selection = MemorySelection(
        memory_id=memory.id,
        version=1,
        key="makeup.color",
        area="lip",
        family="coral",
        value_fingerprint=fingerprint(memory.structured.value),
    )
    search = color_tools().search_options.return_value.model_copy(deep=True)
    application = AppliedColorMemory(
        memory_id=memory.id,
        version=1,
        matches=[
            {
                "productId": "missing" if tamper == "product" else "p2",
                "shadeId": "s1" if tamper == "shade" else "s2",
                "basis": "user_verified",
            }
        ],
    )
    if tamper == "reference_only":
        search.items[1].group = "REFERENCE_ONLY"
    execution = SimpleNamespace(
        input=SimpleNamespace(
            memory_selection=(selection,),
            task=SimpleNamespace(recommendation_input=None),
        )
    )
    payload = SimpleNamespace(
        products=search.products, option_search=search, applied_memories=[application]
    )
    result = SimpleNamespace(
        payload=payload, memory_use=(MemoryUse(selection=selection, application=application),)
    )
    if tamper == "none":
        _check_memory(execution, result)
    else:
        with pytest.raises(ContractViolation, match="memory_application_changed"):
            _check_memory(execution, result)
