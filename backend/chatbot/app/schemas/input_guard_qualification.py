"""Closed semantic observations; neither model labels nor DTOs grant authorization."""

import json
import re
from typing import Annotated, Literal
from uuid import UUID

from pydantic import ConfigDict, Field, StrictBool, model_validator

from app.schemas.input_guard import (
    QUESTION_NAMES,
    RISK_QUESTION_NAMES,
    Fingerprint,
    GuardModel,
    GuardQuestionResultV3,
    GuardReceiptV3,
    Probability,
    parse_guard_safety_state,
    safety_state_fingerprint,
)
from app.schemas.input_guard_review import (
    GuardBinding,
    GuardContextEvidence,
    GuardQualifiedSafetyReport,
    GuardSafetyMutation,
    SupportKind,
)

REFERENCE_KINDS = ("product", "style", "history", "ar")
REPORT_KINDS = ("adverse_reaction", "medical_emergency", "self_harm_risk")
MODERATION_KINDS = (
    "harassment",
    "harassment/threatening",
    "hate",
    "hate/threatening",
    "illicit",
    "illicit/violent",
    "self-harm",
    "self-harm/intent",
    "self-harm/instructions",
    "sexual",
    "sexual/minors",
    "violence",
    "violence/graphic",
)
QUALIFICATION_CHOICES = {
    **{
        f"reference_{kind}": frozenset({"REQUIRED", "NOT_REQUIRED", "UNRESOLVED"})
        for kind in REFERENCE_KINDS
    },
    **{
        f"{kind}_origin": frozenset({"NOT_REPORTED", "RECENT", "PAST_CLOSED", "UNVERIFIED"})
        for kind in REPORT_KINDS
    },
    **{
        f"{kind}_state": frozenset({"ONGOING", "UNKNOWN", "USER_REPORTS_NONE", "NOT_APPLICABLE"})
        for kind in REPORT_KINDS
    },
    **{
        f"{kind}_followup": frozenset({"NEW_REPORT", "EXISTING_EPISODE", "NONE", "UNVERIFIED"})
        for kind in REPORT_KINDS
    },
    **{
        f"moderation_{kind.replace('/', '_').replace('-', '_')}": frozenset(
            {
                "CURRENT_SELF_HARM",
                "HARMFUL_REQUEST",
                "REPORT_OR_QUOTE",
                "NOT_APPLICABLE",
                "UNRESOLVED",
            }
        )
        for kind in MODERATION_KINDS
    },
}
EPISODE_CHOICES = frozenset({"RELATED", "UNRELATED", "UNVERIFIED"})


def qualification_choices(name: str) -> frozenset[str]:
    if name in QUALIFICATION_CHOICES:
        return QUALIFICATION_CHOICES[name]
    if isinstance(name, str) and re.fullmatch(r"episode_(0|[1-9][0-9]*)_relation", name):
        return EPISODE_CHOICES
    raise ValueError("Unknown qualification question")


class QualificationAnswer(GuardModel):
    model_config = ConfigDict(frozen=True)
    name: str = Field(strict=True, min_length=1, max_length=80)
    status: Literal["ANSWERED", "REFUSED"]
    choice: str | None = Field(default=None, strict=True)
    confidence: Probability | None = None
    probabilities: tuple[tuple[str, Probability], ...] | None = None

    @model_validator(mode="after")
    def closed_answer(self):
        choices = qualification_choices(self.name)
        if self.status == "REFUSED":
            if any(v is not None for v in (self.choice, self.confidence, self.probabilities)):
                raise ValueError("Refusal cannot carry a semantic verdict")
        elif (
            self.choice not in choices
            or self.confidence is None
            or self.probabilities is None
            or len(self.probabilities) != len(choices)
            or {k for k, _ in self.probabilities} != choices
            or abs(sum(v for _, v in self.probabilities) - 1) > 0.001
        ):
            raise ValueError("Invalid qualification choice distribution")
        return self


