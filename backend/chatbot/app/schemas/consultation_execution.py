"""I-01B private read contracts. Runtime authority/budget never enter wire or model JSON."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal, Self
from uuid import UUID

from pydantic import Field, JsonValue, model_validator

from app.core.request_budget import RequestBudget
from app.schemas.catalog import CheckedScope, ColorFamily, OptionCheck
from app.schemas.chat import Locale
from app.schemas.consultation_request import (
    Capability,
    ConditionField,
    Identifier,
    ProductReference,
    ReadOperation,
    RequestModel,
    Revision,
    Text,
    ValidatedTaskSpec,
)
from app.schemas.consultation_task import (
    ConsultationTaskRequest,
    ConsultationTaskResult,
    TaskBinding,
)
from app.schemas.memory import AppliedColorMemory, AppliedOwnedProductMemory, AppliedSkinTypeMemory
from app.schemas.specialist_read import NativeReadContext
from app.schemas.supervisor import SearchPlan


class MemorySelection(RequestModel):
    memory_id: UUID
    version: Revision
    key: Literal["skin.type", "inventory.product", "makeup.color"] = "skin.type"
    value_fingerprint: Identifier
    area: Literal["lip", "cheek"] | None = Field(default=None, exclude_if=lambda v: v is None)
    family: ColorFamily | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def check_color(self):
        if self.key == "makeup.color":
            if self.area is None or self.family is None:
                raise ValueError("A color selection requires area and family")
        elif self.area is not None or self.family is not None:
            raise ValueError("Color fields require a color selection")
        return self


class MemoryUse(RequestModel):
    selection: MemorySelection
    prompt_dependency: bool = Field(default=False, strict=True)
    application: AppliedSkinTypeMemory | AppliedOwnedProductMemory | AppliedColorMemory | None = (
        None
    )


class SpecialistReadInput(RequestModel):
    """Typed handoff; operation-specific native service adapters are a later stage."""

    message: str = Field(min_length=1, max_length=1000)
    locale: Locale
    task: ValidatedTaskSpec
    product_plan: SearchPlan | None = None
    bindings: tuple[TaskBinding, ...] = ()
    bound_values: dict[str, JsonValue] = Field(default_factory=dict)
    memory_selection: tuple[MemorySelection, ...] = ()
    native_context: NativeReadContext = Field(default_factory=NativeReadContext)


class SpecialistTaskRequest(ConsultationTaskRequest):
    request_id: UUID
    plan_id: UUID
    plan_version: Revision
    operation: ReadOperation
    input_fingerprint: Identifier
    execution_scope_fingerprint: Identifier
    attempt: Revision


class Provenance(RequestModel):
    id: Identifier
    source_kind: Literal[
        "catalog_api", "knowledge", "reviewed_recipe", "registered_metadata", "general_guidance"
    ]
    source_ref: Text
    source_version: Identifier


class ConditionEvidence(RequestModel):
    field: ConditionField
    value_fingerprint: Identifier
    subject: ProductReference
    check: OptionCheck


class DisplayAgreement(RequestModel):
    eligible: tuple[ProductReference, ...] = ()
    reference_only: tuple[ProductReference, ...] = ()
    excluded: tuple[ProductReference, ...] = ()
    requested: tuple[ProductReference, ...] = ()

    @model_validator(mode="after")
    def separate_groups(self) -> Self:
        seen = set()
        for group in (self.eligible, self.reference_only, self.excluded, self.requested):
            for reference in group:
                key = (reference.product_id, reference.option_id, reference.shade_id)
                if key in seen:
                    raise ValueError("An entity cannot appear in conflicting display groups")
                seen.add(key)
        return self


class ResultCoverage(RequestModel):
    scope_fingerprint: Identifier
    complete: bool = Field(strict=True)
    native: CheckedScope | None = None

    @model_validator(mode="after")
    def respect_native_limits(self) -> Self:
        if (
            self.complete
            and self.native
            and (
                not self.native.exhaustive
                or self.native.errors
                or self.native.unidentified_options
                or self.native.checked_options != self.native.candidate_options
                or self.native.stopped_reason != "COMPLETE"
            )
        ):
            raise ValueError("Incomplete native coverage cannot become exhaustive")
        return self


class SpecialistResult(ConsultationTaskResult):
    """Reuse native task identity/payload; an internal outcome is not an evaluation PASS."""

    request_id: UUID
    operation: ReadOperation
    execution_scope_fingerprint: Identifier
    outcome: Literal[
        "fulfilled",
        "no_match",
        "needs_input",
        "unsupported",
        "partial",
        "unknown",
        "error",
        "skipped",
    ]
    condition_checks: tuple[ConditionEvidence, ...] = ()
    provenance: tuple[Provenance, ...] = ()
    display: DisplayAgreement = Field(default_factory=DisplayAgreement)
    coverage: ResultCoverage | None = None
    memory_use: tuple[MemoryUse, ...] = ()


@dataclass(frozen=True)
class ValidatedSpecialistResult:
    result: SpecialistResult
    result_fingerprint: str


@dataclass(frozen=True)
class ExecutionScope:
    request_id: UUID
    plan_id: UUID
    plan_version: int
    principal_key: str = field(repr=False)
    conversation_id: UUID | None = None
    conversation_version: int | None = None

    def __post_init__(self):
        if not isinstance(self.request_id, UUID) or not isinstance(self.plan_id, UUID):
            raise ValueError("Server request/plan IDs are required")
        if (
            type(self.plan_version) is not int
            or self.plan_version < 1
            or not self.principal_key.strip()
        ):
            raise ValueError("Invalid server execution scope")
        if (self.conversation_id is None) != (self.conversation_version is None):
            raise ValueError("Persistent execution needs conversation ID and version together")
        if self.conversation_version is not None and (
            not isinstance(self.conversation_id, UUID)
            or type(self.conversation_version) is not int
            or self.conversation_version < 0
        ):
            raise ValueError("Invalid conversation revision")


@dataclass(frozen=True)
class ExecutionAuthority:
    """Server-created, opaque capability. Guards raise on refusal and return None on success."""

    scope: ExecutionScope
    allowed_reads: frozenset[tuple[Capability, ReadOperation]]
    check_active: Callable[[], Awaitable[None]] = field(repr=False)
    validate_read: Callable[[SpecialistReadInput, RequestBudget], Awaitable[None]] = field(
        repr=False
    )

    def __post_init__(self):
        if not callable(self.check_active) or not callable(self.validate_read):
            raise ValueError("Both active-execution and read-scope guards are required")
        if not isinstance(self.allowed_reads, frozenset) or not self.allowed_reads:
            raise ValueError("Explicit allowed reads are required")


@dataclass(frozen=True)
class ExecutionEnvelope:
    request: SpecialistTaskRequest
    input: SpecialistReadInput
    input_fingerprint: str
    scope_fingerprint: str
    attempt: int
    authority: ExecutionAuthority = field(repr=False)
    budget: RequestBudget = field(repr=False)
