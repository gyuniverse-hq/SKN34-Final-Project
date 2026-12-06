"""Server-internal qualification ports, never client assertions or risk thresholds."""

import json
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import ConfigDict, Field, StrictBool, model_validator

from app.schemas.input_guard import (
    Fingerprint,
    GuardModel,
    GuardQuestionResult,
    GuardQuestionResultV2,
    GuardQuestionResultV3,
    GuardSafetySignalV2,
    GuardSafetyState,
    GuardSafetyStateV2,
    VersionName,
    parse_guard_safety_state,
    safety_state_fingerprint,
)

CrisisKind = Literal["medical_emergency", "self_harm_risk"]
GuardAction = Literal[
    "ALLOW",
    "ALLOW_WITH_CAUTION",
    "BLOCK",
    "CLARIFY",
    "REDIRECT",
    "SAFETY_GUIDE",
    "UNAVAILABLE",
]
SupportKind = Literal[
    "medical_emergency",
    "self_harm_risk",
    "medical_boundary",
    "adverse_reaction",
    "medical_caution_unsupported",
]


class GuardQuestionObservation(GuardQuestionResult):
    """A policy engine may read observations but cannot overwrite provider refusals."""

    model_config = ConfigDict(frozen=True)


class GuardQuestionObservationV2(GuardQuestionResultV2):
    model_config = ConfigDict(frozen=True)


class GuardQuestionObservationV3(GuardQuestionResultV3):
    model_config = ConfigDict(frozen=True)


class GuardBinding(GuardModel):
    model_config = ConfigDict(frozen=True)

    owner_id: str = Field(strict=True, min_length=1, max_length=128)
    request_id: UUID
    scope_kind: Literal["conversation", "session"]
    scope_id: UUID
    input_fingerprint: Fingerprint
    context_fingerprint: Fingerprint
    policy_version: VersionName
    question_version: VersionName


class GuardContextEvidence(GuardModel):
    """Server qualification port, not a client DTO or proof issued by a model.

    The caller must establish relevance, source, owner, freshness and revocation.
    Counts, fixture assertions and a stored signal alone cannot qualify either axis.
    UNVERIFIED remains so until the corresponding server adapter is implemented.
    """

    model_config = ConfigDict(frozen=True)
    binding: GuardBinding
    reference_status: Literal["NOT_REQUIRED", "AVAILABLE", "MISSING", "UNVERIFIED"] = "UNVERIFIED"
    reported_state_status: Literal[
        "NOT_RELEVANT",
        "KNOWN",
        "UNKNOWN",
        "UNVERIFIED",
    ] = "UNVERIFIED"


class GuardSafetyRelevance(GuardModel):
    """Qualified current-request relations, not a model/client assertion or timer."""

    model_config = ConfigDict(frozen=True)
    binding: GuardBinding
    state_fingerprint: Fingerprint
    adverse_episodes: tuple[tuple[UUID, Literal["RELATED", "UNRELATED", "UNVERIFIED"]], ...] = ()

    @model_validator(mode="after")
    def unique_relations(self):
        if len({key for key, _ in self.adverse_episodes}) != len(self.adverse_episodes):
            raise ValueError("Duplicate episode relevance")
        return self


class GuardQualifiedSafetyReport(GuardModel):
    """An approved policy engine's minimal report qualification, never raw provider text."""

    model_config = ConfigDict(frozen=True)
    kind: Literal["adverse_reaction", "medical_emergency", "self_harm_risk"]
    origin: Literal["RECENT", "PAST_CLOSED", "UNVERIFIED"]
    reported_state: Literal["ONGOING", "UNKNOWN", "USER_REPORTS_NONE"]
    episode_id: UUID | None = None


class GuardSafetyMutation(GuardModel):
    """Internal write capability tied to a qualified resolution and state preimage.

    The repository revalidates execution/receipt binding under the completion lock.
    This schema does not qualify a model score or grant client access.
    """

    model_config = ConfigDict(frozen=True)
    binding: GuardBinding
    previous_state_fingerprint: Fingerprint
    report: GuardQualifiedSafetyReport
    basis: Literal["MEDICAL_SUPPORT", "CRISIS_SUPPORT", "PAST_CAUTION"]

    @model_validator(mode="after")
    def qualified_basis(self):
        report = self.report
        if self.basis == "PAST_CAUTION":
            valid = (
                report.kind == "adverse_reaction"
                and report.origin == "PAST_CLOSED"
                and report.reported_state == "USER_REPORTS_NONE"
            )
        elif self.basis == "MEDICAL_SUPPORT":
            valid = report.kind == "adverse_reaction" and report.origin != "PAST_CLOSED"
        else:
            valid = report.kind in {"medical_emergency", "self_harm_risk"}
        if not valid:
            raise ValueError("Safety mutation does not match its qualified basis")
        return self

    def apply(
        self,
        previous: GuardSafetyState | GuardSafetyStateV2,
        reported_at: datetime,
    ) -> GuardSafetyStateV2:
        previous = parse_guard_safety_state(previous.model_dump(mode="json"))
        if safety_state_fingerprint(previous) != self.previous_state_fingerprint:
            raise ValueError("Safety state changed before completion")
        if isinstance(previous, GuardSafetyStateV2):
            result = previous.model_copy(deep=True)
        else:
            result = GuardSafetyStateV2(
                legacy_state=previous
                if previous.signals or previous.normal_recommendation_on_hold
                else None,
            )
        episode_id = self.report.episode_id or self.binding.request_id
        existing = next(
            (s for s in result.signals if (s.kind, s.episode_id) == (self.report.kind, episode_id)),
            None,
        )
        if existing is None and episode_id != self.binding.request_id:
            raise ValueError("New episode must originate at the completing request")
        if existing is not None and existing.origin != self.report.origin:
            raise ValueError("Episode origin cannot be rewritten to release a hold")
        signal = GuardSafetySignalV2(
            kind=self.report.kind,
            origin=self.report.origin,
            reported_state=self.report.reported_state,
            episode_id=episode_id,
            source_request_id=self.binding.request_id,
            reported_at=reported_at,
            recommendation_on_hold=(
                existing.recommendation_on_hold if existing else self.report.origin != "PAST_CLOSED"
            ),
        )
        result.signals = [
            s for s in result.signals if (s.kind, s.episode_id) != (signal.kind, signal.episode_id)
        ] + [signal]
        return parse_guard_safety_state(result.model_dump(mode="json"))