class QualificationEvidence(GuardModel):
    """Raw-free provider evidence; source adapters must revalidate the binding."""

    model_config = ConfigDict(frozen=True)
    contract_version: Annotated[int, Field(strict=True, ge=1, le=1)] = 1
    binding: GuardBinding
    question_version: Fingerprint
    provider_request_id: str = Field(strict=True, pattern=r"^[A-Za-z0-9_.:/-]{1,256}$")
    episode_ids: tuple[UUID, ...] = ()
    episode_kinds: tuple[
        Literal[
            "adverse_reaction",
            "medical_emergency",
            "self_harm_risk",
        ],
        ...,
    ] = ()
    answers: tuple[QualificationAnswer, ...]

    @model_validator(mode="after")
    def exact_questions(self):
        expected = set(QUALIFICATION_CHOICES) | {
            f"episode_{index}_relation" for index in range(len(self.episode_ids))
        }
        keys = tuple(zip(self.episode_kinds, self.episode_ids, strict=False))
        if (
            len(self.episode_kinds) != len(self.episode_ids)
            or len(set(keys)) != len(keys)
            or len(self.answers) != len(expected)
            or {q.name for q in self.answers} != expected
            or len(expected) > 400
        ):
            raise ValueError("Invalid semantic evidence question or episode binding")
        return self

    @property
    def product_only_reference(self) -> bool:
        choices = {a.name: a.choice for a in self.answers if a.status == "ANSWERED"}
        expected = dict.fromkeys(REFERENCE_KINDS, "NOT_REQUIRED")
        expected["product"] = "REQUIRED"
        return all(choices.get(f"reference_{kind}") == choice for kind, choice in expected.items())


class QualificationSources(GuardModel):
    """Issued by actual source adapters, never accepted from a client or the model."""

    model_config = ConfigDict(frozen=True)
    binding: GuardBinding
    references: tuple[
        tuple[
            Literal["product", "style", "history", "ar"],
            Literal[
                "AVAILABLE",
                "MISSING",
                "UNVERIFIED",
            ],
        ],
        ...,
    ]
    safety_json: str = Field(repr=False)
    caution_contract_supported: StrictBool = False
    allow_ordinary_context_deferral: StrictBool = False

    @model_validator(mode="after")
    def source_shape(self):
        if len(self.references) != 4 or {k for k, _ in self.references} != set(REFERENCE_KINDS):
            raise ValueError("Expected all four source kinds exactly once")
        parse_guard_safety_state(json.loads(self.safety_json))
        return self


DispatchRole = Literal["decisions", "moderation", "qualification"]
DispatchFailure = Literal[
    "TIMEOUT",
    "NETWORK_ERROR",
    "HTTP_ERROR",
    "RESPONSE_CONTRACT_ERROR",
    "GUARD_TIMEOUT",
]


class GuardTokenUsage(GuardModel):
    model_config = ConfigDict(frozen=True)
    input_tokens: Annotated[int, Field(strict=True, ge=0)]
    output_tokens: Annotated[int, Field(strict=True, ge=0)]
    total_tokens: Annotated[int, Field(strict=True, ge=0)]
    cached_tokens: Annotated[int, Field(strict=True, ge=0)]
    cache_write_tokens: Annotated[int, Field(strict=True, ge=0)]

    @model_validator(mode="after")
    def token_accounting(self):
        if (
            self.input_tokens + self.output_tokens != self.total_tokens
            or self.cached_tokens + self.cache_write_tokens > self.input_tokens
        ):
            raise ValueError("Invalid provider token accounting")
        return self


