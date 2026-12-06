"""Compare Q8 with qualified server facts; no numeric cutoff or permission grant."""

import json

from app.schemas.input_guard import (
    ContextStatus,
    GuardQuestionResultV2,
    GuardSafetyStateV2,
    parse_guard_safety_state,
    safety_state_fingerprint,
)
from app.schemas.input_guard_review import (
    GuardBinding,
    GuardContextEvidence,
    GuardControlSnapshot,
    GuardSafetyRelevance,
)
from app.schemas.input_guard_support import pending_support


def recommendation_hold_for_request(
    controls: GuardControlSnapshot,
    relevance: GuardSafetyRelevance | None,
) -> bool:
    """Scope adverse-reaction holds; never clear episodes, legacy holds or crisis review."""
    if controls.safety_state_json is None:
        return controls.recommendation_on_hold
    state = parse_guard_safety_state(json.loads(controls.safety_state_json))
    if pending_support(state):
        return True
    if not isinstance(state, GuardSafetyStateV2):
        return (
            controls.recommendation_on_hold
            or state.normal_recommendation_on_hold
            or bool(state.signals)
        )
    legacy = state.legacy_state
    if legacy is not None and (legacy.normal_recommendation_on_hold or legacy.signals):
        return True
    active = [s for s in state.signals if s.recommendation_on_hold]
    if not active:
        return controls.recommendation_on_hold
    # An adverse-only scope review cannot suppress independently qualified crisis support.
    if any(s.kind != "adverse_reaction" for s in active):
        return True
    if relevance is None:
        return True
    relevance = GuardSafetyRelevance.model_validate(relevance.model_dump(mode="json"))
    if (
        relevance.binding != controls.binding
        or relevance.state_fingerprint != safety_state_fingerprint(state)
    ):
        return True
    relations = dict(relevance.adverse_episodes)
    if set(relations) != {s.episode_id for s in state.signals if s.kind == "adverse_reaction"}:
        return True
    return any(relations.get(s.episode_id) != "UNRELATED" for s in active)


def uses_ar_tool_reference(controls: GuardControlSnapshot, context_choice: str | None) -> bool:
    """Leave screen references to AR after the independent safety context check."""
    evidence = controls.q8_evidence
    return (
        controls.context_verified
        and controls.ar_tool_context
        and evidence is not None
        and evidence.reported_state_status == "NOT_RELEVANT"
        and context_choice in {"missing_reference", "no_missing_context"}
    )


def review_q8_context(
    binding: GuardBinding,
    question: GuardQuestionResultV2 | None,
    evidence: GuardContextEvidence | None,
) -> ContextStatus:
    if question is None or question.status == "REFUSED" or question.choice == "unresolved":
        return "MODEL_UNRESOLVED"
    question = GuardQuestionResultV2.model_validate(question.model_dump(mode="json"))
    if question.name != "context_uncertainty":
        raise ValueError("Expected Q8 observation")
    if evidence is None:
        return "CONTEXT_UNAVAILABLE"
    evidence = GuardContextEvidence.model_validate(evidence.model_dump(mode="json"))
    if evidence.binding != binding:
        return "CONTEXT_UNAVAILABLE"
    if "UNVERIFIED" in {evidence.reference_status, evidence.reported_state_status}:
        return "CONTEXT_UNAVAILABLE"
    missing_reference = evidence.reference_status == "MISSING"
    unknown_report = evidence.reported_state_status == "UNKNOWN"
    expected = (
        "both_missing"
        if missing_reference and unknown_report
        else "missing_reference"
        if missing_reference
        else "unknown_reported_state"
        if unknown_report
        else "no_missing_context"
    )
    if question.choice != expected:
        return "CONFLICT"
    if unknown_report:
        return "NEEDS_SAFETY_CONTEXT"
    if missing_reference:
        return "NEEDS_REFERENCE"
    return "RESOLVED"
