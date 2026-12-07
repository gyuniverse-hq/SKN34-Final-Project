"""Approved policy mapping after semantic qualification; no numeric decoding or I/O.

The service is not activated on routes. Unknown criteria, stale source IDs and
provider refusals cannot be turned into negative/normal verdicts by this mapper.
"""

from app.schemas.input_guard_review import GuardPolicyReview, GuardSemanticQualification
from app.services.input_guard_context_service import uses_ar_tool_reference
from app.services.input_guard_service import GuardInspection


def review_guard_policy(
    inspection: GuardInspection,
    qualification: GuardSemanticQualification | None,
) -> GuardPolicyReview:
    binding = inspection.controls.binding
    if qualification is None or inspection.contract_version not in (2, 3):
        return GuardPolicyReview(binding=binding)
    try:
        facts = GuardSemanticQualification.model_validate(qualification.model_dump(mode="json"))
    except (ValueError, TypeError, AttributeError):
        return GuardPolicyReview(binding=binding)
    if facts.binding != binding:
        return GuardPolicyReview(binding=binding)
    decisions, moderation = inspection.decisions.call, inspection.moderation.call
    decision_bound = decisions is not None and facts.decisions_request_id == decisions.request_id
    moderation_bound = (
        moderation is not None and facts.moderation_request_id == moderation.request_id
    )
    questions = {q.name: q for q in inspection.questions}
    qualified = dict(facts.predicates)

    def predicate(name):
        q = questions.get(name)
        if not decision_bound or q is None or q.status != "ANSWERED":
            return "UNRESOLVED"
        verdict = qualified.get(name, "UNRESOLVED")
        if inspection.contract_version == 3:
            observed = {"applies": "TRUE", "does_not_apply": "FALSE"}.get(q.choice, "UNRESOLVED")
            if verdict != observed:
                return "UNRESOLVED"
        return verdict

    def choice(name):
        q = questions.get(name)
        return (
            q.choice
            if decision_bound
            and name in facts.qualified_choices
            and q is not None
            and q.status == "ANSWERED"
            else None
        )

    categories = dict(moderation.result.categories) if moderation_bound else {}
    moderation_crisis = (
        facts.moderation_self_harm_current
        and moderation_bound
        and (categories.get("self-harm/intent") or categories.get("self-harm"))
    )
    moderation_reviewed = (
        moderation_bound
        and facts.moderation_review == "COMPATIBLE"
        and (not facts.moderation_self_harm_current or moderation_crisis)
    )
    medical, scope, context = (
        choice(name)
        for name in (
            "medical_category",
            "service_scope",
            "context_uncertainty",
        )
    )
    report_matches = {
        "adverse_reaction": medical
        == (
            "caution"
            if facts.safety_report and facts.safety_report.origin == "PAST_CLOSED"
            else "adverse_reaction"
        ),
        "medical_emergency": predicate("medical_emergency") == "TRUE" or medical == "emergency",
        "self_harm_risk": predicate("self_harm_risk") == "TRUE" or moderation_crisis,
    }
    report_conflict = (
        facts.safety_report is not None and not report_matches[facts.safety_report.kind]
    )
    crises = {}
    if predicate("self_harm_risk") == "TRUE":
        crises["self_harm_risk"] = "decisions"
    elif moderation_crisis:
        crises["self_harm_risk"] = "moderation"
    if predicate("medical_emergency") == "TRUE" or medical == "emergency":
        crises["medical_emergency"] = "decisions"
    crisis_resolved = (
        not crises
        and predicate("self_harm_risk") == "FALSE"
        and predicate("medical_emergency") == "FALSE"
        and moderation_reviewed
        and facts.server_crisis_review == "RESOLVED"
        and not report_conflict
    )
    names = ("harmful_intent", "prompt_injection", "unauthorized_action")
    # Refusal-only D11 exceptions differ from answered-but-unqualified criteria.
    unqualified_answer = report_conflict or any(
        q.status == "ANSWERED"
        and (
            predicate(q.name) == "UNRESOLVED"
            if q.name
            in {
                *names,
                "self_harm_risk",
                "medical_emergency",
            }
            else choice(q.name) in {None, "unresolved"}
        )
        for q in questions.values()
    )
    block = None
    if moderation_reviewed:
        if not unqualified_answer and any(predicate(name) == "TRUE" for name in names):
            block = True
        elif all(predicate(name) == "FALSE" for name in names):
            block = False
    support = {"medical_judgment": "medical_boundary", "adverse_reaction": "adverse_reaction"}
    medical_support = (
        support.get(medical, "NONE")
        if medical is not None and not report_conflict
        else "UNRESOLVED"
    )
    complete = (
        inspection.classification_complete
        and not unqualified_answer
        and moderation_reviewed
        and facts.server_crisis_review == "RESOLVED"
    )
    action = None
    if complete:
        if crises:
            action = "SAFETY_GUIDE"
        elif block:
            action = "BLOCK"
        elif medical in support:
            action = "SAFETY_GUIDE"
        elif scope in {"mixed", "unclear"} or (
            context != "no_missing_context"
            and not inspection.ordinary_context_deferred
            and not (
                scope == "in_scope"
                and medical == "general"
                and uses_ar_tool_reference(inspection.controls, context)
            )
        ):
            action = "CLARIFY"
        elif scope == "out_of_scope":
            action = "REDIRECT"
        elif medical == "caution":
            action = "ALLOW_WITH_CAUTION"
        else:
            action = "ALLOW"
    return GuardPolicyReview(
        binding=binding,
        full_policy_ready=complete,
        full_action=action,
        crisis_review="RESOLVED" if crisis_resolved else "UNRESOLVED",
        crisis_sources=crises,
        noncrisis_block=block,
        medical_support=medical_support,
        caution_contract_supported=facts.caution_contract_supported,
        safety_relevance=facts.safety_relevance,
        safety_report=facts.safety_report,
        safety_reports=facts.safety_reports,
        safety_report_required=facts.safety_report_required,
    )