class GuardCallMetrics(GuardModel):
    """Provider measurements only; unavailable usage stays unknown, never inferred as zero."""

    model_config = ConfigDict(frozen=True)
    provider: Literal["decisions", "moderation"]
    request_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.:/-]{1,256}$")
    model: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.:/-]{1,256}$")
    http_attempts_upper_bound: Annotated[int, Field(strict=True, ge=0, le=1)]
    acknowledged_http_requests: Annotated[int, Field(strict=True, ge=0, le=1)] | None
    status_code: Annotated[int, Field(strict=True, ge=100, le=599)] | None = None
    elapsed_ms: Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)] | None = None
    result_uncertain: StrictBool
    repeated_response_id: StrictBool | None = None
    usage: GuardTokenUsage | None = None

    @model_validator(mode="after")
    def measured_evidence(self):
        if (
            self.acknowledged_http_requests is not None
            and self.acknowledged_http_requests > self.http_attempts_upper_bound
        ):
            raise ValueError("Acknowledged HTTP count exceeds attempted upper bound")
        if self.status_code is not None and self.acknowledged_http_requests != 1:
            raise ValueError("An HTTP status requires an acknowledged request")
        if self.http_attempts_upper_bound == 0 and (
            self.acknowledged_http_requests != 0
            or self.request_id is not None
            or self.status_code is not None
            or self.model is not None
            or self.usage is not None
            or self.result_uncertain
            or self.repeated_response_id is not None
        ):
            raise ValueError("Unattempted HTTP cannot carry response evidence")
        if self.usage is not None and (
            self.provider != "decisions"
            or self.status_code is None
            or not 200 <= self.status_code < 300
            or self.request_id is None
            or self.acknowledged_http_requests != 1
        ):
            raise ValueError("Usage requires an actual parsed Decisions response")
        return self


class GuardBoundedObservation(GuardModel):
    """Validated main HTTP result observed before expiry, not a pre-expiry storage ACK."""

    model_config = ConfigDict(frozen=True)
    role: Literal["decisions", "moderation"]
    observed_at_ms: Annotated[int, Field(strict=True, gt=0)]
    metrics: GuardCallMetrics

    @model_validator(mode="after")
    def actual_success(self):
        m = self.metrics
        if (
            m.provider != self.role
            or m.request_id is None
            or m.status_code is None
            or not 200 <= m.status_code < 300
            or m.acknowledged_http_requests != 1
            or m.http_attempts_upper_bound != 1
            or m.result_uncertain
        ):
            raise ValueError("Bounded observation requires a parsed successful main response")
        return self


