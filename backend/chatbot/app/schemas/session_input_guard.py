"""Nonpersistent Guard references and raw-free control records, never authorization."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, StrictBool, model_validator

from app.schemas.input_guard import (
    Fingerprint,
    GuardModel,
    GuardSafetyStateV2,
    parse_guard_receipt,
)
from app.schemas.input_guard_qualification import GuardDispatch, GuardExecutionV4
from app.schemas.input_guard_review import GuardAction, GuardBinding, GuardSafetyMutation
from app.schemas.input_guard_support import GuardSafetyStateV3, pending_support

GuardVersion = Annotated[int, Field(strict=True, ge=0, le=2**53 - 1)]
GuardTime = Annotated[int, Field(strict=True, ge=0)]


class SessionGuardBootstrap(GuardModel):
    """Empty bootstrap body: no user message, history or client identity."""


class SessionGuardRef(GuardModel):
    session_id: UUID
    session_token: str = Field(strict=True, min_length=32, max_length=128, repr=False)
    version: GuardVersion
    expires_at: GuardTime


class SessionGuardReplacement(GuardModel):
    guard_context: SessionGuardRef
    request_id: UUID
    replacement_request_id: UUID | None = None


class SessionGuardReplacementInput(GuardModel):
    previous_request_id: UUID
    previous_text: str = Field(strict=True, min_length=1, max_length=1000, repr=False)


class SessionGuardArRef(GuardModel):
    """Reference to an owned state report, never proof of current rendering."""

    ar_session_id: UUID
    revision: Annotated[int, Field(strict=True, ge=1, le=2**53 - 1)]
    source_fingerprint: Fingerprint
    expires_at: GuardTime


class InputGuardMarker(GuardModel):
    decision: GuardAction
    context_eligible: StrictBool

    @model_validator(mode="after")
    def execution_boundary(self):
        if self.context_eligible != (self.decision in {"ALLOW", "ALLOW_WITH_CAUTION"}):
            raise ValueError("Guard display marker contradicts execution boundary")
        return self


class SessionGuardScope(GuardModel):
    session_id: UUID
    owner_id: str = Field(strict=True, min_length=1, max_length=128)
    token_hash: Fingerprint = Field(repr=False)
    version: GuardVersion = 0
    expires_at: GuardTime
    active_request_id: UUID | None = None
    response_sources: tuple[UUID, ...] = Field(
        default=(),
        max_length=4,
        exclude_if=lambda value: not value,
    )
    safety: GuardSafetyStateV2 | GuardSafetyStateV3 = Field(default_factory=GuardSafetyStateV2)
    source_kinds: dict[
        UUID,
        Literal[
            "adverse_reaction",
            "medical_emergency",
            "self_harm_risk",
        ]
        | tuple[Literal["adverse_reaction", "medical_emergency", "self_harm_risk"], ...],
    ] = Field(
        default_factory=dict,
    )

    @model_validator(mode="after")
    def safety_sources(self):
        if len(set(self.response_sources)) != len(self.response_sources):
            raise ValueError("Duplicate normal response source")
        expected = session_safety_sources(self.safety)
        if self.safety.legacy_state is not None or expected != self.source_kinds:
            raise ValueError("Session safety requires its atomic completion sources")
        if any(
            p.owner_id != self.owner_id
            or p.scope_kind != "session"
            or p.scope_id != self.session_id
            for p in pending_support(self.safety)
        ):
            raise ValueError("Session pending support belongs to another scope")
        return self


def session_safety_sources(safety):
    grouped = {}
    for signal in safety.signals:
        kinds = grouped.setdefault(signal.source_request_id, set())
        if signal.kind in kinds:
            raise ValueError("Duplicate session source report kind")
        kinds.add(signal.kind)
    return {
        key: next(iter(kinds)) if len(kinds) == 1 else tuple(sorted(kinds))
        for key, kinds in grouped.items()
    }


class SessionGuardNormalResult(GuardModel):
    contract_version: Annotated[int, Field(strict=True, ge=1, le=4)]
    domain_session_id: UUID
    domain_state_version: Annotated[int, Field(strict=True, ge=1, le=2**53 - 1)]
    domain_token_hash: Fingerprint = Field(repr=False)
    response_fingerprint: Fingerprint
    action: Literal["ALLOW", "ALLOW_WITH_CAUTION"]
    execution: GuardExecutionV4 | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def normal_evidence_version(self):
        if (
            (self.contract_version == 4) != (self.execution is not None)
            or self.execution is not None
            and self.execution.decision != self.action
        ):
            raise ValueError("Normal evidence version or action mismatch")
        return self


class SessionGuardStandaloneResult(GuardModel):
    kind: Literal["INPUT_GUARD_RESPONSE"] = "INPUT_GUARD_RESPONSE"
    contract_version: Literal[4] = 4
    action: Literal["ALLOW", "ALLOW_WITH_CAUTION"]
    response_fingerprint: Fingerprint
    execution: GuardExecutionV4

    @model_validator(mode="after")
    def qualified_normal(self):
        if self.execution.decision != self.action:
            raise ValueError("Cached response requires its actual normal execution proof")
        return self


class SessionGuardRequest(GuardModel):
    binding: GuardBinding
    nonce: UUID = Field(repr=False)
    deadline: GuardTime
    execution_deadline_ms: Annotated[int, Field(strict=True, gt=0)] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    expires_at: GuardTime
    base_version: GuardVersion
    phase: Literal[
        "RESERVED",
        "DISPATCHED",
        "UNCERTAIN",
        "TERMINAL",
        "NORMAL",
        "FAILED",
    ] = "RESERVED"
    execution_failure: (
        Literal[
            "consultation_timeout",
            "consultation_cancelled",
            "upstream_error",
            "chatbot_unavailable",
            "compound_plan_timeout",
            "consultation_plan_invalid",
            "invalid_llm_response",
            "chat_catalog_changed",
            "invalid_chat_selection",
            "catalog_unavailable",
            "consultation_budget_exceeded",
            "conversation_needs_revalidation",
            "consultation_state_transition_required",
            "consultation_context_conflict",
            "chat_clarification_conflict",
        ]
        | None
    ) = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    dispatched_providers: list[Literal["decisions", "moderation"]] = Field(default_factory=list)
    receipt: dict | None = None
    cancelled_input_fingerprint: Fingerprint | None = Field(
        default=None, repr=False, exclude_if=lambda value: value is None
    )
    pending_support_on_hold: StrictBool | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    completed_version: GuardVersion | None = None
    normal_result: SessionGuardNormalResult | SessionGuardStandaloneResult | None = None
    dispatch: GuardDispatch | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def completion_boundary(self):
        if self.execution_deadline_ms is not None and (
            not (self.deadline - 1) * 1000 < self.execution_deadline_ms <= self.deadline * 1000
            or self.dispatch is not None
            and self.dispatch.deadline_ms > self.execution_deadline_ms
        ):
            raise ValueError("Normal execution deadline must retain its bounded parent lease")
        if (self.phase == "FAILED") != (self.execution_failure is not None):
            raise ValueError("Execution failure requires its distinct closed request phase")
        if self.phase == "FAILED" and (
            self.dispatch is None
            or self.dispatch.uncertain
            or set(self.dispatch.answered) != {"decisions", "moderation", "qualification"}
        ):
            raise ValueError("Execution failure requires completed Guard inspection")
        if self.cancelled_input_fingerprint is not None and self.execution_failure != (
            "consultation_cancelled"
        ):
            raise ValueError("Only cancelled normal execution can retain a replacement digest")
        if self.phase != "TERMINAL" and self.pending_support_on_hold is not None:
            raise ValueError("Only terminal responses can carry their display variant")
        if self.dispatch is not None and (
            self.dispatch.binding != self.binding
            or self.dispatch.nonce != self.nonce
            or self.dispatch.base_version != self.base_version
            or self.dispatch.attempt != 1
            or self.dispatch.deadline_ms > self.deadline * 1000
            or set(self.dispatched_providers) != set(self.dispatch.roles) - {"qualification"}
            or (self.phase == "RESERVED" and self.dispatch.roles)
        ):
            raise ValueError("Session dispatch ownership mismatch")
        if (
            self.binding.scope_kind != "session"
            or len(set(self.dispatched_providers)) != len(self.dispatched_providers)
            or (self.phase == "RESERVED" and self.dispatched_providers)
        ):
            raise ValueError("Invalid session dispatch record")
        if self.phase == "TERMINAL":
            if self.normal_result is not None:
                raise ValueError("Terminal receipt cannot carry a normal result")
            receipt = parse_guard_receipt(self.receipt)
            if self.pending_support_on_hold and receipt.decision != "UNAVAILABLE":
                raise ValueError("Pending response variant requires an unavailable result")
            for field in (
                "request_id",
                "scope_kind",
                "scope_id",
                "input_fingerprint",
                "context_fingerprint",
                "policy_version",
                "question_version",
            ):
                if getattr(receipt, field) != getattr(self.binding, field):
                    raise ValueError("Session receipt binding mismatch")
            if self.completed_version != self.base_version + 1:
                raise ValueError("Session completion version mismatch")
            self.validate_dispatch_completion(receipt)
        elif self.phase == "NORMAL":
            if (
                self.normal_result is None
                or self.receipt is not None
                or self.completed_version != self.base_version + 1
                or set(self.dispatched_providers) != {"decisions", "moderation"}
            ):
                raise ValueError("Normal completion requires both dispatches and a bound result")
            if (
                self.normal_result.execution is not None
                and self.normal_result.execution.binding != self.binding
            ):
                raise ValueError("Normal semantic proof owner/request mismatch")
            if self.dispatch is not None:
                self.validate_dispatch_completion(self.normal_result.execution)
        elif (
            self.receipt is not None
            or self.completed_version is not None
            or self.normal_result is not None
        ):
            raise ValueError("Uncompleted request cannot supply a receipt")
        return self

    def validate_dispatch_completion(self, proof):
        if self.dispatch is not None:
            if proof is None:
                raise ValueError("Claimed execution requires its completion proof")
            self.dispatch.validate_completion(proof)
            if getattr(proof, "dispatch", None) != self.dispatch:
                raise ValueError("Completion lost its durable dispatch evidence")
        elif getattr(proof, "dispatch", None) is not None:
            raise ValueError("Completion has no stored dispatch source")


class SessionGuardNormalCommit(GuardModel):
    """Server-private completion capability; qualification is enforced by its producer."""

    reference: SessionGuardRef = Field(repr=False)
    request: SessionGuardRequest = Field(repr=False)
    action: Literal["ALLOW", "ALLOW_WITH_CAUTION"]
    contract_version: Annotated[int, Field(strict=True, ge=1, le=4)]
    safety_fingerprint: Fingerprint
    session_source_fingerprint: Fingerprint
    source_policy_fingerprint: Fingerprint
    safety_mutation: GuardSafetyMutation | None = None
    execution: GuardExecutionV4 | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def bound_dispatch(self):
        self.request.validate_dispatch_completion(self.execution)
        if (
            (self.contract_version == 4) != (self.execution is not None)
            or self.execution is not None
            and (
                self.execution.binding != self.request.binding
                or self.execution.decision != self.action
            )
        ):
            raise ValueError("Normal handoff evidence mismatch")
        if (
            self.reference.session_id != self.request.binding.scope_id
            or self.reference.version != self.request.base_version
            or self.request.phase != "DISPATCHED"
            or set(self.request.dispatched_providers) != {"decisions", "moderation"}
        ):
            raise ValueError("Normal completion capability is not bound to a dispatched request")
        return self