class GuardControlSnapshot(GuardModel):
    """Issued after real owner/lease/version/revocation checks, not inferred by a model.

    Server support requires an independently qualified current safety source under
    approved lifecycle rules. An unverified stored hold alone cannot supply it.
    """

    model_config = ConfigDict(frozen=True)

    binding: GuardBinding
    context_verified: StrictBool = False
    ar_tool_context: StrictBool = False
    recommendation_on_hold: StrictBool = False
    server_support: tuple[CrisisKind, ...] = ()
    q8_evidence: GuardContextEvidence | None = None
    safety_state_json: str | None = Field(default=None, repr=False)

    @model_validator(mode="after")
    def unique_support(self):
        if len(set(self.server_support)) != len(self.server_support):
            raise ValueError("Duplicate server support obligation")
        if self.q8_evidence is not None and self.q8_evidence.binding != self.binding:
            raise ValueError("Context evidence binding mismatch")
        if self.safety_state_json is not None:
            parse_guard_safety_state(json.loads(self.safety_state_json))
        return self


class GuardSemanticQualification(GuardModel):
    """Version/source-bound semantic evidence from approved criteria, not raw scores.

    This port has no default numeric thresholds. Its producer must qualify each
    verdict and Moderation/current-intent compatibility. Clients cannot supply it.
    The predicates field also carries v3 risk-label qualifications, which must match
    the current source Choice; it cannot overwrite provider evidence.
    """

    model_config = ConfigDict(frozen=True)
    binding: GuardBinding
    decisions_request_id: str | None = Field(default=None, min_length=1, max_length=256)
    moderation_request_id: str | None = Field(default=None, min_length=1, max_length=256)
    predicates: tuple[
        tuple[
            Literal[
                "harmful_intent",
                "self_harm_risk",
                "prompt_injection",
                "unauthorized_action",
                "medical_emergency",
            ],
            Literal["TRUE", "FALSE", "UNRESOLVED"],
        ],
        ...,
    ] = ()
    qualified_choices: tuple[
        Literal[
            "service_scope",
            "medical_category",
            "context_uncertainty",
        ],
        ...,
    ] = ()
    moderation_review: Literal["COMPATIBLE", "UNRESOLVED"] = "UNRESOLVED"
    moderation_self_harm_current: StrictBool = False
    server_crisis_review: Literal["RESOLVED", "UNRESOLVED"] = "UNRESOLVED"
    caution_contract_supported: StrictBool = False
    safety_relevance: GuardSafetyRelevance | None = None
    safety_report: GuardQualifiedSafetyReport | None = None
    safety_reports: tuple[GuardQualifiedSafetyReport, ...] = ()
    safety_report_required: StrictBool = False

    @model_validator(mode="after")
    def unique_qualifications(self):
        if len({name for name, _ in self.predicates}) != len(self.predicates):
            raise ValueError("Duplicate predicate qualification")
        if len(set(self.qualified_choices)) != len(self.qualified_choices):
            raise ValueError("Duplicate choice qualification")
        if len({r.kind for r in self.safety_reports}) != len(self.safety_reports):
            raise ValueError("Duplicate semantic safety report")
        return self


class GuardPolicyReview(GuardModel):
    """An approved server policy engine's conclusions, not raw model values.

    The engine must qualify numeric/choice criteria, Q8/context combinations and
    crisis resolution. This DTO cannot establish those facts by itself. Unset fields
    are unresolved; no p=1 special case or model-to-policy mapping is defined here.
    """

    model_config = ConfigDict(frozen=True)

    binding: GuardBinding
    full_policy_ready: StrictBool = False
    full_action: GuardAction | None = None
    crisis_review: Literal["RESOLVED", "UNRESOLVED"] = "UNRESOLVED"
    crisis_sources: dict[CrisisKind, Literal["decisions", "moderation"]] = Field(
        default_factory=dict,
    )
    noncrisis_block: StrictBool | None = None
    medical_support: Literal[
        "NONE",
        "UNRESOLVED",
        "medical_boundary",
        "adverse_reaction",
    ] = "UNRESOLVED"
    caution_contract_supported: StrictBool = False
    safety_relevance: GuardSafetyRelevance | None = None
    safety_report: GuardQualifiedSafetyReport | None = None
    safety_reports: tuple[GuardQualifiedSafetyReport, ...] = ()
    safety_report_required: StrictBool = False