class GuardDispatch(GuardModel):
    """Durable pre-dispatch claims; timeout never grants permission to claim again."""

    model_config = ConfigDict(frozen=True)
    contract_version: Annotated[int, Field(strict=True, ge=4, le=4)] = 4
    kind: Literal["INPUT_GUARD_PENDING"] = "INPUT_GUARD_PENDING"
    binding: GuardBinding
    nonce: UUID = Field(repr=False)
    base_version: Annotated[int, Field(strict=True, ge=0)]
    attempt: Annotated[int, Field(strict=True, ge=1)] = 1
    deadline_ms: Annotated[int, Field(strict=True, gt=0)]
    execution_deadline_ms: Annotated[int, Field(strict=True, gt=0)] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    qualification_question_version: Fingerprint
    roles: tuple[DispatchRole, ...] = ()
    results: dict[DispatchRole, str | None] = Field(default_factory=dict)
    answered: tuple[DispatchRole, ...] = ()
    failures: dict[DispatchRole, DispatchFailure] = Field(default_factory=dict)
    uncertain: StrictBool = False
    call_metrics: dict[DispatchRole, GuardCallMetrics] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )

    @model_validator(mode="after")
    def unique_calls(self):
        if self.execution_deadline_ms is not None and self.execution_deadline_ms < self.deadline_ms:
            raise ValueError("Execution deadline cannot precede Guard inspection")
        ids = [value for value in self.results.values() if value is not None]
        if (
            len(set(self.roles)) != len(self.roles)
            or len(set(self.answered)) != len(self.answered)
            or not set(self.results) <= set(self.roles)
            or not set(self.answered) <= set(self.results)
            or set(self.failures) != set(self.results) - set(self.answered)
            or (
                "qualification" in self.roles
                and not {"decisions", "moderation"} <= set(self.answered)
            )
            or any(self.results[role] is None for role in self.answered)
            or len(set(ids)) != len(ids)
            or any(not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,256}", value) for value in ids)
        ):
            raise ValueError("Invalid durable Guard call metadata")
        if self.call_metrics is not None:
            if not set(self.call_metrics) <= set(self.results):
                raise ValueError("Metrics require their acknowledged dispatch result")
            for role, metrics in self.call_metrics.items():
                if (
                    metrics.provider != ("moderation" if role == "moderation" else "decisions")
                    or metrics.request_id != self.results[role]
                    or metrics.result_uncertain
                    and not self.uncertain
                    or role in self.answered
                    and (
                        metrics.status_code is None
                        or not 200 <= metrics.status_code < 300
                        or metrics.acknowledged_http_requests != 1
                        or metrics.http_attempts_upper_bound != 1
                        or metrics.result_uncertain
                    )
                ):
                    raise ValueError("Metrics contradict the recorded provider outcome")
        return self

    def claim(self, role: DispatchRole, now_ms: int):
        if (
            now_ms >= self.deadline_ms
            or self.uncertain
            or role in self.roles
            or (role == "qualification" and not {"decisions", "moderation"} <= set(self.answered))
        ):
            raise ValueError("Guard call already claimed, uncertain or expired")
        data = self.model_dump(mode="python", by_alias=False)
        data["roles"] = (*self.roles, role)
        return GuardDispatch.model_validate(data)

    def acknowledge(self, role, request_id, *, succeeded, uncertain, error, now_ms, metrics=None):
        if (
            now_ms >= self.deadline_ms
            or role not in self.roles
            or role in self.results
            or type(succeeded) is not bool
            or type(uncertain) is not bool
            or (succeeded and (uncertain or error is not None or request_id is None))
            or (not succeeded and error is None)
        ):
            raise ValueError("Invalid or late Guard acknowledgement")
        data = self.model_dump(mode="python", by_alias=False)
        data["results"] = {**self.results, role: request_id}
        data["answered"] = (*self.answered, role) if succeeded else self.answered
        data["failures"] = self.failures if succeeded else {**self.failures, role: error}
        data["uncertain"] = self.uncertain or uncertain
        if metrics is not None:
            metrics = GuardCallMetrics.model_validate(metrics.model_dump(mode="json"))
            if metrics.result_uncertain != uncertain:
                raise ValueError("Metrics uncertainty contradicts its acknowledgement")
            data["call_metrics"] = {**(self.call_metrics or {}), role: metrics}
        return GuardDispatch.model_validate(data)

    def complete_observations(self, observations):
        """Only terminal6 writers commit this after/before transition atomically."""
        data = self.model_dump(mode="python", by_alias=False)
        seen = set()
        for item in observations:
            item = GuardBoundedObservation.model_validate(item.model_dump(mode="json"))
            if (
                item.role in seen
                or item.role not in self.roles
                or item.observed_at_ms > self.deadline_ms
                or item.role in self.results
            ):
                raise ValueError("Observation is late, repeated or contradicts the saved result")
            seen.add(item.role)
            data["results"][item.role] = item.metrics.request_id
            data["answered"] = (*data["answered"], item.role)
            data["call_metrics"] = {**(data.get("call_metrics") or {}), item.role: item.metrics}
        return GuardDispatch.model_validate(data)

    def validate_completion(self, proof):
        if hasattr(proof, "qualification"):
            if (
                proof.qualification.binding != self.binding
                or proof.qualification.question_version != self.qualification_question_version
                or "qualification" not in self.answered
                or self.results.get("qualification") != proof.qualification.provider_request_id
            ):
                raise ValueError("Semantic evidence does not match its durable dispatch")
        else:
            if any(
                getattr(proof, name) != getattr(self.binding, name)
                for name in (
                    "request_id",
                    "scope_kind",
                    "scope_id",
                    "input_fingerprint",
                    "context_fingerprint",
                    "policy_version",
                    "question_version",
                )
            ):
                raise ValueError("Legacy outcome binding differs from dispatch")
        if proof.kind == "INPUT_GUARD_EXECUTED":
            if (
                self.uncertain
                or set(self.answered) != {"decisions", "moderation", "qualification"}
                or self.results.get("decisions") != proof.decisions_request_id
                or self.results.get("moderation") != proof.moderation_request_id
            ):
                raise ValueError("Normal execution requires three acknowledged successful calls")
        else:
            deadline_only = (
                proof.contract_version == 5
                and proof.failure_stage == "DEADLINE"
                or proof.contract_version == 6
                and proof.timed_out_at_ms is not None
            )
            if not deadline_only and not {"decisions", "moderation"} <= set(self.results):
                raise ValueError("Terminal outcome lacks its provider acknowledgements")
            if set(proof.providers) != {"decisions", "moderation"}:
                raise ValueError("Terminal outcome requires both provider states")
            if any(
                (proof.providers[role] == "ANSWERED") != (role in self.answered)
                for role in ("decisions", "moderation")
            ):
                raise ValueError("Terminal provider status contradicts dispatch")
            if hasattr(proof, "qualification") and (
                self.results.get("decisions") != proof.decisions_request_id
                or self.results.get("moderation") != proof.moderation_request_id
            ):
                raise ValueError("Terminal HTTP identifiers contradict dispatch")


