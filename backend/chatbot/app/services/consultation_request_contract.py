"""Pure I-01A compilation of structured meaning plus server-owned context.

No natural-language classifier, model calls, memory reads, specialist dispatch or
state writes live here. A successful result is not permission to execute it.
"""

from app.schemas.consultation_parent import ConsultationChange
from app.schemas.consultation_request import (
    BoundReference,
    CanonicalRequestState,
    Condition,
    LookReference,
    NormalizedTaskChange,
    OutputRequirements,
    ProductReference,
    RecommendationInput,
    RequestEnvelope,
    ResultSetReference,
    SelectedReference,
    SemanticProposal,
    TaskDelta,
    TaskSnapshot,
    UnresolvedRequirement,
    ValidatedRequestDecision,
    ValidatedTaskSpec,
)
from app.schemas.consultation_task import ProductRequirement, ProductRequirementChange
from app.services.compound_consultation_service import normalized_ingredient
from app.services.product_search_contract import resolve_requirement

OPERATIONS = {
    "general": {"explain"},
    "product": {
        "search",
        "detail",
        "compare",
        "price",
        "ingredient_check",
        "ingredient_compare",
        "recommend_profile",
    },
    "knowledge": {"consult"},
    "style": {"search", "compare", "guide", "registered_products", "step", "advice"},
    "skin": {"consult"},
    "owned_look": {"recommend_missing", "refine_missing"},
}


class ContractViolation(ValueError):
    """Stable boundary rejection; caller may ask about the named field/target."""

    def __init__(self, code: str, target: str = ""):
        self.code = code
        self.target = target
        super().__init__(f"{code}: {target}" if target else code)


def _quote(quote, message):
    if not quote or not quote.strip() or quote not in message:
        raise ContractViolation("ungrounded_quote", quote)


def resolve_selection_answer(proposal, envelope, answer, selection):
    """Compile a server-resolved answer without changing the original canonical state."""
    decision = compile_request(proposal, envelope)
    if answer not in decision.question_changes or answer.operation != "answer":
        raise ContractViolation("invalid_question_target", answer.task_id)
    previous = next(t for t in envelope.state.tasks if t.task_id == answer.task_id)
    products = [r.entity for r in previous.references if r.entity.kind == "product"]
    if (
        answer.input_key != "selection"
        or answer.need_id is not None
        or previous.capability != "product"
        or previous.operation not in {"ingredient_check", "detail", "price"}
        or len(products) != 1
        or selection.product_id != products[0].product_id
        or not selection.shade_id
        or selection.option_id is not None
        and selection.option_id != products[0].option_id
        or envelope.state.selected is None
        or envelope.state.selected.product_id != selection.product_id
        or envelope.state.selection_revision is None
    ):
        raise ContractViolation("question_selection_scope_mismatch", answer.task_id)
    revision = envelope.state.selection_revision + 1
    state = CanonicalRequestState.model_validate(
        {
            **envelope.state.model_dump(),
            "selected": selection.model_dump(),
            "selection_revision": revision,
        }
    )
    updated = SemanticProposal.model_validate(
        {
            **proposal.model_dump(),
            "question_changes": [q.model_dump() for q in proposal.question_changes if q != answer],
            "changes": [
                *(c.model_dump() for c in proposal.changes),
                TaskDelta(
                    task_id=answer.task_id,
                    operation="update",
                    quote=answer.quote,
                    references=(SelectedReference(target="product", revision=revision),),
                ).model_dump(),
            ],
        }
    )
    result = RequestEnvelope(envelope.request, state)
    compile_request(updated, result)
    return updated, result


