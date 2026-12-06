"""I-01B deterministic handoff/guard/result boundary. Not imported by live routing."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal

from app.core.request_budget import CallUsage, RequestBudget
from app.schemas.chat import ChatResponse
from app.schemas.compound_consultation import TaskResult
from app.schemas.consultation_execution import (
    ExecutionAuthority,
    ExecutionEnvelope,
    MemorySelection,
    SpecialistReadInput,
    SpecialistResult,
    SpecialistTaskRequest,
    ValidatedSpecialistResult,
)
from app.schemas.consultation_request import (
    Condition,
    ProductReference,
    RequestEnvelope,
    SemanticProposal,
    ValidatedRequestDecision,
)
from app.schemas.consultation_task import ProductRequirement, ProductRequirementChange, TaskBinding
from app.schemas.knowledge import KnowledgeReply
from app.schemas.owned_look_consultation import OwnedLookResult
from app.schemas.specialist_read import NativeReadContext
from app.schemas.supervisor import SearchPlan
from app.services.compound_consultation_service import normalized_ingredient
from app.services.consultation_memory import _matching_color_shade
from app.services.consultation_request_contract import (
    ContractViolation,
    compile_request,
    resolve_task_memory_input,
)
from app.services.consultation_task_adapter import fingerprint, json_value

_PRODUCT_PLAN_FIELDS = {
    "category",
    "product_type",
    "max_price_krw",
    "price_basis",
    "ingredient_conditions",
    "texture",
    "fragrance_free",
    "moisturizing",
    "query",
}
_BIND_TARGETS = {
    "referenceContext",
    "candidates",
    "option_scope",
    "ingredient_conditions",
    "recipe",
    "coverage",
    "products",
}
_STATUS = {
    "fulfilled": "completed",
    "no_match": "completed",
    "partial": "partial",
    "unknown": "partial",
    "needs_input": "waiting_user",
    "unsupported": "failed",
    "error": "failed",
    "skipped": "skipped",
}


@dataclass(frozen=True)
class PreparedExecutions:
    decision: ValidatedRequestDecision
    executions: tuple[ExecutionEnvelope, ...]


def _scope_fingerprint(authority):
    scope = authority.scope
    return fingerprint(
        {
            "requestId": str(scope.request_id),
            "planId": str(scope.plan_id),
            "planVersion": scope.plan_version,
            "principal": scope.principal_key,
            "conversationId": str(scope.conversation_id) if scope.conversation_id else None,
            "conversationVersion": scope.conversation_version,
        }
    )


def _product_plan(task):
    if task.capability != "product" or task.operation in {
        "recommend_profile",
        "compare",
        "ingredient_compare",
    }:
        return None
    values = {c.field: c.value for c in task.effective_conditions}
    allowed = _PRODUCT_PLAN_FIELDS | {"product_requirement"}
    if task.operation == "search":
        allowed.add("ar_option")
    if any(c.strength == "required" and c.field not in allowed for c in task.effective_conditions):
        raise ContractViolation("condition_not_supported_by_operation", task.task_id)
    slots = {key: value for key, value in values.items() if key in _PRODUCT_PLAN_FIELDS}
    requirement = values.get("product_requirement")
    if requirement:
        slots["product_requirement"] = ProductRequirementChange(
            operation="set",
            **requirement,
            quote=next(
                c.source_quote or ""
                for c in task.effective_conditions
                if c.field == "product_requirement"
            ),
        )
    return SearchPlan.model_validate(
        {
            **slots,
            "intent": "search"
            if task.operation == "search"
            else "price"
            if task.operation == "price"
            else "detail",
            "ingredient_lookup": task.operation in {"ingredient_check", "ingredient_compare"},
            "persist_ingredient_conditions": False,
        }
    )


def _memory_selection(task, selections):
    color_needs = [n for n in task.memory_needs if n.key == "makeup.color"]
    if color_needs:
        selected = tuple(
            m for m in selections if m.key == "makeup.color" and m.area == color_needs[0].area
        )
        if len(selected) > 1 or any(
            m.value_fingerprint != fingerprint({"area": m.area, "family": m.family})
            for m in selected
        ):
            raise ContractViolation("memory_snapshot_missing_or_changed", task.task_id)
        return selected
    if task.capability == "owned_look":
        selected = tuple(m for m in selections if m.key == "inventory.product")
        if len({m.memory_id for m in selected}) != len(selected):
            raise ContractViolation("duplicate_memory_selection", task.task_id)
        return selected
    profile = task.recommendation_input
    if profile and profile.pending_memory is not None:
        raise ContractViolation("memory_input_unresolved", task.task_id)
    if not profile or profile.skin_type_source != "approved_memory":
        return ()
    condition = next(c for c in task.effective_conditions if c.field == "skin_type")
    matches = [
        m
        for m in selections
        if m.key == "skin.type"
        and (str(m.memory_id), m.version, m.value_fingerprint)
        == (condition.source_ref, condition.source_version, fingerprint(condition.value))
    ]
    if len(matches) != 1:
        raise ContractViolation("memory_snapshot_missing_or_changed", task.task_id)
    return (MemorySelection.model_validate(matches[0].model_dump()),)


def _dependency(source_id, sources, authority):
    accepted = sources.get(source_id)
    if accepted is None:
        raise ContractViolation("dependency_result_missing", source_id)
    if not isinstance(accepted, ValidatedSpecialistResult) or (
        fingerprint(accepted.result) != accepted.result_fingerprint
    ):
        raise ContractViolation("unvalidated_or_changed_binding_source", source_id)
    source = accepted.result
    if (
        source.task_id != source_id
        or source.request_id != authority.scope.request_id
        or source.plan_id != authority.scope.plan_id
        or source.plan_version != authority.scope.plan_version
        or source.execution_scope_fingerprint != _scope_fingerprint(authority)
        or source.status != "completed"
        or source.outcome != "fulfilled"
        or source.payload is None
        or fingerprint(source.inputs) != source.input_fingerprint
    ):
        raise ContractViolation("binding_source_stale_or_failed", source_id)
    return source


def _bound_values(task, bindings, sources, authority):
    for source_id in task.depends_on:
        _dependency(source_id, sources, authority)
    values = {}
    for binding in bindings:
        if binding.source_task not in task.depends_on:
            raise ContractViolation("binding_source_missing", task.task_id)
        source = _dependency(binding.source_task, sources, authority)
        if (
            binding.target_input not in _BIND_TARGETS
            or binding.target_input in values
            or binding.source_field not in type(source.payload).model_fields
        ):
            raise ContractViolation("binding_field_not_allowed", task.task_id)
        value = getattr(source.payload, binding.source_field)
        if fingerprint(value) != binding.value_fingerprint:
            raise ContractViolation("binding_value_changed", task.task_id)
        values[binding.target_input] = json_value(value)
    return values


async def prepare_executions(
    proposal: SemanticProposal,
    envelope: RequestEnvelope,
    authority: ExecutionAuthority,
    budget: RequestBudget,
    *,
    memory_selection: Sequence[MemorySelection] = (),
    bindings: Mapping[str, Sequence[TaskBinding]] | None = None,
    sources: Mapping[str, ValidatedSpecialistResult] | None = None,
    attempt: int = 1,
    task_ids: frozenset[str] | None = None,
    native_contexts: Mapping[str, NativeReadContext] | None = None,
    memory_inputs: Mapping[str, Condition] | None = None,
) -> PreparedExecutions:
    """Compile I-01A first; the model cannot submit a self-labelled validated decision."""
    decision = compile_request(proposal, envelope)
    scope, request = authority.scope, envelope.request
    if type(attempt) is not int or attempt < 1:
        raise ContractViolation("invalid_attempt")
    if (
        budget.request_id != scope.request_id
        or request.request_id is not None
        and request.request_id != scope.request_id
        or request.conversation_id != scope.conversation_id
        or request.expected_conversation_version != scope.conversation_version
        or decision.plan_id is not None
        and (decision.plan_id, decision.version) != (scope.plan_id, scope.plan_version)
        or decision.plan_id is None
        and scope.plan_version != 1
    ):
        raise ContractViolation("execution_scope_mismatch")
    tasks = (*decision.new_tasks, *(c.task for c in decision.changes if c.task is not None))
    if memory_inputs:
        if memory_inputs.keys() - {task.task_id for task in tasks}:
            raise ContractViolation("unknown_memory_input_target")
        tasks = tuple(
            resolve_task_memory_input(task, memory_inputs[task.task_id], envelope.state)
            if task.task_id in memory_inputs
            else task
            for task in tasks
        )
        resolved = {task.task_id: task for task in tasks}
        decision = ValidatedRequestDecision.model_validate(
            {
                **decision.model_dump(),
                "new_tasks": [resolved[t.task_id].model_dump() for t in decision.new_tasks],
                "changes": [
                    c.model_copy(update={"task": resolved[c.task.task_id]}).model_dump()
                    if c.task is not None
                    else c.model_dump()
                    for c in decision.changes
                ],
            }
        )
    if native_contexts and native_contexts.keys() - {task.task_id for task in tasks}:
        raise ContractViolation("unknown_native_context_target")
    if task_ids is not None:
        if not isinstance(task_ids, frozenset) or task_ids - {task.task_id for task in tasks}:
            raise ContractViolation("invalid_execution_targets")
        tasks = tuple(task for task in tasks if task.task_id in task_ids)
    executions = []
    for task in tasks:
        task_bindings = tuple(bindings.get(task.task_id, ())) if bindings else ()
        context = (
            native_contexts.get(task.task_id, NativeReadContext())
            if native_contexts
            else (NativeReadContext())
        )
        updates = {}
        for name in ("style_focus", "style_conditions"):
            supplied, existing = getattr(task, name), getattr(context, name)
            if supplied is not None:
                if existing is not None and existing != supplied:
                    raise ContractViolation("native_style_input_mismatch", task.task_id)
                updates[name] = supplied
        if updates:
            context = NativeReadContext.model_validate({**context.model_dump(), **updates})
        read_input = SpecialistReadInput(
            message=request.message,
            locale=request.locale,
            task=task,
            product_plan=_product_plan(task),
            bindings=task_bindings,
            bound_values=_bound_values(task, task_bindings, sources or {}, authority),
            memory_selection=_memory_selection(task, memory_selection),
            native_context=context,
        )
        inputs = read_input.model_dump(mode="json")
        input_fp, scope_fp = fingerprint(inputs), _scope_fingerprint(authority)
        native = SpecialistTaskRequest(
            task_id=task.task_id,
            capability=task.capability,
            inputs=inputs,
            depends_on=list(task.depends_on),
            request_id=scope.request_id,
            plan_id=scope.plan_id,
            plan_version=scope.plan_version,
            operation=task.operation,
            input_fingerprint=input_fp,
            execution_scope_fingerprint=scope_fp,
            attempt=attempt,
        )
        executions.append(
            ExecutionEnvelope(
                native,
                read_input,
                input_fp,
                scope_fp,
                attempt,
                authority,
                budget,
            )
        )
    # Validate the entire handoff before invoking any specialist.
    for execution in executions:
        await guard_execution(execution)
    return PreparedExecutions(decision, tuple(executions))


def _integrity(execution):
    scope, native, task = execution.authority.scope, execution.request, execution.input.task
    if (
        execution.budget.request_id != scope.request_id
        or execution.scope_fingerprint != _scope_fingerprint(execution.authority)
        or fingerprint(execution.input) != execution.input_fingerprint
        or fingerprint(native.inputs) != execution.input_fingerprint
        or (
            native.request_id,
            native.plan_id,
            native.plan_version,
            native.task_id,
            native.capability,
            native.operation,
            native.attempt,
            native.input_fingerprint,
            native.execution_scope_fingerprint,
            tuple(native.depends_on),
        )
        != (
            scope.request_id,
            scope.plan_id,
            scope.plan_version,
            task.task_id,
            task.capability,
            task.operation,
            execution.attempt,
            execution.input_fingerprint,
            execution.scope_fingerprint,
            task.depends_on,
        )
    ):
        raise ContractViolation("execution_input_changed", task.task_id)
    if (task.capability, task.operation) not in execution.authority.allowed_reads:
        raise ContractViolation("read_not_authorized", task.task_id)


async def guard_execution(execution: ExecutionEnvelope):
    _integrity(execution)
    execution.budget.check_time()
    async with asyncio.timeout(execution.budget.remaining_seconds):
        if await execution.authority.check_active() is not None:
            raise ContractViolation("invalid_active_guard_result")
        if await execution.authority.validate_read(execution.input, execution.budget) is not None:
            raise ContractViolation("invalid_read_guard_result")
        if await execution.authority.check_active() is not None:
            raise ContractViolation("invalid_active_guard_result")
    _integrity(execution)
    execution.budget.check_time()


def _native_status(payload):
    if isinstance(payload, (TaskResult, OwnedLookResult)):
        return "completed" if payload.status == "complete" else payload.status
    if isinstance(payload, KnowledgeReply):
        return {
            "answered": "completed",
            "partial": "partial",
            "insufficient_evidence": "partial",
            "error": "failed",
        }[payload.status]
    if isinstance(payload, ChatResponse):
        if (
            payload.ar_result is not None
            or payload.memory_proposal is not None
            or payload.conversation
        ):
            raise ContractViolation("non_read_specialist_result")
        if (
            payload.style_status == "error"
            or payload.option_search
            and (payload.option_search.status == "ERROR")
            or payload.knowledge
            and payload.knowledge.status == "error"
        ):
            return "failed"
        if payload.result_type == "clarification" or payload.style_status == "clarification":
            return "waiting_user"
        if payload.style_status == "unsupported":
            return "failed"
        if payload.style_status == "not_found" and payload.style_candidates == []:
            return "partial"
        if any(c.match_type == "related" for c in payload.style_candidates or []):
            return "partial"
        if (
            payload.option_search
            and payload.option_search.status == "PARTIAL"
            or (
                payload.knowledge
                and payload.knowledge.status in {"partial", "insufficient_evidence"}
            )
        ):
            return "partial"
        return "completed"
    raise ContractViolation("unsupported_native_result_type")


def _entity_key(reference):
    return reference.product_id, reference.option_id, reference.shade_id


def bound_product_references(read_input):
    references = tuple(r.entity for r in read_input.task.references if r.entity.kind == "product")
    if not references and read_input.bound_values.get("products"):
        references = tuple(
            ProductReference(product_id=p["id"]) for p in read_input.bound_values["products"]
        )
    return references


def _check_evidence(execution, result):
    provenance = {p.id: p for p in result.provenance}
    if len(provenance) != len(result.provenance):
        raise ContractViolation("duplicate_provenance")
    required = [
        c
        for c in execution.input.task.effective_conditions
        if c.strength == "required"
        and not (c.field in {"fragrance_free", "moisturizing"} and c.value is False)
    ]
    seen = set()
    for evidence in result.condition_checks:
        ingredient = evidence.check.ingredient_name
        key = (
            evidence.field,
            _entity_key(evidence.subject),
            normalized_ingredient(ingredient) if ingredient else None,
            evidence.check.operator,
        )
        if key in seen:
            raise ContractViolation("duplicate_condition_evidence", evidence.field)
        seen.add(key)
        if evidence.check.verdict == "MATCH":
            source = provenance.get(evidence.check.evidence_id)
            if source is None or (source.source_ref, source.source_version) != (
                evidence.check.source_ref,
                evidence.check.source_version,
            ):
                raise ContractViolation("condition_provenance_missing", evidence.field)
            if source.source_kind != "catalog_api":
                raise ContractViolation("condition_source_not_product_evidence", evidence.field)
    for reference in result.display.eligible:
        for condition in required:
            checks = [
                e.check
                for e in result.condition_checks
                if (
                    e.field == condition.field
                    and _entity_key(e.subject) == _entity_key(reference)
                    and e.value_fingerprint == fingerprint(condition.value)
                    and e.check.verdict == "MATCH"
                )
            ]
            if not checks:
                raise ContractViolation("required_condition_unverified", condition.field)
            if condition.field == "ingredient_conditions":
                actual = {
                    (normalized_ingredient(c.ingredient_name or ""), c.operator) for c in checks
                }
                expected = {
                    (normalized_ingredient(c["ingredient_name"]), c["operator"])
                    for c in condition.value
                }
                if not expected <= actual:
                    raise ContractViolation("required_condition_unverified", condition.field)


def _check_display(execution, result):
    task, payload, display = execution.input.task, result.payload, result.display
    product_ids = {p.id for p in getattr(payload, "products", [])}
    if isinstance(payload, ChatResponse) and payload.compound:
        product_ids.update(
            o.candidate.product_id for o in payload.compound.options if o.outcome == "eligible"
        )
    if isinstance(payload, TaskResult):
        product_ids = {o.candidate.product_id for o in payload.options if o.outcome == "eligible"}
    recommendation = (
        task.capability in {"product", "skin", "owned_look"}
        and task.operation
        not in {
            "detail",
            "price",
            "ingredient_check",
            "ingredient_compare",
            "compare",
        }
        and task.requirements.include_products
    )
    if recommendation:
        if product_ids != {r.product_id for r in display.eligible} or display.requested:
            raise ContractViolation("unverified_product_cards")
        owned_complete = (
            task.capability == "owned_look"
            and getattr(payload, "_owned_look_outcome", None)
            and payload._owned_look_outcome.status == "completed"
            and payload._owned_look_outcome.items
            and all(i.status == "owned" for i in payload._owned_look_outcome.items)
        )
        if result.outcome == "fulfilled" and not display.eligible and not owned_complete:
            raise ContractViolation("empty_fulfilled_recommendation")
    elif task.capability == "product":
        requested = {_entity_key(r) for r in bound_product_references(execution.input)}
        if display.eligible or any(_entity_key(r) not in requested for r in display.requested):
            raise ContractViolation("detail_reference_changed")
        if not product_ids <= {r.product_id for r in display.requested}:
            raise ContractViolation("detail_reference_changed")
    elif task.capability == "style" and task.operation == "registered_products":
        recipe = getattr(payload, "style_recipe", None)
        registered = {p.product_id for p in recipe.products if p.product_id} if recipe else set()
        if (
            display.eligible
            or not product_ids <= registered
            or product_ids != {r.product_id for r in display.requested}
        ):
            raise ContractViolation("registered_products_not_in_recipe")
        if (
            result.outcome not in {"error", "unsupported", "needs_input"}
            or product_ids
            or recipe is not None
        ) and not any(p.source_kind == "registered_metadata" for p in result.provenance):
            raise ContractViolation("registered_product_provenance_missing")
    elif product_ids or display.eligible or display.requested:
        raise ContractViolation("unexpected_product_cards")
    recipe = getattr(payload, "style_recipe", None) or getattr(payload, "recipe", None)
    if task.capability in {"style", "owned_look"} and recipe:
        look_ids = {r.entity.look_id for r in task.references if r.entity.kind == "look"}
        if look_ids and recipe.look_id not in look_ids:
            raise ContractViolation("recipe_reference_changed")
    if task.operation in {"ingredient_check", "ingredient_compare"}:
        ingredients = getattr(payload, "ingredient_results", None) or []
        targets = [r.entity for r in task.references if r.entity.kind == "product"]
        for item in ingredients:
            matches = [
                r
                for r in targets
                if r.product_id == item.product_id
                and (r.shade_id is None or r.shade_id == item.shade_id)
                and (r.option_id is None or r.option_id == item.option_id)
            ]
            if not matches:
                raise ContractViolation("ingredient_reference_changed")
        if result.outcome == "fulfilled" and (
            len(ingredients) != len(targets) or any(not item.verified for item in ingredients)
        ):
            raise ContractViolation("ingredient_result_unverified")
    native_options = getattr(payload, "option_search", None)
    if native_options:
        for reference in display.eligible:
            matches = [
                item
                for item in native_options.items
                if (item.product_id, item.option_id) == (reference.product_id, reference.option_id)
            ]
            if len(matches) != 1 or matches[0].group != "ELIGIBLE":
                raise ContractViolation("native_option_not_eligible")
    if any(p.source_kind == "reviewed_recipe" for p in result.provenance):
        recipe = getattr(payload, "style_recipe", None) or getattr(payload, "recipe", None)
        if not recipe or recipe.review_status != "verified" or not recipe.evidence_id:
            raise ContractViolation("unreviewed_recipe_promoted")


def _check_memory(execution, result):
    selections = {s.memory_id: s for s in execution.input.memory_selection}
    seen = set()
    for use in result.memory_use:
        if (
            use.selection.memory_id in seen
            or selections.get(use.selection.memory_id) != use.selection
        ):
            raise ContractViolation("memory_use_outside_selection")
        seen.add(use.selection.memory_id)
        if use.application:
            profile = execution.input.task.recommendation_input
            if (use.application.memory_id, use.application.version) != (
                use.selection.memory_id,
                use.selection.version,
            ) or use.selection.key != use.application.key:
                raise ContractViolation("memory_application_changed")
            if use.selection.key == "skin.type" and (
                not profile or use.selection.value_fingerprint != fingerprint(profile.skin_type)
            ):
                raise ContractViolation("memory_application_changed")
            if use.selection.key == "makeup.color":
                search = result.payload.option_search
                products = {p.id: p for p in search.products} if search else {}
                visible = {p.id for p in result.payload.products}
                if any(
                    match.product_id not in products
                    or match.product_id not in visible
                    or (
                        actual := _matching_color_shade(
                            products[match.product_id].model_copy(
                                update={
                                    "shades": [
                                        s
                                        for s in products[match.product_id].shades
                                        if s.id == match.shade_id
                                    ]
                                }
                            ),
                            use.selection.family,
                        )
                    )
                    is None
                    or actual != match
                    for match in use.application.matches
                ):
                    raise ContractViolation("memory_application_changed")
                if search and any(
                    not any(
                        i.group == "ELIGIBLE"
                        and (i.product_id, i.shade_id) == (match.product_id, match.shade_id)
                        for i in search.items
                    )
                    for match in use.application.matches
                ):
                    raise ContractViolation("memory_application_changed")
            if (
                use.selection.key == "inventory.product"
                and execution.input.task.capability != "owned_look"
            ):
                raise ContractViolation("memory_application_changed")
            if use.application not in getattr(result.payload, "applied_memories", []):
                raise ContractViolation("memory_application_not_observed")
    if any(
        m not in [u.application for u in result.memory_use]
        for m in getattr(result.payload, "applied_memories", [])
    ):
        raise ContractViolation("unreported_memory_application")


def validate_specialist_result(execution: ExecutionEnvelope, result: SpecialistResult):
    _integrity(execution)
    if not isinstance(result, SpecialistResult):
        raise ContractViolation("typed_specialist_result_required")
    payload = result.payload
    if payload is not None:
        if type(payload) not in {ChatResponse, KnowledgeReply, TaskResult, OwnedLookResult}:
            raise ContractViolation("unsupported_native_result_type")
        checked = type(payload).model_validate(payload.model_dump())
        checked.__pydantic_private__ = deepcopy(payload.__pydantic_private__)
        payload = checked
    result = SpecialistResult.model_validate(
        {**result.model_dump(exclude={"payload"}), "payload": payload}
    )
    native = execution.request
    if (
        result.request_id,
        result.plan_id,
        result.plan_version,
        result.task_id,
        result.capability,
        result.operation,
        result.attempt,
        result.input_fingerprint,
        result.execution_scope_fingerprint,
        tuple(result.depends_on),
    ) != (
        native.request_id,
        native.plan_id,
        native.plan_version,
        native.task_id,
        native.capability,
        native.operation,
        native.attempt,
        native.input_fingerprint,
        native.execution_scope_fingerprint,
        tuple(native.depends_on),
    ) or fingerprint(result.inputs) != execution.input_fingerprint:
        raise ContractViolation("specialist_result_identity_mismatch")
    if json_value(result.bindings) != json_value(execution.input.bindings):
        raise ContractViolation("specialist_result_binding_changed")
    if result.status != _STATUS[result.outcome]:
        raise ContractViolation("specialist_result_status_mismatch")
    if result.outcome in {"fulfilled", "no_match"} and payload is None:
        raise ContractViolation("completed_result_without_payload")
    if result.outcome == "needs_input" and not result.missing_inputs:
        raise ContractViolation("missing_question_target")
    if result.outcome in {"error", "unsupported", "unknown", "partial", "skipped"} and not (
        result.reason or result.limitations
    ):
        raise ContractViolation("result_limitation_missing")
    if payload is not None:
        native_status = _native_status(payload)
        if result.status == "completed" and native_status != "completed":
            raise ContractViolation("incomplete_native_result_promoted")
        if isinstance(payload, (TaskResult, OwnedLookResult)):
            family = "compound" if isinstance(payload, TaskResult) else "owned_look"
            capability = "skin" if isinstance(payload, TaskResult) else "owned_look"
            if result.capability != capability:
                raise ContractViolation("native_result_capability_mismatch")
            if (
                result.family != family
                or (
                    payload.plan_id,
                    payload.plan_version,
                    payload.task_id,
                    payload.input_fingerprint,
                )
                != (result.plan_id, result.plan_version, result.task_id, result.source_fingerprint)
                or native_status != result.status
            ):
                raise ContractViolation("native_result_identity_mismatch")
        elif result.family != "independent":
            raise ContractViolation("native_result_family_mismatch")
        if isinstance(payload, KnowledgeReply) and result.capability != "knowledge":
            raise ContractViolation("native_result_capability_mismatch")
        if (
            isinstance(payload, ChatResponse)
            and result.outcome == "fulfilled"
            and (payload.style_status == "not_found")
        ):
            raise ContractViolation("native_result_outcome_mismatch")
    if result.coverage and result.coverage.scope_fingerprint != execution.input_fingerprint:
        raise ContractViolation("result_coverage_scope_changed")
    native_search = getattr(payload, "option_search", None)
    if result.coverage and native_search and result.coverage.native != native_search.checked_scope:
        raise ContractViolation("native_coverage_changed")
    assessment = result.product_assessment
    if assessment is not None:
        requirement = next(
            (
                c.value
                for c in execution.input.task.effective_conditions
                if c.field == "product_requirement"
            ),
            {},
        )
        if (
            assessment.status != result.status
            or assessment.requirement != ProductRequirement.model_validate(requirement)
        ):
            raise ContractViolation("product_assessment_changed")
    if result.outcome == "no_match" and (
        not result.coverage
        or not result.coverage.complete
        or not result.provenance
        or result.display.eligible
        or getattr(payload, "products", [])
    ):
        raise ContractViolation("unproven_no_match")
    _check_evidence(execution, result)
    _check_display(execution, result)
    _check_memory(execution, result)
    return ValidatedSpecialistResult(result, fingerprint(result))


async def execute_read(
    execution: ExecutionEnvelope,
    reader: Callable[[SpecialistTaskRequest, RequestBudget], Awaitable[SpecialistResult]],
) -> ValidatedSpecialistResult:
    """One explicit read attempt; internal model/read calls must use the same budget."""
    await guard_execution(execution)
    reservation = execution.budget.reserve(
        "specialist",
        task_id=execution.request.task_id,
        retry=execution.attempt > 1,
    )
    try:
        async with asyncio.timeout(execution.budget.remaining_seconds):
            result = await reader(execution.request.model_copy(deep=True), execution.budget)
    except BaseException:
        execution.budget.abandon(reservation)
        raise
    execution.budget.settle(reservation, CallUsage(0, 0, Decimal(0)))
    await guard_execution(execution)
    return validate_specialist_result(execution, result)