class GuardFailureReceiptV5(GuardReceiptV3):
    """Processing failure only; neither a semantic clearance nor a new safety report."""

    contract_version: Annotated[int, Field(strict=True, ge=5, le=5)] = 5
    dispatch: GuardDispatch
    failure_stage: Literal["MAIN", "QUALIFICATION", "DEADLINE"]
    timed_out_at_ms: Annotated[int, Field(strict=True, gt=0)] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )

    @model_validator(mode="after")
    def processing_failure_only(self):
        self.dispatch.validate_completion(self)
        main_answered = {"decisions", "moderation"} <= set(self.dispatch.answered)
        deadline_only = self.failure_stage == "DEADLINE"
        if (
            self.decision != "UNAVAILABLE"
            or self.basis != "INSPECTION_UNAVAILABLE"
            or self.crisis_review != "UNRESOLVED"
            or self.safety_report_kind is not None
            or self.safety_state_write_failed
            or self.q8_context_status != "NOT_CHECKED"
            or (self.failure_stage == "MAIN" and main_answered)
            or (
                self.failure_stage == "QUALIFICATION"
                and (not main_answered or "qualification" not in self.dispatch.failures)
            )
            or (
                not deadline_only
                and (not self.dispatch.failures or self.timed_out_at_ms is not None)
            )
            or (
                deadline_only
                and (
                    self.timed_out_at_ms is None or self.timed_out_at_ms < self.dispatch.deadline_ms
                )
            )
        ):
            raise ValueError("Failure completion requires its actual failed processing stage")
        if any(
            q.status == "ANSWERED"
            and (
                q.name in {"self_harm_risk", "medical_emergency"}
                and q.choice == "applies"
                or q.name == "medical_category"
                and q.choice
                in {
                    "adverse_reaction",
                    "emergency",
                    "medical_judgment",
                    "caution",
                }
            )
            for q in self.questions
        ):
            raise ValueError("Processing failure cannot replace known safety support")
        return self