def prepare_selection_change(proposal, envelope):
    """Validate a choice request before any Catalog access; it is still not executable."""
    changes = [c for c in proposal.changes if c.selection_change is not None]
    if (
        len(changes) != 1
        or len(proposal.changes) != 1
        or proposal.new_tasks
        or proposal.question_changes
    ):
        raise ContractViolation("ambiguous_selection_change")
    delta = changes[0]
    choice = delta.selection_change
    if (
        delta.operation != "update"
        or delta.condition_changes
        or delta.requirement_changes
        or delta.references
        or delta.memory_needs is not None
        or delta.style_focus is not None
        or delta.style_conditions is not None
        or delta.unresolved_changes
        or delta.owned_changes
    ):
        raise ContractViolation("selection_change_field_conflict", delta.task_id)
    previous = next((t for t in envelope.state.tasks if t.task_id == delta.task_id), None)
    if previous is None:
        raise ContractViolation("task_missing", delta.task_id)
    if any(
        operation is not None and operation != previous.operation
        for operation in (delta.read_operation, delta.product_operation)
    ):
        raise ContractViolation("selection_change_field_conflict", delta.task_id)
    _quote(choice.quote, envelope.request.message)
    if choice.selection_revision != envelope.state.selection_revision:
        raise ContractViolation("selection_missing_or_stale", delta.task_id)
    cleaned = SemanticProposal.model_validate(
        {
            **proposal.model_dump(),
            "changes": (delta.model_copy(update={"selection_change": None}).model_dump(),),
        }
    )
    decision = compile_request(cleaned, envelope)
    task = decision.changes[0].task
    references = [r.entity for r in task.references if r.entity.kind == "product"]
    selected = envelope.state.selected
    if (
        task.capability != "product"
        or task.operation not in {"ingredient_check", "detail", "price"}
        or len(references) != 1
        or selected is None
        or references[0].product_id != selected.product_id
        or references[0].shade_id != selected.shade_id
        or references[0].option_id != selected.option_id
    ):
        raise ContractViolation("question_selection_scope_mismatch", delta.task_id)
    return cleaned, task, choice


def bind_selection_change(proposal, envelope, selection):
    """Bind the server's resolved choice through the existing selected-reference contract."""
    task = compile_request(proposal, envelope).changes[0].task
    if (
        selection.product_id != envelope.state.selected.product_id
        or not selection.shade_id
        or selection.product_id != task.references[0].entity.product_id
    ):
        raise ContractViolation("question_selection_scope_mismatch", task.task_id)
    revision = envelope.state.selection_revision + 1
    state = CanonicalRequestState.model_validate(
        {
            **envelope.state.model_dump(),
            "selected": selection.model_dump(),
            "selection_revision": revision,
        }
    )
    delta = proposal.changes[0].model_copy(
        update={
            "references": (SelectedReference(target="product", revision=revision),),
        }
    )
    updated = SemanticProposal.model_validate({**proposal.model_dump(), "changes": (delta,)})
    result = RequestEnvelope(envelope.request, state)
    compile_request(updated, result)
    return updated, result


def bind_reference(reference, state: CanonicalRequestState) -> BoundReference:
    """Resolve only canonical selection / explicit ordered snapshot, never hint IDs."""
    if isinstance(reference, SelectedReference):
        screen = state.selected
        if screen is None or reference.revision != state.selection_revision:
            raise ContractViolation("selection_missing_or_stale", reference.target)
        if reference.target == "product":
            if not screen.product_id:
                raise ContractViolation("selection_missing", "product")
            entity = ProductReference(
                product_id=screen.product_id, option_id=screen.option_id, shade_id=screen.shade_id
            )
        else:
            if screen.look_id and screen.style_id and screen.look_id != screen.style_id:
                raise ContractViolation("ambiguous_look_selection")
            look_id = screen.look_id or screen.style_id
            if not look_id:
                raise ContractViolation("selection_missing", "look")
            entity = LookReference(look_id=look_id, look_type="look" if screen.look_id else "style")
        return BoundReference(selector="selected", entity=entity, revision=reference.revision)
    snapshot = next(
        (s for s in state.result_snapshots if s.snapshot_id == reference.snapshot_id), None
    )
    if (
        snapshot is None
        or not snapshot.active
        or snapshot.revision != reference.revision
        or snapshot.display_unit != reference.display_unit
        or reference.position > len(snapshot.entities)
    ):
        raise ContractViolation("result_order_missing_or_stale", reference.snapshot_id)
    return BoundReference(
        selector="result_set",
        entity=snapshot.entities[reference.position - 1],
        revision=snapshot.revision,
        snapshot_id=snapshot.snapshot_id,
        display_unit=snapshot.display_unit,
        position=reference.position,
    )


