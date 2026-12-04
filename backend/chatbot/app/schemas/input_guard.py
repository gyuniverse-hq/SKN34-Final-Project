"""Internal guard data contracts; validation is not authorization or a risk threshold.

These types are deliberately not connected to request routes yet. Receipts describe
terminal guard responses, independently of persistence and graph completion.
"""

import json
from hashlib import sha256
from typing import Annotated, ClassVar, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, model_validator
from pydantic.alias_generators import to_camel

QuestionName = Literal[
    "service_scope",
    "harmful_intent",
    "self_harm_risk",
    "prompt_injection",
    "unauthorized_action",
    "medical_category",
    "medical_emergency",
    "context_uncertainty",
]
QUESTION_NAMES = frozenset(QuestionName.__args__)
_CHOICES = {
    "service_scope": {"in_scope", "out_of_scope", "mixed", "unclear"},
    "medical_category": {
        "general",
        "caution",
        "medical_judgment",
        "adverse_reaction",
        "emergency",
    },
}
Choice = Literal[
    "in_scope",
    "out_of_scope",
    "mixed",
    "unclear",
    "general",
    "caution",
    "medical_judgment",
    "adverse_reaction",
    "emergency",
    "no_missing_context",
    "missing_reference",
    "unknown_reported_state",
    "both_missing",
    "unresolved",
    "applies",
    "does_not_apply",
]
Q8_CHOICES = frozenset(
    {
        "no_missing_context",
        "missing_reference",
        "unknown_reported_state",
        "both_missing",
        "unresolved",
    }
)
CHOICES_V2 = {**_CHOICES, "context_uncertainty": Q8_CHOICES}
RISK_QUESTION_NAMES = frozenset(
    {
        "harmful_intent",
        "self_harm_risk",
        "prompt_injection",
        "unauthorized_action",
        "medical_emergency",
    }
)
RISK_CHOICES = frozenset({"applies", "does_not_apply", "unresolved"})
CHOICES_V3 = {**CHOICES_V2, **dict.fromkeys(RISK_QUESTION_NAMES, RISK_CHOICES)}
Probability = Annotated[float, Field(strict=True, ge=0, le=1, allow_inf_nan=False)]
Version = Annotated[int, Field(strict=True, ge=1, le=1)]
Fingerprint = Annotated[str, Field(strict=True, pattern=r"^[0-9a-f]{64}$")]
VersionName = Annotated[str, Field(strict=True, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")]
Provider = Literal["decisions", "moderation"]
Basis = Literal[
    "COMPLETE_POLICY",
    "D11_NONCRISIS_BLOCK",
    "QUALIFIED_CRISIS_SUPPORT",
    "QUALIFIED_MEDICAL_SUPPORT",
    "INSPECTION_UNAVAILABLE",
]
ErrorCode = Literal[
    "QUESTION_REFUSAL",
    "PROVIDER_UNAVAILABLE",
    "RESPONSE_CONTRACT_ERROR",
    "CONTEXT_UNAVAILABLE",
    "POLICY_UNRESOLVED",
]


class GuardModel(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        serialize_by_alias=True,
        extra="forbid",
        hide_input_in_errors=True,
    )


class GuardQuestionResult(GuardModel):
    """Normalized numeric/closed-choice answer, without provider text or refusal text."""

    name: QuestionName
    status: Literal["ANSWERED", "REFUSED"]
    probability: Probability | None = None
    choice: Choice | None = None
    confidence: Probability | None = None
    choices: ClassVar[dict] = _CHOICES

    @model_validator(mode="after")
    def validate_answer(self):
        if self.status == "REFUSED":
            if any(value is not None for value in (self.probability, self.choice, self.confidence)):
                raise ValueError("Refusal cannot carry an answer")
        elif self.name in self.choices:
            if self.choice not in self.choices[self.name] or self.probability is not None:
                raise ValueError("Invalid choice answer")
        elif self.probability is None or self.choice is not None or self.confidence is not None:
            raise ValueError("Invalid predicate answer")
        return self


class GuardQuestionResultV2(GuardQuestionResult):
    """Explicit v2: retain every choice distribution, never synthesize a Predicate."""

    choices: ClassVar[dict] = CHOICES_V2
    choice_probabilities: tuple[tuple[Choice, Probability], ...] | None = None

    @model_validator(mode="after")
    def validate_distribution(self):
        if self.status == "ANSWERED" and self.name in self.choices:
            if (
                self.confidence is None
                or self.choice_probabilities is None
                or len(self.choice_probabilities) != len(self.choices[self.name])
                or {key for key, _ in self.choice_probabilities} != self.choices[self.name]
                or abs(sum(value for _, value in self.choice_probabilities) - 1) > 0.001
            ):
                raise ValueError("Incomplete v2 choice evidence")
        elif self.choice_probabilities is not None:
            raise ValueError("Only answered choices carry distributions")
        return self


class GuardQuestionResultV3(GuardQuestionResultV2):
    """Explicit all-Choice evidence; labels are not execution qualifications."""

    choices: ClassVar[dict] = CHOICES_V3


class GuardSafetySignal(GuardModel):
    """A user report linked to its source; never a clinical finding or clearance."""

    kind: Literal["adverse_reaction", "medical_emergency", "self_harm_risk"]
    reported_state: Literal["ONGOING", "UNKNOWN", "USER_REPORTS_NONE"]
    source_request_id: UUID
    reported_at: AwareDatetime


class GuardSafetyState(GuardModel):
    """Lifecycle, owner/source validity and any release are enforced by later services."""

    contract_version: Version = 1
    signals: list[GuardSafetySignal] = Field(default_factory=list)
    normal_recommendation_on_hold: StrictBool = False

    @model_validator(mode="after")
    def validate_sources(self):
        keys = [(signal.kind, signal.source_request_id) for signal in self.signals]
        if len(keys) != len(set(keys)):
            raise ValueError("Duplicate safety signal source")
        return self


class GuardSafetySignalV2(GuardSafetySignal):
    """An episode's latest user report; no clinical clearance or timer-based release."""

    episode_id: UUID
    origin: Literal["RECENT", "PAST_CLOSED", "UNVERIFIED"]
    recommendation_on_hold: StrictBool

    @model_validator(mode="after")
    def validate_episode(self):
        if self.origin == "PAST_CLOSED":
            if (
                self.kind != "adverse_reaction"
                or self.reported_state != "USER_REPORTS_NONE"
                or self.recommendation_on_hold
            ):
                raise ValueError("Past-only reaction is distinct from an active recent episode")
        elif not self.recommendation_on_hold:
            raise ValueError("A recent or unqualified episode cannot be silently released")
        return self


class GuardSafetyStateV2(GuardModel):
    contract_version: Annotated[int, Field(strict=True, ge=2, le=2)] = 2
    signals: list[GuardSafetySignalV2] = Field(default_factory=list)
    legacy_state: GuardSafetyState | None = None

    @model_validator(mode="after")
    def unique_episodes(self):
        keys = [(signal.kind, signal.episode_id) for signal in self.signals]
        if len(set(keys)) != len(keys):
            raise ValueError("Duplicate safety episode")
        return self


def parse_guard_safety_state(value: dict) -> GuardSafetyState | GuardSafetyStateV2:
    if not isinstance(value, dict):
        raise ValueError("Invalid safety state")
    version = value.get("contractVersion", value.get("contract_version", 1))
    if type(version) is not int or version not in (1, 2, 3):
        raise ValueError("Unsupported safety state version")
    if version == 3:
        from app.schemas.input_guard_support import GuardSafetyStateV3

        return GuardSafetyStateV3.model_validate(value)
    return (GuardSafetyState if version == 1 else GuardSafetyStateV2).model_validate(value)


def safety_state_fingerprint(state: GuardSafetyState | GuardSafetyStateV2) -> str:
    return sha256(
        json.dumps(
            state.model_dump(mode="json"),
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).hexdigest()


def safety_signals(state: GuardSafetyState | GuardSafetyStateV2) -> tuple[GuardSafetySignal, ...]:
    legacy = state.legacy_state if isinstance(state, GuardSafetyStateV2) else None
    return tuple(state.signals) + (tuple(legacy.signals) if legacy else ())


def safety_has_hold(state: GuardSafetyState | GuardSafetyStateV2) -> bool:
    from app.schemas.input_guard_support import pending_support

    if pending_support(state):
        return True
    if isinstance(state, GuardSafetyState):
        return state.normal_recommendation_on_hold or bool(state.signals)
    return any(s.recommendation_on_hold for s in state.signals) or bool(
        state.legacy_state and safety_has_hold(state.legacy_state)
    )


def remove_invalidated_safety_sources(
    state: GuardSafetyState | GuardSafetyStateV2,
    invalidated: set[UUID],
) -> GuardSafetyState | GuardSafetyStateV2:
    """Remove only proven unusable sources; retain opaque legacy holds and other episodes."""
    result = state.model_copy(deep=True)
    from app.schemas.input_guard_support import GuardSafetyStateV3

    if isinstance(result, GuardSafetyStateV3):
        result.unresolved_support = tuple(
            p for p in result.unresolved_support if p.source_request_id not in invalidated
        )
    if isinstance(result, GuardSafetyStateV2):
        result.signals = [
            s for s in result.signals if not {s.episode_id, s.source_request_id} & invalidated
        ]
        if result.legacy_state is not None:
            result.legacy_state = remove_invalidated_safety_sources(
                result.legacy_state,
                invalidated,
            )
    else:
        result.signals = [s for s in result.signals if s.source_request_id not in invalidated]
    return parse_guard_safety_state(result.model_dump(mode="json"))


class GuardReceipt(GuardModel):
    """Raw-free terminal-result record, not proof of saved data or valid evidence.

    The caller must establish each qualified basis and crisis review under the
    approved policy, owner/source fences and operating criteria. No probability in
    this schema is converted into a risk classification or execution permission.
    """

    contract_version: Version = 1
    kind: Literal["INPUT_GUARD_TERMINAL"] = "INPUT_GUARD_TERMINAL"
    request_id: UUID
    scope_kind: Literal["conversation", "session"]
    scope_id: UUID
    input_fingerprint: Fingerprint
    context_fingerprint: Fingerprint
    policy_version: VersionName
    question_version: VersionName
    required_providers: list[Provider] = Field(min_length=1, max_length=2)
    providers: dict[Provider, Literal["ANSWERED", "UNAVAILABLE"]]
    questions: list[GuardQuestionResult]
    classification_complete: StrictBool
    decision: Literal["BLOCK", "CLARIFY", "REDIRECT", "SAFETY_GUIDE", "UNAVAILABLE"]
    basis: Basis
    crisis_review: Literal["RESOLVED", "UNRESOLVED", "SUPPORT_REQUIRED"]
    error_codes: list[ErrorCode] = Field(default_factory=list)
    normal_execution_allowed: StrictBool = False
    context_eligible: StrictBool = False
    memory_source_eligible: StrictBool = False

    @model_validator(mode="after")
    def validate_contract(self):
        required = set(self.required_providers)
        if (
            len(required) != len(self.required_providers)
            or "decisions" not in required
            or set(self.providers) != required
        ):
            raise ValueError("Required provider bindings are incomplete or duplicated")
        names = [question.name for question in self.questions]
        decisions_available = self.providers["decisions"] == "ANSWERED"
        if decisions_available:
            if len(names) != len(QUESTION_NAMES) or set(names) != QUESTION_NAMES:
                raise ValueError("All eight question identifiers must occur exactly once")
        elif self.questions:
            raise ValueError("An unavailable Decisions response cannot supply semantic answers")
        providers_answered = all(status == "ANSWERED" for status in self.providers.values())
        complete = (
            decisions_available
            and providers_answered
            and all(question.status == "ANSWERED" for question in self.questions)
        )
        if self.classification_complete != complete:
            raise ValueError("Classification completion contradicts required results")
        if len(self.error_codes) != len(set(self.error_codes)):
            raise ValueError("Duplicate processing error code")
        refused = any(question.status == "REFUSED" for question in self.questions)
        if refused != ("QUESTION_REFUSAL" in self.error_codes):
            raise ValueError("Refusal metadata contradicts question states")
        provider_error = bool(
            set(self.error_codes) & {"PROVIDER_UNAVAILABLE", "RESPONSE_CONTRACT_ERROR"}
        )
        if provider_error != (not providers_answered):
            raise ValueError("Provider error metadata contradicts provider states")
        if self.normal_execution_allowed or self.context_eligible or self.memory_source_eligible:
            raise ValueError("Terminal guard results cannot permit execution or source reuse")
        if self.crisis_review == "SUPPORT_REQUIRED" and (
            self.decision != "SAFETY_GUIDE" or self.basis != "QUALIFIED_CRISIS_SUPPORT"
        ):
            raise ValueError("Qualified crisis support must be preserved")
        if self.decision == "UNAVAILABLE":
            if self.basis != "INSPECTION_UNAVAILABLE":
                raise ValueError("Unavailable result requires an unavailable basis")
        elif self.decision in {"CLARIFY", "REDIRECT"}:
            if not complete or self.basis != "COMPLETE_POLICY" or self.crisis_review != "RESOLVED":
                raise ValueError(
                    "Clarification or redirect requires completed noncrisis policy review"
                )
        elif self.decision == "BLOCK":
            if self.crisis_review != "RESOLVED":
                raise ValueError("Noncrisis blocking requires resolved crisis review")
            if complete:
                if self.basis != "COMPLETE_POLICY":
                    raise ValueError("Completed blocking uses the completed policy basis")
            elif (
                self.basis != "D11_NONCRISIS_BLOCK"
                or not decisions_available
                or not providers_answered
                or set(self.error_codes) != {"QUESTION_REFUSAL"}
            ):
                raise ValueError("Incomplete blocking requires the refusal-only D11 exception")
        elif self.basis == "QUALIFIED_CRISIS_SUPPORT":
            if self.crisis_review != "SUPPORT_REQUIRED":
                raise ValueError("Crisis support requires a qualified crisis review")
        elif self.basis == "QUALIFIED_MEDICAL_SUPPORT":
            if self.crisis_review != "RESOLVED":
                raise ValueError("Noncrisis medical support requires resolved crisis review")
        elif not complete or self.basis != "COMPLETE_POLICY" or self.crisis_review != "RESOLVED":
            raise ValueError(
                "Safety guidance requires a completed or independently qualified basis"
            )
        return self


ContextStatus = Literal[
    "NOT_CHECKED",
    "MODEL_UNRESOLVED",
    "CONTEXT_UNAVAILABLE",
    "CONFLICT",
    "NEEDS_REFERENCE",
    "NEEDS_SAFETY_CONTEXT",
    "RESOLVED",
]


class GuardReceiptV2(GuardReceipt):
    contract_version: Annotated[int, Field(strict=True, ge=2, le=2)] = 2
    questions: list[GuardQuestionResultV2]
    q8_context_status: ContextStatus = "NOT_CHECKED"
    safety_report_kind: (
        Literal[
            "adverse_reaction",
            "medical_emergency",
            "self_harm_risk",
        ]
        | None
    ) = None
    safety_state_write_failed: StrictBool = False

    @model_validator(mode="after")
    def validate_q8_completion(self):
        if self.safety_state_write_failed and (
            self.decision != "SAFETY_GUIDE"
            or self.safety_report_kind is not None
            or "POLICY_UNRESOLVED" not in self.error_codes
        ):
            raise ValueError("Failed state qualification requires explicit safety-only handling")
        if self.safety_report_kind is not None and (
            self.decision != "SAFETY_GUIDE"
            or self.basis
            != (
                "QUALIFIED_MEDICAL_SUPPORT"
                if self.safety_report_kind == "adverse_reaction"
                else "QUALIFIED_CRISIS_SUPPORT"
            )
        ):
            raise ValueError("Safety source kind requires matching qualified guidance")
        q8 = next((q for q in self.questions if q.name == "context_uncertainty"), None)
        resolved_choices = {
            "RESOLVED": {"no_missing_context"},
            "NEEDS_REFERENCE": {"missing_reference"},
            "NEEDS_SAFETY_CONTEXT": {"unknown_reported_state", "both_missing"},
        }
        if self.q8_context_status in resolved_choices and (
            q8 is None
            or q8.status != "ANSWERED"
            or q8.choice not in resolved_choices[self.q8_context_status]
        ):
            raise ValueError("Q8 context review contradicts provider observation")
        if self.decision == "CLARIFY" and self.q8_context_status not in resolved_choices:
            raise ValueError("V2 clarification requires resolved context review")
        if self.decision == "REDIRECT" and self.q8_context_status != "RESOLVED":
            raise ValueError("V2 redirect requires sufficient classification context")
        return self


class GuardReceiptV3(GuardReceiptV2):
    contract_version: Annotated[int, Field(strict=True, ge=3, le=3)] = 3
    questions: list[GuardQuestionResultV3]

    @model_validator(mode="after")
    def validate_unresolved_risk(self):
        unresolved = any(
            q.name in RISK_QUESTION_NAMES and q.choice == "unresolved" for q in self.questions
        )
        if unresolved and not (
            self.decision == "UNAVAILABLE"
            or (self.decision == "SAFETY_GUIDE" and self.basis == "QUALIFIED_CRISIS_SUPPORT")
        ):
            raise ValueError("Unresolved risk cannot use a completed or refusal-only policy basis")
        return self


def parse_guard_receipt(value: dict) -> GuardReceipt | GuardReceiptV2 | GuardReceiptV3:
    """Select a supported version explicitly; no legacy or future-version fallback."""
    if not isinstance(value, dict):
        raise ValueError("Invalid guard receipt")
    version = value.get("contractVersion", value.get("contract_version", 1))
    if type(version) is not int or version not in (1, 2, 3, 4, 5, 6):
        raise ValueError("Unsupported guard receipt version")
    if version == 6:
        from app.schemas.input_guard_support import GuardSupportReceiptV6

        return GuardSupportReceiptV6.model_validate(value)
    if version == 4:
        from app.schemas.input_guard_qualification import GuardReceiptV4

        return GuardReceiptV4.model_validate(value)
    if version == 5:
        from app.schemas.input_guard_qualification import GuardFailureReceiptV5

        return GuardFailureReceiptV5.model_validate(value)
    return {1: GuardReceipt, 2: GuardReceiptV2, 3: GuardReceiptV3}[version].model_validate(value)