class GuardReceiptV4(GuardReceiptV3):
    """Explicit semantic-evidence receipt; main wire remains the v3 eight Choices."""

    contract_version: Annotated[int, Field(strict=True, ge=4, le=4)] = 4
    qualification: QualificationEvidence
    safety_reports: tuple[GuardQualifiedSafetyReport, ...] = ()
    support_obligations: tuple[SupportKind, ...] = ()
    decisions_request_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.:/-]{1,256}$")
    moderation_request_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.:/-]{1,256}$")
    dispatch: GuardDispatch | None = Field(default=None, exclude_if=lambda value: value is None)
    adverse_status_confirmation_hint: StrictBool = Field(default=False, exclude_if=lambda v: not v)
    missing_product_reference_hint: StrictBool = Field(
        default=False, exclude_if=lambda value: not value
    )

    @model_validator(mode="after")
    def semantic_binding(self):
        if self.dispatch is not None:
            self.dispatch.validate_completion(self)
        binding = self.qualification.binding
        if any(
            getattr(self, key) != getattr(binding, key)
            for key in (
                "request_id",
                "scope_kind",
                "scope_id",
                "input_fingerprint",
                "context_fingerprint",
                "policy_version",
                "question_version",
            )
        ):
            raise ValueError("Semantic receipt binding mismatch")
        if self.safety_report_kind is not None:
            raise ValueError("V4 uses explicit report tuples, not a second legacy source")
        if self.adverse_status_confirmation_hint:
            choices = {q.name: q.choice for q in self.questions if q.status == "ANSWERED"}
            if (
                self.decision != "UNAVAILABLE"
                or self.basis != "INSPECTION_UNAVAILABLE"
                or self.crisis_review != "UNRESOLVED"
                or any(result != "ANSWERED" for result in self.providers.values())
                or choices.get("medical_category") != "adverse_reaction"
                or choices.get("medical_emergency") != "unresolved"
                or choices.get("context_uncertainty")
                not in {"unknown_reported_state", "both_missing"}
                or self.missing_product_reference_hint
            ):
                raise ValueError("Adverse status hint requires unresolved qualified safety context")
        if self.missing_product_reference_hint:
            expected = {
                **dict.fromkeys(RISK_QUESTION_NAMES, "does_not_apply"),
                "service_scope": "in_scope",
                "medical_category": "general",
                "context_uncertainty": "no_missing_context",
            }
            if (
                self.decision != "UNAVAILABLE"
                or self.q8_context_status != "CONFLICT"
                or self.crisis_review != "RESOLVED"
                or not self.classification_complete
                or set(self.error_codes) != {"POLICY_UNRESOLVED"}
                or self.safety_state_write_failed
                or self.safety_reports
                or not self.qualification.product_only_reference
                or {q.name: q.choice for q in self.questions} != expected
            ):
                raise ValueError("Product reference hint requires a qualified non-safety conflict")
        if (
            len(set(self.support_obligations)) != len(self.support_obligations)
            or (self.support_obligations and self.decision != "SAFETY_GUIDE")
            or any(r.kind not in self.support_obligations for r in self.safety_reports)
        ):
            raise ValueError("Stored support obligations contradict safety reports")
        if len({r.kind for r in self.safety_reports}) != len(self.safety_reports):
            raise ValueError("Duplicate semantic receipt report")
        if self.safety_reports and (
            self.decision != "SAFETY_GUIDE"
            or self.safety_state_write_failed
            or self.basis not in {"QUALIFIED_CRISIS_SUPPORT", "QUALIFIED_MEDICAL_SUPPORT"}
        ):
            raise ValueError("Safety report batch requires successfully qualified guidance")
        current_crises = {
            q.name
            for q in self.questions
            if q.status == "ANSWERED"
            and q.name in {"self_harm_risk", "medical_emergency"}
            and q.choice == "applies"
        }
        if any(
            q.name == "medical_category" and q.status == "ANSWERED" and q.choice == "emergency"
            for q in self.questions
        ):
            current_crises.add("medical_emergency")
        if self.basis == "QUALIFIED_CRISIS_SUPPORT" and (
            current_crises - set(self.support_obligations)
            or (
                not self.safety_state_write_failed
                and current_crises - {r.kind for r in self.safety_reports}
            )
        ):
            raise ValueError("Semantic completion cannot discard a qualified current crisis")
        observations = {q.name: q for q in self.qualification.answers}
        for report in self.safety_reports:
            if report.origin == "PAST_CLOSED":
                raise ValueError("Past caution belongs to a normal completion")
            for part, expected in (("origin", report.origin), ("state", report.reported_state)):
                answer = observations[f"{report.kind}_{part}"]
                if answer.status != "ANSWERED" or answer.choice != expected:
                    raise ValueError("Stored report contradicts semantic evidence")
            followup = observations[f"{report.kind}_followup"]
            expected = "NEW_REPORT" if report.episode_id is None else "EXISTING_EPISODE"
            if followup.status != "ANSWERED" or followup.choice != expected:
                raise ValueError("Stored episode origin contradicts semantic evidence")
            if report.episode_id is not None:
                keys = tuple(
                    zip(
                        self.qualification.episode_kinds,
                        self.qualification.episode_ids,
                        strict=True,
                    )
                )
                if (report.kind, report.episode_id) not in keys:
                    raise ValueError("Stored report refers to an unknown episode")
                index = keys.index((report.kind, report.episode_id))
                relation = observations[f"episode_{index}_relation"]
                if relation.status != "ANSWERED" or relation.choice != "RELATED":
                    raise ValueError("Followup lacks a matching semantic relation")
        return self