def _rebind(reference, state):
    if reference.selector == "selected":
        if reference.entity.kind not in {"product", "look"}:
            raise ContractViolation("invalid_selection_kind")
        bound = bind_reference(
            SelectedReference(target=reference.entity.kind, revision=reference.revision), state
        )
    else:
        if not reference.snapshot_id or not reference.display_unit or reference.position is None:
            raise ContractViolation("incomplete_result_binding")
        bound = bind_reference(
            ResultSetReference(
                snapshot_id=reference.snapshot_id,
                revision=reference.revision,
                display_unit=reference.display_unit,
                position=reference.position,
            ),
            state,
        )
    if bound != reference:
        raise ContractViolation("reference_binding_changed")
    return bound


def _check_conditions(conditions):
    seen = set()
    for condition in conditions:
        origin = "user" if condition.origin.endswith("user") else condition.origin
        key = (condition.field, origin)
        if key in seen:
            raise ContractViolation("conflicting_conditions", condition.field)
        seen.add(key)
        if condition.field == "ingredient_conditions":
            ingredients = {}
            for item in condition.value:
                name = normalized_ingredient(item["ingredient_name"])
                if name in ingredients:
                    raise ContractViolation("conflicting_ingredient_conditions", name)
                ingredients[name] = item["operator"]


def _conditions(previous, cleared_fields, changes, envelope):
    # Preserve original provenance as prior context; never relabel it as current speech.
    conditions = [
        c.model_copy(update={"origin": "prior_user"}) if c.origin == "current_user" else c
        for c in previous
    ]
    _check_conditions(conditions)
    cleared = set(cleared_fields)
    seen = set()
    for change in changes:
        _quote(change.quote, envelope.request.message)
        if change.field in seen:
            raise ContractViolation("conflicting_field_changes", change.field)
        seen.add(change.field)
        if change.action == "unknown":
            raise ContractViolation("condition_needs_input", change.field)
        user = [c for c in conditions if c.field == change.field and c.origin.endswith("user")]
        if change.action == "keep":
            if not any(c.field == change.field for c in conditions) or change.field in cleared:
                raise ContractViolation("condition_missing", change.field)
            continue
        if change.action == "set":
            if any(c.strength == "required" for c in user) and change.strength != "required":
                raise ContractViolation("required_condition_downgrade", change.field)
            value = change.value
            if change.field == "product_requirement":
                # Reuse the existing exact-quote and narrow name-term validation.
                native = ProductRequirementChange(operation="set", quote=change.quote, **value)
                requirement, unresolved = resolve_requirement(
                    None, native, envelope.request.message
                )
                if unresolved:
                    raise ContractViolation("product_requirement_needs_input")
                value = requirement.model_dump(mode="json", exclude_none=True)
            conditions = [c for c in conditions if c not in user]
            cleared.discard(change.field)
            conditions.append(
                Condition(
                    field=change.field,
                    value=value,
                    origin="current_user",
                    strength=change.strength,
                    source_ref=str(envelope.request.request_id or "current_request"),
                    source_quote=change.quote,
                )
            )
        else:  # Suppress this field, including advisory fallback, but retain non-user evidence.
            if not any(c.field == change.field for c in conditions):
                raise ContractViolation("condition_missing", change.field)
            conditions = [c for c in conditions if c not in user]
            cleared.add(change.field)
    _check_conditions(conditions)
    return tuple(conditions), tuple(sorted(cleared))


def _requirements(previous, changes, message):
    values = previous.model_dump()
    seen = set()
    for change in changes:
        _quote(change.quote, message)
        if change.field in seen:
            raise ContractViolation("conflicting_requirement_changes", change.field)
        seen.add(change.field)
        values[change.field] = change.value
    return OutputRequirements(**values)


