"""State contract transformations only; G7 alone authorizes and commits their candidates."""

from copy import deepcopy
from dataclasses import replace
from uuid import uuid4

from pydantic import TypeAdapter, ValidationError

from app.schemas.catalog import OptionSearchResponse
from app.schemas.chat import ChatSessionState
from app.schemas.consultation_parent import ConsultationParent, ParentQuestion, ParentTask
from app.schemas.consultation_request import (
    CanonicalRequestState,
    ProductReference,
    QuestionTarget,
    ResultSnapshot,
    TaskSnapshot,
)
from app.schemas.consultation_state import (
    CheckpointEvidence,
    CompletionReadiness,
    CompletionReceipt,
    LegacyTaskInfo,
    MemoryFence,
    NextConversationState,
    ServerConversationState,
    StateReadResult,
    StateTransitionPlan,
    StoredConversationContextV2,
    StoredParentV2,
    StoredResultSnapshot,
    StoredTaskV2,
)
from app.schemas.consultation_task import ProductRequirement, TaskInputNeed
from app.schemas.conversation import (
    ConversationVersion,
    StoredConversationContext,
    StoredMemoryRef,
    StoredProductContext,
)
from app.schemas.supervisor import ScreenContext
from app.services.consultation_request_contract import (
    OPERATIONS,
    ContractViolation,
    _check_conditions,
    _effective,
)
from app.services.consultation_task_adapter import fingerprint
from app.services.conversation_context import _sanitize, read_context