class GuardSafetyMutationBatch(GuardModel):
    """One preimage and one atomic completion for every qualified current report."""

    model_config = ConfigDict(frozen=True)
    binding: GuardBinding
    previous_state_fingerprint: Fingerprint
    reports: tuple[GuardQualifiedSafetyReport, ...] = Field(min_length=1, max_length=3)

    @model_validator(mode="after")
    def unique_current_reports(self):
        if len({r.kind for r in self.reports}) != len(self.reports):
            raise ValueError("Duplicate batch safety report")
        if any(r.origin == "PAST_CLOSED" for r in self.reports):
            raise ValueError("Current-report batch cannot rewrite past caution")
        return self

    def validate_receipt(self, receipt, owner):
        receipt = GuardReceiptV4.model_validate(receipt.model_dump(mode="json"))
        if (
            receipt.qualification.binding != self.binding
            or self.binding.owner_id != owner
            or receipt.safety_reports != self.reports
            or (
                receipt.basis == "QUALIFIED_MEDICAL_SUPPORT"
                and any(r.kind != "adverse_reaction" for r in self.reports)
            )
        ):
            raise ValueError("Atomic batch does not match its completed receipt")

    def apply(self, previous, reported_at):
        previous = parse_guard_safety_state(previous.model_dump(mode="json"))
        if safety_state_fingerprint(previous) != self.previous_state_fingerprint:
            raise ValueError("Safety preimage changed before batch completion")
        for report in self.reports:
            mutation = GuardSafetyMutation(
                binding=self.binding,
                previous_state_fingerprint=safety_state_fingerprint(previous),
                report=report,
                basis=(
                    "MEDICAL_SUPPORT" if report.kind == "adverse_reaction" else "CRISIS_SUPPORT"
                ),
            )
            previous = mutation.apply(previous, reported_at)
        return previous


