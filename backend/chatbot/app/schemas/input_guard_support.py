"""Pending execution controls are not clinical reports or a finding of current risk."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from app.schemas.input_guard import (
    Fingerprint,
    GuardModel,
    GuardReceiptV3,
    GuardSafetyState,
    GuardSafetyStateV2,
    parse_guard_safety_state,
    safety_state_fingerprint,
)
from app.schemas.input_guard_qualification import (
    GuardBoundedObservation,
    GuardDispatch,
    QualificationEvidence,
)

CrisisKind = Literal["medical_emergency", "self_harm_risk"]


class PendingSupport(GuardModel):
    source_request_id: UUID
    owner_id: str = Field(strict=True, min_length=1, max_length=128)
    scope_kind: Literal["conversation", "session"]
    scope_id: UUID
    support_obligations: tuple[CrisisKind, ...] = Field(min_length=1, max_length=2)
    recorded_at: AwareDatetime
    receipt_version: Literal[6] = 6
    state_qualification: Literal["PENDING"] = "PENDING"

    @model_validator(mode="after")
    def unique_support(self):
        if len(set(self.support_obligations)) != len(self.support_obligations):
            raise ValueError("Duplicate pending support")
        return self


class GuardSafetyStateV3(GuardSafetyStateV2):
    contract_version: Annotated[int, Field(strict=True, ge=3, le=3)] = 3
    unresolved_support: tuple[PendingSupport, ...] = ()

    @model_validator(mode="after")
    def unique_pending_sources(self):
        keys = [p.source_request_id for p in self.unresolved_support]
        scopes = {(p.owner_id, p.scope_kind, p.scope_id) for p in self.unresolved_support}
        if len(keys) != len(set(keys)) or len(scopes) > 1:
            raise ValueError("Pending support source or scope mismatch")
        return self


class GuardSupportReceiptV6(GuardReceiptV3):
    contract_version: Annotated[int, Field(strict=True, ge=6, le=6)] = 6
    dispatch: GuardDispatch
    support_obligations: tuple[CrisisKind, ...] = Field(min_length=1, max_length=2)
    state_qualification: Literal["PENDING"] = "PENDING"
    previous_state_fingerprint: Fingerprint
    semantic_evidence: QualificationEvidence | None = None
    timed_out_at_ms: Annotated[int, Field(strict=True, gt=0)] | None = None
    dispatch_before: GuardDispatch | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    bounded_observations: tuple[GuardBoundedObservation, ...] = Field(
        default=(),
        exclude_if=lambda value: not value,
    )

    @model_validator(mode="after")
    def independently_supported_only(self):
        if self.bounded_observations:
            if (
                self.timed_out_at_ms is None
                or self.dispatch_before is None
                or self.dispatch_before.complete_observations(
                    self.bounded_observations,
                ).model_dump(mode="json")
                != self.dispatch.model_dump(mode="json")
            ):
                raise ValueError("Support observation requires its exact before/after ledger")
        elif self.dispatch_before is not None:
            raise ValueError("Unchanged support ledger cannot claim an observation transition")
        self.dispatch.validate_completion(self)
        known = {
            q.name
            for q in self.questions
            if q.status == "ANSWERED"
            and q.name in {"medical_emergency", "self_harm_risk"}
            and q.choice == "applies"
        }
        if any(
            q.status == "ANSWERED" and q.name == "medical_category" and q.choice == "emergency"
            for q in self.questions
        ):
            known.add("medical_emergency")
        if (
            self.decision != "SAFETY_GUIDE"
            or self.basis != "QUALIFIED_CRISIS_SUPPORT"
            or self.crisis_review != "SUPPORT_REQUIRED"
            or not self.safety_state_write_failed
            or self.safety_report_kind is not None
            or set(self.support_obligations) != known
            or len(set(self.support_obligations)) != len(self.support_obligations)
            or "POLICY_UNRESOLVED" not in self.error_codes
            or "decisions" not in self.dispatch.answered
        ):
            raise ValueError("Support completion requires known crisis and pending qualification")
        if self.timed_out_at_ms is not None and self.timed_out_at_ms < self.dispatch.deadline_ms:
            raise ValueError("Support deadline has not elapsed")
        if self.semantic_evidence is not None and (
            self.semantic_evidence.binding != self.dispatch.binding
            or self.semantic_evidence.question_version
            != self.dispatch.qualification_question_version
            or "qualification" not in self.dispatch.answered
            or self.semantic_evidence.provider_request_id
            != self.dispatch.results.get("qualification")
        ):
            raise ValueError("Pending semantic evidence lost its dispatch binding")
        return self

    def pending_control(self, recorded_at: datetime) -> PendingSupport:
        binding = self.dispatch.binding
        return PendingSupport(
            source_request_id=self.request_id,
            owner_id=binding.owner_id,
            scope_kind=self.scope_kind,
            scope_id=self.scope_id,
            support_obligations=self.support_obligations,
            recorded_at=recorded_at,
        )

    def apply(self, previous, recorded_at: datetime) -> GuardSafetyStateV3:
        previous = parse_guard_safety_state(previous.model_dump(mode="json"))
        if safety_state_fingerprint(previous) != self.previous_state_fingerprint:
            raise ValueError("Support control source changed")
        if isinstance(previous, GuardSafetyStateV2):
            data = previous.model_dump(mode="python", by_alias=False)
        elif isinstance(previous, GuardSafetyState):
            data = {"legacy_state": previous}
        else:
            raise ValueError("Unsupported clinical state")
        pending = pending_support(previous)
        if any(p.source_request_id == self.request_id for p in pending):
            raise ValueError("Support source already completed")
        return GuardSafetyStateV3.model_validate(
            {
                **data,
                "contract_version": 3,
                "unresolved_support": (*pending, self.pending_control(recorded_at)),
            }
        )


def pending_support(state) -> tuple[PendingSupport, ...]:
    return state.unresolved_support if isinstance(state, GuardSafetyStateV3) else ()