def _effective(conditions, cleared_fields):
    # All provenance is retained; only the highest-priority value is the input constraint.
    priority = {"current_user": 3, "prior_user": 3, "approved_memory": 2, "knowledge_proposal": 1}
    chosen = {}
    for condition in conditions:
        if condition.field in cleared_fields:
            continue
        previous = chosen.get(condition.field)
        if previous is None or priority[condition.origin] > priority[previous.origin]:
            chosen[condition.field] = condition
    effective = tuple(chosen.values())
    values = {c.field: c.value for c in effective}
    ingredients = {
        normalized_ingredient(i["ingredient_name"]): i["operator"]
        for i in values.get("ingredient_conditions", [])
    }
    if values.get("fragrance_free") and ingredients.get("향료") == "includes":
        fragrance = chosen["fragrance_free"]
        ingredient = chosen["ingredient_conditions"]
        if fragrance.origin == "knowledge_proposal" and ingredient.origin.endswith("user"):
            del chosen["fragrance_free"]
        elif ingredient.origin == "knowledge_proposal" and fragrance.origin.endswith("user"):
            del chosen["ingredient_conditions"]
        else:
            raise ContractViolation("conflicting_ingredient_conditions", "fragrance_free")
    return tuple(chosen.values())


def _task(snapshot, quotes, state, *, owned_changes=()):
    operation = snapshot.operation
    if operation is None:
        raise ContractViolation("legacy_operation_unknown", snapshot.task_id)
    if not snapshot.conditions_known:
        raise ContractViolation("legacy_conditions_unknown", snapshot.task_id)
    if operation not in OPERATIONS[snapshot.capability]:
        raise ContractViolation("unsupported_capability_operation", snapshot.task_id)
    if owned_changes and snapshot.capability != "owned_look":
        raise ContractViolation("unexpected_owned_changes", snapshot.task_id)
    if len({c.zone for c in owned_changes}) != len(owned_changes):
        raise ContractViolation("conflicting_owned_changes", snapshot.task_id)
    if snapshot.style_focus is not None and (
        snapshot.capability != "style" or snapshot.style_focus.operation != operation
    ):
        raise ContractViolation("style_focus_operation_mismatch", snapshot.task_id)
    if snapshot.style_conditions is not None:
        if (snapshot.capability, operation) != ("style", "search"):
            raise ContractViolation("unexpected_style_search_conditions", snapshot.task_id)
        slots = [c.slot for c in snapshot.style_conditions]
        if len(set(slots)) != len(slots):
            raise ContractViolation("conflicting_style_conditions", snapshot.task_id)
    _check_conditions(snapshot.conditions)
    effective = _effective(snapshot.conditions, snapshot.cleared_condition_fields)
    values = {c.field: c.value for c in effective}
    if values.get("product_type") and values.get("category") not in {None, "base"}:
        raise ContractViolation("base_product_category_conflict", snapshot.task_id)
    ids = [r.requirement_id for r in snapshot.unresolved_requirements]
    if len(set(ids)) != len(ids):
        raise ContractViolation("duplicate_unresolved_requirement", snapshot.task_id)
    references = tuple(_rebind(ref, state) for ref in snapshot.references)
    if len(set(ref.model_dump_json() for ref in references)) != len(references):
        raise ContractViolation("duplicate_reference", snapshot.task_id)
    products = [r for r in references if r.entity.kind == "product"]
    looks = [r for r in references if r.entity.kind == "look"]
    if snapshot.capability == "product":
        count = {
            "detail": 1,
            "price": 1,
            "ingredient_check": 1,
            "compare": 2,
            "ingredient_compare": 2,
        }.get(operation)
        if count and len(products) != count:
            raise ContractViolation("product_reference_required", snapshot.task_id)
        identities = {
            (r.entity.product_id, r.entity.option_id, r.entity.shade_id) for r in products
        }
        if count == 2 and len(identities) != 2:
            raise ContractViolation("duplicate_comparison_entity", snapshot.task_id)
    if (
        snapshot.capability in {"style", "owned_look"}
        and operation not in {"search", "compare"}
        and len(looks) != 1
    ):
        raise ContractViolation("look_reference_required", snapshot.task_id)
    if (
        snapshot.capability == "style"
        and operation == "compare"
        and len({(r.entity.look_id, r.entity.look_type) for r in looks}) != 2
    ):
        raise ContractViolation("look_reference_required", snapshot.task_id)
    if len({m.key for m in snapshot.memory_needs}) != len(snapshot.memory_needs):
        raise ContractViolation("duplicate_memory_need", snapshot.task_id)
    recommendation = operation == "recommend_profile" or snapshot.capability == "skin"
    for need in snapshot.memory_needs:
        if need.key == "inventory.product" and snapshot.capability != "owned_look":
            raise ContractViolation("unsupported_memory_need", snapshot.task_id)
        if need.key == "skin.type" and not recommendation:
            raise ContractViolation("unsupported_memory_need", snapshot.task_id)
        if need.key == "makeup.color" and (
            (snapshot.capability, operation) != ("product", "search")
            or not snapshot.requirements.include_products
            or values.get("category") != need.area
        ):
            raise ContractViolation("unsupported_memory_need", snapshot.task_id)
    recommendation_input = None
    if recommendation and snapshot.requirements.include_products:
        values = {c.field: c for c in effective}
        skin = values.get("skin_type")
        known_skin = skin if skin and skin.value != "unknown" else None
        pending = next((m for m in snapshot.memory_needs if m.key == "skin.type"), None)
        if known_skin:
            pending = None
        goals = tuple(values["skin_goals"].value) if "skin_goals" in values else ()
        if not goals and known_skin is None and pending is None:
            raise ContractViolation("recommendation_input_missing", snapshot.task_id)
        # A knowledge suggestion is not an approved profile or an explicit user goal.
        if any(
            values[f].origin == "knowledge_proposal"
            for f in ("skin_type", "skin_goals")
            if f in values
        ):
            raise ContractViolation("unverified_profile_input", snapshot.task_id)
        requirement = values.get("product_requirement")
        recommendation_input = RecommendationInput(
            goals=goals,
            skin_type=known_skin.value if known_skin else None,
            skin_type_source=("approved_memory" if skin.origin == "approved_memory" else "user")
            if known_skin
            else None,
            pending_memory=pending,
            product_requirement=ProductRequirement.model_validate(requirement.value)
            if requirement
            else None,
        )
    return ValidatedTaskSpec(
        **snapshot.model_dump(exclude={"references"}),
        references=references,
        source_quotes=quotes,
        effective_conditions=effective,
        recommendation_verification="required" if recommendation_input else "not_required",
        knowledge_for_recommendation="as_needed" if recommendation_input else "not_required",
        recommendation_input=recommendation_input,
        owned_changes=owned_changes,
    )