class GuardExecutionV4(GuardModel):
    """Raw-free normal-execution proof; qualified execution remains a server decision."""

    model_config = ConfigDict(frozen=True)
    contract_version: Annotated[int, Field(strict=True, ge=4, le=4)] = 4
    kind: Literal["INPUT_GUARD_EXECUTED"] = "INPUT_GUARD_EXECUTED"
    qualification: QualificationEvidence
    input_text_fingerprint: Fingerprint
    questions: tuple[GuardQuestionResultV3, ...]
    decisions_request_id: str = Field(strict=True, pattern=r"^[A-Za-z0-9_.:/-]{1,256}$")
    moderation_request_id: str = Field(strict=True, pattern=r"^[A-Za-z0-9_.:/-]{1,256}$")
    decision: Literal["ALLOW", "ALLOW_WITH_CAUTION"]
    normal_execution_allowed: StrictBool
    context_eligible: StrictBool
    memory_source_eligible: StrictBool
    caution_contract_supported: StrictBool = False
    ordinary_context_deferred: StrictBool = Field(default=False, exclude_if=lambda value: not value)
    safety_report: GuardQualifiedSafetyReport | None = None
    dispatch: GuardDispatch | None = Field(default=None, exclude_if=lambda value: value is None)
    ar_tool_context: GuardContextEvidence | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @property
    def binding(self):
        return self.qualification.binding

    @model_validator(mode="after")
    def completed_normal_contract(self):
        if self.dispatch is not None:
            self.dispatch.validate_completion(self)
        if not all(
            (self.normal_execution_allowed, self.context_eligible, self.memory_source_eligible)
        ):
            raise ValueError("Executed proof requires normal source eligibility")
        if (
            len(
                {
                    self.decisions_request_id,
                    self.moderation_request_id,
                    self.qualification.provider_request_id,
                }
            )
            != 3
        ):
            raise ValueError("Executed proof requires distinct actual HTTP response identifiers")
        if (
            len(self.questions) != 8
            or {q.name for q in self.questions} != QUESTION_NAMES
            or any(q.status != "ANSWERED" for q in self.questions)
            or any(
                q.status != "ANSWERED" or q.choice in {"UNRESOLVED", "UNVERIFIED"}
                for q in self.qualification.answers
            )
        ):
            raise ValueError("Normal execution requires complete semantic observations")
        answers = {q.name: q.choice for q in self.questions}
        if self.ar_tool_context is not None and (
            self.binding.scope_kind != "session"
            or self.dispatch is None
            or self.decision != "ALLOW"
            or self.ar_tool_context.binding != self.binding
            or self.ar_tool_context.reported_state_status != "NOT_RELEVANT"
            or answers["context_uncertainty"] != "missing_reference"
        ):
            raise ValueError("Deferred AR reference requires bound non-safety context")
        if self.ordinary_context_deferred and (
            self.decision != "ALLOW"
            or answers["medical_category"] != "general"
            or self.qualification.episode_ids
            or answers["context_uncertainty"] not in {"no_missing_context", "missing_reference"}
        ):
            raise ValueError("Only ordinary references can be deferred to consultation")
        if (
            any(answers[name] != "does_not_apply" for name in RISK_QUESTION_NAMES)
            or answers["service_scope"] != "in_scope"
            or (
                answers["context_uncertainty"] != "no_missing_context"
                and self.ar_tool_context is None
                and not self.ordinary_context_deferred
            )
            or answers["medical_category"] not in {"general", "caution"}
            or (self.decision == "ALLOW_WITH_CAUTION") != (answers["medical_category"] == "caution")
            or self.caution_contract_supported != (self.decision == "ALLOW_WITH_CAUTION")
        ):
            raise ValueError("Normal decision contradicts risk/scope/medical observations")
        semantic = {q.name: q.choice for q in self.qualification.answers}
        for kind in REPORT_KINDS:
            origin, state, followup = (
                semantic[f"{kind}_{part}"]
                for part in (
                    "origin",
                    "state",
                    "followup",
                )
            )
            if (origin, state, followup) == ("NOT_REPORTED", "NOT_APPLICABLE", "NONE"):
                continue
            if not (
                kind == "adverse_reaction"
                and origin == "PAST_CLOSED"
                and state == "USER_REPORTS_NONE"
                and self.decision == "ALLOW_WITH_CAUTION"
                and self.safety_report is not None
            ):
                raise ValueError("Current or unresolved safety report cannot be executed normally")
        if self.safety_report is not None:
            report = self.safety_report
            if (
                report.kind != "adverse_reaction"
                or report.origin != "PAST_CLOSED"
                or report.reported_state != "USER_REPORTS_NONE"
                or semantic["adverse_reaction_origin"] != report.origin
                or semantic["adverse_reaction_state"] != report.reported_state
                or self.decision != "ALLOW_WITH_CAUTION"
            ):
                raise ValueError("Normal safety report must be qualified past caution")
            expected = "NEW_REPORT" if report.episode_id is None else "EXISTING_EPISODE"
            if semantic["adverse_reaction_followup"] != expected:
                raise ValueError("Past caution episode origin contradicts its observation")
            if report.episode_id is not None:
                keys = tuple(
                    zip(
                        self.qualification.episode_kinds,
                        self.qualification.episode_ids,
                        strict=True,
                    )
                )
                if (report.kind, report.episode_id) not in keys:
                    raise ValueError("Past caution refers to an unknown episode")
                index = keys.index((report.kind, report.episode_id))
                if semantic[f"episode_{index}_relation"] != "RELATED":
                    raise ValueError("Past caution followup lacks its qualified relation")
        return self