class StateContractViolation(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _version(value):
    return TypeAdapter(ConversationVersion).validate_python(value, strict=True)


def _schema(raw):
    if not isinstance(raw, dict):
        raise StateContractViolation("invalid_state_shape")
    camel, snake = raw.get("schemaVersion", 1), raw.get("schema_version", 1)
    if "schemaVersion" in raw and "schema_version" in raw and camel != snake:
        raise StateContractViolation("conflicting_schema_versions")
    version = raw.get("schemaVersion", raw.get("schema_version", 1))
    if type(version) is not int or version not in {1, 2}:
        raise StateContractViolation("unsupported_state_version")
    return version


def _runtime_keys(value):
    if isinstance(value, dict):
        return any(
            str(key).replace("_", "").lower()
            in {
                "executionauthority",
                "executionhandle",
                "requestbudget",
                "checkactive",
                "memoryaccess",
                "principalkey",
            }
            or _runtime_keys(item)
            for key, item in value.items()
        )
    return isinstance(value, (list, tuple)) and any(_runtime_keys(item) for item in value)


def _memory_matches(epoch, refs, fence):
    return epoch == fence.epoch and all(
        fence.versions.get(str(ref.memory_id)) == ref.version for ref in refs
    )


def task_snapshot(task: StoredTaskV2) -> TaskSnapshot:
    return TaskSnapshot(
        task_id=task.task_id,
        capability=task.goal,
        operation=task.operation,
        conditions_known=True,
        conditions=task.conditions,
        requirements=task.requirements,
        references=task.bound_references,
        cleared_condition_fields=task.cleared_condition_fields,
        memory_needs=task.memory_needs,
        depends_on=tuple(task.depends_on),
        style_focus=task.style_focus,
        style_conditions=task.style_conditions,
        unresolved_requirements=task.unresolved_requirements,
    )


def task_contract_fingerprint(task: TaskSnapshot) -> str:
    """Separate from native scope_snapshot format 2 and from storage schema versions."""
    return fingerprint({"format": "request-contract-v1", "task": task.model_dump(mode="json")})


def _selected(context):
    product, style = context.product, context.style
    if not (product and product.selected_product_id or style):
        return None
    return ScreenContext(
        product_id=product.selected_product_id if product else None,
        option_id=product.selected_option_id if product else None,
        shade_id=product.selected_shade_id if product else None,
        look_id=style.look_id if style and style.kind == "catalog" else None,
        style_id=style.look_id if style and style.kind == "video" else None,
    )


def _public_v2(context):
    values = context.model_dump(
        mode="json",
        by_alias=True,
        exclude_none=True,
        exclude={
            "reference_results",
            "active_reference_snapshot_id",
            "selection_revision",
            "consultation_parent",
        },
    )
    values["schemaVersion"] = 1
    issues = []
    parent = context.consultation_parent
    if parent:
        try:
            tasks = [
                ParentTask.model_validate(
                    task.model_dump(
                        mode="json",
                        by_alias=False,
                        include=set(ParentTask.model_fields),
                    )
                )
                for task in parent.tasks
            ]
            values["consultationParent"] = ConsultationParent(
                **parent.model_dump(exclude={"schema_version", "tasks"}, by_alias=False),
                tasks=tasks,
            ).model_dump(mode="json", by_alias=True, exclude_none=True)
        except ValidationError:
            # A general v2 goal has no v1 goal code. Do not invent one or silently drop one task.
            issues.append("parent_not_representable_in_public_v1")
    projected = StoredConversationContext.model_validate(values).model_dump(
        mode="json",
        by_alias=True,
        exclude_none=True,
    )
    return _sanitize(projected), issues


def _v2_request_state(context, conversation_version):
    parent = context.consultation_parent
    tasks = {}
    memory_refs = {(str(ref.memory_id), ref.version) for ref in context.memory_refs}
    if parent:
        for task in parent.tasks:
            snapshot = task_snapshot(task)
            _check_conditions(snapshot.conditions)
            _effective(snapshot.conditions, snapshot.cleared_condition_fields)
            if any(
                c.origin == "approved_memory"
                and (c.source_ref, c.source_version) not in memory_refs
                for c in snapshot.conditions
            ):
                raise StateContractViolation("stored_memory_dependency_missing")
            if task.operation not in OPERATIONS[task.goal]:
                raise StateContractViolation("unsupported_stored_operation")
            if task_contract_fingerprint(snapshot) != task.contract_fingerprint:
                raise StateContractViolation("stored_task_contract_changed")
            if task.product_operation is not None and task.product_operation != task.operation:
                raise StateContractViolation("stored_product_operation_conflict")
            requirement = next(
                (c.value for c in task.conditions if c.field == "product_requirement"), None
            )
            if task.product_requirement is not None and (
                requirement is None
                or task.product_requirement != ProductRequirement.model_validate(requirement)
            ):
                raise StateContractViolation("stored_product_requirement_conflict")
            tasks[task.task_id] = task
        for task in parent.tasks:
            if len(set(task.depends_on)) != len(task.depends_on):
                raise StateContractViolation("stored_dependency_duplicate")
            if set(task.depends_on) - tasks.keys():
                raise StateContractViolation("stored_dependency_missing")
        active, visited = set(), set()

        def visit(task_id):
            if task_id in active:
                raise StateContractViolation("stored_dependency_cycle")
            if task_id in visited:
                return
            active.add(task_id)
            for dependency in tasks[task_id].depends_on:
                visit(dependency)
            active.remove(task_id)
            visited.add(task_id)

        for task_id in tasks:
            visit(task_id)
    for result in context.reference_results:
        task = tasks.get(result.source_task_id)
        if (
            parent is None
            or task is None
            or result.plan_id != parent.plan_id
            or result.source_task_version > task.version
            or result.origin_conversation_version > conversation_version
            or result.task_contract_fingerprint != task.contract_fingerprint
        ):
            raise StateContractViolation("stored_result_binding_changed")
        if result.display_unit == "task_result" and any(
            entity.task_id not in tasks for entity in result.entities
        ):
            raise StateContractViolation("stored_task_result_target_missing")
    if parent and parent.execution_state == "cancelled":
        return None, ["parent_cancelled_requires_explicit_control"]
    if any(task.status in {"cancelled", "superseded"} for task in tasks.values()):
        return None, ["inactive_task_requires_explicit_control"]
    questions = parent.pending_questions if parent else ()
    for question in questions:
        if (
            tasks[question.task_id].goal != question.goal
            or tasks[question.task_id].status != "waiting_user"
        ):
            raise StateContractViolation("stored_question_owner_changed")
    snapshots = tuple(
        ResultSnapshot.model_validate(
            snapshot.model_dump(
                include=set(ResultSnapshot.model_fields),
                by_alias=False,
            )
        )
        for snapshot in context.reference_results
    )
    return CanonicalRequestState(
        plan_id=parent.plan_id if parent else None,
        version=parent.version if parent else 1,
        tasks=tuple(task_snapshot(task) for task in tasks.values()),
        selected=_selected(context),
        selection_revision=context.selection_revision,
        result_snapshots=snapshots,
        pending_questions=tuple(
            QuestionTarget(
                task_id=q.task_id,
                input_key=q.input_key,
                need_id=q.need_id,
                parent_version=q.version,
                text=q.text,
                zone=q.zone,
            )
            for q in questions
        ),
    ), []


def read_compatible_state(raw: dict, *, conversation_version: int, memory_fence: MemoryFence):
    """Decode facts only. An incomplete legacy plan never becomes an empty/new executable plan."""
    _version(conversation_version)
    memory_fence = MemoryFence.model_validate(memory_fence.model_dump())
    try:
        version = _schema(raw)
        if _runtime_keys(raw):
            raise StateContractViolation("runtime_authority_in_stored_state")
        context = (
            read_context(deepcopy(raw))
            if version == 1
            else (StoredConversationContextV2.model_validate(deepcopy(raw)))
        )
    except (ValidationError, StateContractViolation) as exc:
        code = exc.code if isinstance(exc, StateContractViolation) else "invalid_stored_state"
        return StateReadResult("blocked", None, None, None, (code,))
    if not _memory_matches(context.memory_revocation_epoch, context.memory_refs, memory_fence):
        safe = {"schemaVersion": 1, "memoryRevocationEpoch": memory_fence.epoch}
        return StateReadResult("partial", read_context(safe), safe, None, ("memory_fence_changed",))
    issues, legacy = [], []
    if version == 1:
        parent = context.consultation_parent
        if parent and parent.tasks:
            for task in parent.tasks:
                operation = task.product_operation if task.goal == "product" else None
                legacy.append(LegacyTaskInfo(task.task_id, task.goal, operation))
                if operation is None:
                    issues.append(f"legacy_operation_unknown:{task.task_id}")
                issues.append(f"legacy_condition_and_output_provenance_unknown:{task.task_id}")
            request_state = None
        else:
            request_state = CanonicalRequestState(
                plan_id=parent.plan_id if parent else None,
                version=parent.version if parent else 1,
                selected=_selected(context),
            )
        if parent and parent.execution_state == "cancelled":
            request_state = None
            issues.append("parent_cancelled_requires_explicit_control")
        if context.product and context.product.historical_candidate_refs:
            issues.append("legacy_product_display_order_unconfirmed")
        public = _sanitize(deepcopy(raw))
    else:
        try:
            request_state, state_issues = _v2_request_state(context, conversation_version)
            public, projection_issues = _public_v2(context)
            issues.extend((*state_issues, *projection_issues))
        except (ValidationError, StateContractViolation, ContractViolation) as exc:
            code = (
                exc.code
                if isinstance(exc, (StateContractViolation, ContractViolation))
                else "invalid_v2_contract"
            )
            return StateReadResult("blocked", None, None, None, (code,))
    if _selected(context) is not None and (version == 1 or context.selection_revision is None):
        issues.append("selection_revision_unconfirmed")
    return StateReadResult(
        "partial" if issues else "complete",
        context,
        public,
        request_state,
        tuple(issues),
        tuple(legacy),
    )


def state_writing_enabled(settings):
    return (
        settings.unified_state_contract_enabled
        and settings.unified_consultation_enabled
        and settings.env in {"local", "test"}
    )


def bind_server_context(raw, request, owner_id, version, memory_fence, *, empty_restart=False):
    if _schema(raw) == 1:
        legacy = read_context(raw)
        if (version != 0 and not empty_restart) or any(
            (
                legacy.consultation_parent,
                legacy.compound,
                legacy.owned_look,
                legacy.product_style,
            )
        ):
            raise StateContractViolation("legacy_contract_migration_not_authorized")
    restored = read_compatible_state(
        raw,
        conversation_version=version,
        memory_fence=memory_fence,
    )
    if restored.request_state is None or set(restored.issues) - {"selection_revision_unconfirmed"}:
        raise StateContractViolation("stored_contract_requires_revalidation")
    return ServerConversationState(
        owner_id,
        request.conversation_id,
        request.request_id,
        version,
        uuid4(),
        deepcopy(raw),
        restored.request_state,
        memory_fence,
        fingerprint(raw),
        fingerprint(request.model_dump(mode="json")),
        fingerprint(restored.request_state),
        fingerprint(memory_fence),
    )


def bind_recommendation_evidence(server, evidence):
    """Bind a verified, request-local display record without persisting its contents."""
    checked = OptionSearchResponse.model_validate(evidence.model_dump(mode="json", by_alias=True))
    encoded = checked.model_dump_json(by_alias=True)
    return replace(
        server,
        recommendation_evidence_json=encoded,
        recommendation_evidence_fingerprint=fingerprint(encoded),
    )


def validate_server_context(server, request, principal_key):
    execution = request._g7_execution
    if (
        not isinstance(server, ServerConversationState)
        or execution is None
        or principal_key != "user:" + server.owner_id
        or request.conversation_id != server.conversation_id
        or request.expected_conversation_version != server.conversation_version
        or request.request_id != server.request_id
        or execution.owner_id != server.owner_id
        or execution.conversation_id != server.conversation_id
        or execution.request_id != server.request_id
        or fingerprint(server.raw) != server.raw_fingerprint
        or fingerprint(server.request_state) != server.state_fingerprint
        or fingerprint(server.memory_fence) != server.memory_fingerprint
        or fingerprint(request.model_dump(mode="json")) != server.request_fingerprint
        or (server.recommendation_evidence_json is None)
        != (server.recommendation_evidence_fingerprint is None)
        or server.recommendation_evidence_json is not None
        and fingerprint(server.recommendation_evidence_json)
        != server.recommendation_evidence_fingerprint
    ):
        raise StateContractViolation("stored_contract_scope_mismatch")


def stage_next_context(
    server,
    decision,
    results,
    response,
    *,
    plan_id,
    selection=None,
    pending_selection=None,
):
    """Keep validated meaning; no authority, model trace or inferred legacy ordering is stored."""
    base = (
        StoredConversationContextV2.model_validate(server.raw)
        if _schema(server.raw) == 2
        else read_context(server.raw)
    )
    values = base.model_dump(mode="json", by_alias=True)
    values["schemaVersion"] = 2
    context = StoredConversationContextV2.model_validate(values)
    previous = context.consultation_parent
    tasks = {t.task_id: t for t in previous.tasks} if previous else {}
    changed = {t.task_id: t for t in decision.new_tasks if t.capability != "general"}
    for change in decision.changes:
        if change.lifecycle.operation == "withdraw":
            tasks.pop(change.lifecycle.task_id, None)
        elif change.task is not None and change.task.capability != "general":
            changed[change.task.task_id] = change.task
    parent_version = (
        server.request_state.version + 1
        if previous is not None and (changed or decision.changes)
        else server.request_state.version
    )
    records = {item.result.task_id: item.result for item in results}
    refs = {(str(r.memory_id), r.version): r for r in context.memory_refs}
    for task_id, task in changed.items():
        record = records.get(task_id)
        if record is not None:
            from app.schemas.consultation_request import ValidatedTaskSpec

            task = ValidatedTaskSpec.model_validate(record.inputs["task"])
            for use in record.memory_use:
                ref = StoredMemoryRef(
                    memory_id=use.selection.memory_id,
                    version=use.selection.version,
                )
                refs[str(ref.memory_id), ref.version] = ref
        conditions = tuple(
            c.model_copy(update={"origin": "prior_user"}) if c.origin == "current_user" else c
            for c in task.conditions
        )
        for condition in conditions:
            if condition.origin != "approved_memory":
                continue
            if server.memory_fence.versions.get(condition.source_ref) != condition.source_version:
                raise StateContractViolation("stored_memory_dependency_changed")
            ref = StoredMemoryRef(
                memory_id=condition.source_ref,
                version=condition.source_version,
            )
            # A retained private input remains a dependency even without a successful product.
            refs[str(ref.memory_id), ref.version] = ref
        snapshot = TaskSnapshot.model_validate(
            {
                **task.model_dump(include=set(TaskSnapshot.model_fields)),
                "conditions": conditions,
            }
        )
        requirement = next(
            (c.value for c in conditions if c.field == "product_requirement"),
            None,
        )
        tasks[task_id] = StoredTaskV2(
            task_id=task_id,
            goal=task.capability,
            version=parent_version,
            status=("failed" if record.status == "skipped" else record.status)
            if record is not None
            else "pending",
            operation=task.operation,
            conditions=conditions,
            requirements=task.requirements,
            bound_references=task.references,
            cleared_condition_fields=task.cleared_condition_fields,
            memory_needs=task.memory_needs,
            depends_on=list(task.depends_on),
            style_focus=task.style_focus,
            style_conditions=task.style_conditions,
            unresolved_requirements=task.unresolved_requirements,
            product_operation=task.operation
            if task.operation in {"search", "detail", "compare"} and task.capability == "product"
            else None,
            product_requirement=(
                ProductRequirement.model_validate(requirement) if requirement else None
            ),
            contract_fingerprint=task_contract_fingerprint(snapshot),
            input_needs=list(record.missing_inputs) if record is not None else [],
        )
    if pending_selection is not None:
        task_id, question = pending_selection
        if (
            task_id not in changed
            or task_id in records
            or task_id not in tasks
            or tasks[task_id].goal != "product"
            or tasks[task_id].operation not in {"ingredient_check", "detail", "price"}
        ):
            raise StateContractViolation("pending_selection_scope_mismatch")
        tasks[task_id] = tasks[task_id].model_copy(
            update={
                "status": "waiting_user",
                "input_needs": [TaskInputNeed(key="selection", question=question)],
            }
        )
    questions = [
        q.model_copy(update={"version": parent_version})
        for q in (previous.pending_questions if previous else ())
        if q.task_id in tasks
        and q.task_id not in changed
        and tasks[q.task_id].status == "waiting_user"
    ]
    for task_id in changed:
        task = tasks[task_id]
        if task.status != "waiting_user":
            continue
        for need in task.input_needs:
            if need.key not in {"selection", "ownership", "situation", "consent"}:
                # Other input kinds remain recorded; this does not grant answer execution.
                continue
            questions.append(
                ParentQuestion(
                    task_id=task_id,
                    goal=task.goal,
                    version=parent_version,
                    text=need.question,
                    input_key=need.key,
                    need_id=need.need_id,
                    zone=need.zone,
                    recipe_version=need.recipe_version,
                    ownership_scope=need.ownership_scope,
                    comparison_price_basis=need.comparison_price_basis,
                    comparison_base_id=need.comparison_base_id,
                    comparison_choices=need.comparison_choices,
                )
            )
    parent = StoredParentV2(
        plan_id=plan_id,
        version=parent_version,
        tasks=list(tasks.values()),
        pending_questions=questions,
    )
    if selection is not None:
        selected, revision = selection
        matches = [
            ref
            for record in records.values()
            for ref in record.inputs["task"].get("references", [])
            if ref.get("selector") == "selected"
            and ref.get("revision") == revision
            and ref.get("entity", {}).get("product_id") == selected.product_id
            and ref.get("entity", {}).get("shade_id") == selected.shade_id
            and ref.get("entity", {}).get("option_id") == selected.option_id
        ]
        if (
            not matches
            or revision != (server.request_state.selection_revision or 0) + 1
            or server.request_state.selected is None
            or selected.product_id != server.request_state.selected.product_id
        ):
            raise StateContractViolation("answered_selection_not_verified")
        product = context.product or StoredProductContext()
        context.product = product.model_copy(
            update={
                "selected_product_id": selected.product_id,
                "selected_option_id": selected.option_id,
                "selected_shade_id": selected.shade_id,
            }
        )
        context.selection_revision = revision
    # A one-turn general explanation is finished; it never becomes a fake legacy goal.
    context.consultation_parent = parent
    context.memory_refs = list(refs.values())
    context.reference_results = tuple(
        snapshot
        for snapshot in context.reference_results
        if snapshot.source_task_id in tasks
        and snapshot.task_contract_fingerprint
        == tasks[snapshot.source_task_id].contract_fingerprint
    )
    products = [
        r
        for r in records.values()
        if r.capability == "product" and r.operation in {"search", "recommend_profile"}
    ]
    card_ids = [p.id for p in response.products]
    if len(products) == 1 and card_ids and len(card_ids) == len(set(card_ids)):
        record = products[0]
        native = record.payload.chat_context
        if (
            native is not None
            and [pid for pid in native.candidate_ids if pid in card_ids] == card_ids
            and response.option_search is not None
            and record.task_id in tasks
        ):
            task = tasks[record.task_id]
            snapshot = StoredResultSnapshot(
                snapshot_id=str(uuid4()),
                revision=parent_version,
                display_unit="product_card",
                entities=tuple(ProductReference(product_id=pid) for pid in card_ids),
                source_task_id=task.task_id,
                source_turn_id=server.turn_id,
                origin_conversation_version=server.conversation_version + 1,
                plan_id=plan_id,
                source_task_version=task.version,
                task_contract_fingerprint=task.contract_fingerprint,
            )
            context.reference_results = (*context.reference_results[-4:], snapshot)
            context.active_reference_snapshot_id = snapshot.snapshot_id
            context.product = StoredProductContext(
                selected_product_id=native.selected_product_id,
                selected_option_id=native.selected_option_id,
                filters=native.filters.model_dump(mode="json", by_alias=True),
                historical_candidate_refs=card_ids,
            )
    if context.active_reference_snapshot_id not in {
        s.snapshot_id for s in context.reference_results
    }:
        context.active_reference_snapshot_id = None
    if context.selection_revision is None and _selected(context) is not None:
        context.selection_revision = 1
    candidate = context.model_dump(mode="json", by_alias=True, exclude_none=True)
    restored = read_compatible_state(
        candidate,
        conversation_version=server.conversation_version + 1,
        memory_fence=server.memory_fence,
    )
    if (
        restored.status == "blocked"
        or restored.request_state is None
        or ("parent_not_representable_in_public_v1" in restored.issues)
    ):
        raise StateContractViolation("next_contract_not_restorable")
    return NextConversationState(
        server.owner_id,
        server.conversation_id,
        server.request_id,
        server.conversation_version,
        server.raw_fingerprint,
        context,
        fingerprint(candidate),
    )


def checked_next_context(candidate, raw):
    if (
        not isinstance(candidate, NextConversationState)
        or candidate.source_fingerprint != fingerprint(raw)
        or candidate.context_fingerprint
        != fingerprint(candidate.context.model_dump(mode="json", by_alias=True, exclude_none=True))
    ):
        raise StateContractViolation("next_contract_changed")
    return candidate.context.model_copy(deep=True)


def prepare_state_transition(
    original: dict, candidate: dict, *, conversation_version: int, memory_fence: MemoryFence
) -> StateTransitionPlan:
    """Validate a dry candidate and retain the exact original; never invoke a writer."""
    if _schema(original) != 1 or _schema(candidate) != 2:
        raise StateContractViolation("transition_requires_v1_and_explicit_v2_candidate")
    old = read_compatible_state(
        original, conversation_version=conversation_version, memory_fence=memory_fence
    )
    new = read_compatible_state(
        candidate, conversation_version=conversation_version, memory_fence=memory_fence
    )
    if old.context is None or "memory_fence_changed" in old.issues or new.status == "blocked":
        raise StateContractViolation("transition_state_not_validated")
    if new.request_state is None or new.public_context is None:
        raise StateContractViolation("transition_requires_complete_explicit_contract")
    if "parent_not_representable_in_public_v1" in new.issues:
        raise StateContractViolation("transition_requires_public_contract_decision")
    # A format migration may add operation/provenance, but cannot change existing public facts.
    old_normal = read_context(old.public_context).model_dump(
        mode="json", by_alias=True, exclude_none=True
    )
    if fingerprint(old_normal) != fingerprint(new.public_context):
        raise StateContractViolation("transition_changes_existing_state")
    return StateTransitionPlan(
        deepcopy(original),
        deepcopy(candidate),
        fingerprint(original),
        fingerprint(candidate),
        conversation_version,
        old.public_context != new.public_context,
    )


def rollback_candidate(plan: StateTransitionPlan, *, current: dict, current_version: int) -> dict:
    """Return data for a future guarded CAS only if no later turn/state update has happened."""
    _version(current_version)
    if (
        fingerprint(plan.original) != plan.original_fingerprint
        or fingerprint(plan.candidate) != plan.candidate_fingerprint
    ):
        raise StateContractViolation("transition_plan_changed")
    if current_version != plan.base_conversation_version + 1 or (
        fingerprint(current) != plan.candidate_fingerprint
    ):
        raise StateContractViolation("rollback_would_overwrite_newer_state")
    return deepcopy(plan.original)


def verify_completion_binding(
    receipt: CompletionReceipt,
    *,
    context: dict,
    owner_id: str,
    conversation_id,
    request_id,
    current_version: int,
    memory_fence: MemoryFence,
    now: int,
    checkpoint: CheckpointEvidence | None = None,
    session: ChatSessionState | None = None,
    session_owner: str | None = None,
) -> CompletionReadiness:
    """Cross-check server observations; neither a Redis CAS nor a checkpoint commits a G7 turn."""
    receipt = CompletionReceipt.model_validate(receipt.model_dump())
    _version(current_version)
    _version(now)
    memory_fence = MemoryFence.model_validate(memory_fence.model_dump())
    if receipt.status != "COMMITTED":
        raise StateContractViolation("turn_not_committed")
    if (
        receipt.owner_id != owner_id
        or receipt.conversation_id != conversation_id
        or receipt.request_id != request_id
        or receipt.turn_id is None
        or receipt.committed_version != receipt.base_version + 1
        or receipt.committed_version > current_version
        or receipt.context_fingerprint != fingerprint(context)
    ):
        raise StateContractViolation("committed_receipt_mismatch")
    if not _memory_matches(receipt.memory_epoch, receipt.memory_refs, memory_fence) or (
        receipt.memory_generation is not None
        and receipt.memory_generation != memory_fence.generation
    ):
        raise StateContractViolation("completion_memory_fence_changed")
    restored = read_compatible_state(
        context, conversation_version=receipt.committed_version, memory_fence=memory_fence
    )
    if "memory_fence_changed" in restored.issues:
        raise StateContractViolation("completion_memory_fence_changed")
    if restored.status == "blocked":
        raise StateContractViolation("completion_context_not_restorable")
    if receipt.checkpoint_id is not None:
        if (
            checkpoint is None
            or receipt.accepted_checkpoint_version != receipt.committed_version
            or (
                checkpoint.checkpoint_id,
                checkpoint.thread_id,
                checkpoint.request_id,
                checkpoint.execution_status,
            )
            != (receipt.checkpoint_id, receipt.thread_id, receipt.request_id, "done")
        ):
            raise StateContractViolation("checkpoint_not_bound_to_committed_turn")
    elif receipt.accepted_checkpoint_version is not None or checkpoint is not None:
        raise StateContractViolation("unaccepted_checkpoint")
    binding = receipt.session
    if binding is None or session is None:
        return CompletionReadiness(True, "unavailable", ("redis_capability_not_restored",))
    if (
        session_owner is None
        or session.owner != session_owner
        or session.owner_kind != "user"
        or session.conversation_id != receipt.conversation_id
        or session.last_request_id != receipt.request_id
        or (session.session_id, session.result_set_id, session.state_version)
        != (binding.session_id, binding.result_set_id, binding.state_version)
        or session.expires_at <= now
        or session.memory_epoch is not None
        and session.memory_epoch != memory_fence.epoch
        or session.memory_generation is not None
        and session.memory_generation != memory_fence.generation
        or receipt.memory_refs
        and (session.memory_epoch is None or session.memory_generation is None)
    ):
        return CompletionReadiness(True, "unavailable", ("redis_binding_expired_or_changed",))
    # Native repository token/TTL/owner/CAS checks remain mandatory; no token is minted here.
    return CompletionReadiness(True, "requires_native_authorization")