def _dependencies(tasks):
    if len(tasks) > 5:
        raise ContractViolation("task_limit")
    active, visited = set(), set()

    def visit(task_id):
        if task_id in active:
            raise ContractViolation("dependency_cycle", task_id)
        if task_id in visited:
            return
        active.add(task_id)
        dependencies = tasks[task_id].depends_on
        if len(set(dependencies)) != len(dependencies):
            raise ContractViolation("duplicate_dependency", task_id)
        for dependency in dependencies:
            if dependency not in tasks:
                raise ContractViolation("dependency_missing_or_withdrawn", dependency)
            visit(dependency)
        active.remove(task_id)
        visited.add(task_id)

    for task_id in tasks:
        visit(task_id)


def resolve_task_memory_input(task, condition, state):
    """Bind a server-selected profile after meaning validation; never a model condition delta."""
    condition = Condition.model_validate(
        condition.model_dump() if isinstance(condition, Condition) else condition
    )
    profile = task.recommendation_input
    if (
        condition.origin != "approved_memory"
        or condition.field != "skin_type"
        or not profile
        or not profile.pending_memory
        or "skin_type" in task.cleared_condition_fields
    ):
        raise ContractViolation("unexpected_memory_input", task.task_id)
    values = task.model_dump(include=set(TaskSnapshot.model_fields))
    values["conditions"] = [*values["conditions"], condition.model_dump()]
    return _task(TaskSnapshot.model_validate(values), task.source_quotes, state)


def compile_request(
    proposal: SemanticProposal,
    envelope: RequestEnvelope,
) -> ValidatedRequestDecision:
    """Atomically validate structured meaning. Never mutate canonical or persisted state."""
    # Revalidate/deep-copy even already-built Pydantic instances (model_copy bypasses validation).
    proposal = SemanticProposal.model_validate(proposal.model_dump())
    state = CanonicalRequestState.model_validate(envelope.state.model_dump())
    envelope = RequestEnvelope(request=envelope.request, state=state)
    if envelope.request.request_type == "ar_command":
        raise ContractViolation("ar_execution_out_of_scope")
    if proposal.mode == "direct":
        if proposal.device_report is not None:
            _quote(proposal.device_report.quote, envelope.request.message)
        if proposal.recommendation_reason is not None:
            _quote(proposal.recommendation_reason.quote, envelope.request.message)
        return ValidatedRequestDecision(
            mode="direct",
            answer=proposal.answer,
            device_report=proposal.device_report.kind if proposal.device_report else None,
            recommendation_reason=proposal.recommendation_reason is not None,
            request_id=envelope.request.request_id,
            plan_id=state.plan_id,
            version=state.version if state.plan_id else None,
        )
    if state.plan_id is not None:
        if (proposal.plan_id, proposal.version) != (state.plan_id, state.version):
            raise ContractViolation("stale_plan")
    elif proposal.plan_id is not None or proposal.version is not None:
        raise ContractViolation("unknown_plan")
    tasks = {t.task_id: t for t in state.tasks}
    new_tasks, normalized, seen = [], [], set()
    for new in proposal.new_tasks:
        if new.task_id in tasks or new.task_id in seen:
            raise ContractViolation("duplicate_task", new.task_id)
        seen.add(new.task_id)
        for quote in new.source_quotes:
            _quote(quote, envelope.request.message)
        for change in new.owned_changes:
            _quote(change.quote, envelope.request.message)
        for condition in new.style_conditions or ():
            _quote(condition.value, envelope.request.message)
        for requirement in new.unresolved_requirements:
            _quote(requirement.quote, envelope.request.message)
        if any(c.action != "set" for c in new.conditions):
            raise ContractViolation("new_task_requires_set", new.task_id)
        conditions, cleared = _conditions((), (), new.conditions, envelope)
        quotes = tuple(
            dict.fromkeys(
                (
                    *new.source_quotes,
                    *(c.quote for c in new.conditions),
                    *(r.quote for r in new.requirements),
                    *(r.quote for r in new.unresolved_requirements),
                )
            )
        )
        task = _task(
            TaskSnapshot(
                task_id=new.task_id,
                capability=new.capability,
                operation=new.operation,
                conditions_known=True,
                conditions=conditions,
                cleared_condition_fields=cleared,
                requirements=_requirements(
                    OutputRequirements(), new.requirements, envelope.request.message
                ),
                references=tuple(bind_reference(ref, state) for ref in new.references),
                memory_needs=new.memory_needs,
                depends_on=new.depends_on,
                style_focus=new.style_focus,
                style_conditions=new.style_conditions,
                unresolved_requirements=new.unresolved_requirements,
            ),
            quotes,
            state,
            owned_changes=new.owned_changes,
        )
        new_tasks.append(task)
        tasks[new.task_id] = task
    changed = set()
    for delta in proposal.changes:
        if delta.selection_change is not None:
            raise ContractViolation("selection_change_requires_server_resolution", delta.task_id)
        if delta.task_id in changed or delta.task_id in seen:
            raise ContractViolation("conflicting_task_changes", delta.task_id)
        changed.add(delta.task_id)
        previous = tasks.get(delta.task_id)
        if previous is None:
            raise ContractViolation("task_missing", delta.task_id)
        _quote(delta.quote, envelope.request.message)
        for change in delta.owned_changes:
            _quote(change.quote, envelope.request.message)
        fields = bool(
            delta.read_operation
            or delta.product_operation
            or delta.condition_changes
            or delta.requirement_changes
            or delta.references
            or delta.memory_needs is not None
            or delta.style_focus is not None
            or delta.style_conditions is not None
            or delta.unresolved_changes
            or delta.owned_changes
        )
        lifecycle = ConsultationChange.model_validate(
            delta.model_dump(
                include={
                    "task_id",
                    "operation",
                    "quote",
                    "product_operation",
                }
            )
        )
        if delta.operation != "update":
            if fields:
                raise ContractViolation("lifecycle_field_conflict", delta.task_id)
            normalized.append(NormalizedTaskChange(lifecycle=lifecycle))
            if delta.operation == "withdraw":
                del tasks[delta.task_id]
            continue
        # An absent legacy operation is not inferred from goal, filters or the utterance.
        if previous.operation is None:
            raise ContractViolation("legacy_operation_unknown", delta.task_id)
        operation = delta.read_operation or previous.operation
        unresolved = {r.requirement_id: r for r in previous.unresolved_requirements}
        changed_requirements = set()
        for change in delta.unresolved_changes:
            _quote(change.quote, envelope.request.message)
            if change.requirement_id in changed_requirements:
                raise ContractViolation("conflicting_unresolved_changes", change.requirement_id)
            changed_requirements.add(change.requirement_id)
            if change.action == "set":
                unresolved[change.requirement_id] = UnresolvedRequirement(
                    requirement_id=change.requirement_id,
                    text=change.text,
                    quote=change.quote,
                )
            elif change.requirement_id not in unresolved:
                raise ContractViolation("unresolved_requirement_missing", change.requirement_id)
            elif change.action == "clear":
                del unresolved[change.requirement_id]
        for condition in delta.style_conditions or ():
            _quote(condition.value, envelope.request.message)
        if delta.product_operation is not None and delta.product_operation != operation:
            raise ContractViolation("legacy_operation_conflict", delta.task_id)
        conditions, cleared = _conditions(
            previous.conditions,
            previous.cleared_condition_fields,
            delta.condition_changes,
            envelope,
        )
        quotes = tuple(
            dict.fromkeys(
                (
                    delta.quote,
                    *(c.quote for c in delta.condition_changes),
                    *(r.quote for r in delta.requirement_changes),
                )
            )
        )
        task = _task(
            TaskSnapshot(
                **previous.model_dump(
                    exclude={
                        "operation",
                        "conditions",
                        "cleared_condition_fields",
                        "requirements",
                        "references",
                        "memory_needs",
                        "style_focus",
                        "style_conditions",
                        "unresolved_requirements",
                    }
                ),
                operation=operation,
                conditions=conditions,
                cleared_condition_fields=cleared,
                requirements=_requirements(
                    previous.requirements, delta.requirement_changes, envelope.request.message
                ),
                references=tuple(bind_reference(ref, state) for ref in delta.references)
                if delta.references
                else previous.references,
                memory_needs=delta.memory_needs
                if delta.memory_needs is not None
                else previous.memory_needs,
                style_focus=delta.style_focus
                if delta.style_focus is not None or operation != previous.operation
                else previous.style_focus,
                style_conditions=delta.style_conditions
                if delta.style_conditions is not None or operation != previous.operation
                else previous.style_conditions,
                unresolved_requirements=tuple(unresolved.values()),
            ),
            quotes,
            state,
            owned_changes=delta.owned_changes,
        )
        tasks[delta.task_id] = task
        normalized.append(NormalizedTaskChange(lifecycle=lifecycle, task=task))
    question_keys = set()
    for answer in proposal.question_changes:
        key = (answer.task_id, answer.input_key, answer.need_id)
        matches = [q for q in state.pending_questions if (q.task_id, q.input_key, q.need_id) == key]
        if key in question_keys or len(matches) != 1 or answer.task_id not in tasks:
            raise ContractViolation("invalid_question_target", answer.task_id)
        if any(c.lifecycle.task_id == answer.task_id for c in normalized):
            raise ContractViolation("conflicting_task_and_question_changes", answer.task_id)
        question_keys.add(key)
        _quote(answer.quote, envelope.request.message)
    _dependencies(tasks)
    return ValidatedRequestDecision(
        mode="tasks",
        request_id=envelope.request.request_id,
        plan_id=state.plan_id,
        version=state.version if state.plan_id else None,
        new_tasks=tuple(new_tasks),
        changes=tuple(normalized),
        question_changes=proposal.question_changes,
    )
