"""I-01C offline storage candidates. Existing v1 writers/readers remain authoritative."""

from dataclasses import dataclass, field
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import ConfigDict, Field, model_validator
from pydantic.alias_generators import to_camel

from app.schemas.consultation_parent import ConsultationParent, ParentTask
from app.schemas.consultation_request import (
    BoundReference,
    CanonicalRequestState,
    Capability,
    Condition,
    ConditionField,
    Identifier,
    MemoryNeed,
    OutputRequirements,
    ReadOperation,
    RequestModel,
    ResultSnapshot,
    Revision,
    StyleCondition,
    StyleReadFocus,
    Text,
    UnresolvedRequirement,
)
from app.schemas.conversation import (
    ConversationVersion,
    StoredConversationContext,
    StoredMemoryRef,
)

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class StoredTaskV2(ParentTask):
    """Retain native lifecycle/display fields; new meaning must be supplied explicitly."""

    task_id: Identifier
    goal: Capability
    version: Revision
    operation: ReadOperation
    conditions: tuple[Condition, ...]
    requirements: OutputRequirements
    bound_references: tuple[BoundReference, ...] = ()
    cleared_condition_fields: tuple[ConditionField, ...] = ()
    memory_needs: tuple[MemoryNeed, ...] = ()
    style_focus: StyleReadFocus | None = None
    style_conditions: tuple[StyleCondition, ...] | None = None
    unresolved_requirements: tuple[UnresolvedRequirement, ...] = ()
    contract_fingerprint: Digest


class StoredParentV2(ConsultationParent):
    schema_version: Literal[2] = 2
    version: Revision
    tasks: list[StoredTaskV2] = Field(default_factory=list, max_length=5)


class StoredResultSnapshot(ResultSnapshot):
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        serialize_by_alias=True,
        extra="forbid",
        frozen=True,
    )
    source_turn_id: UUID
    origin_conversation_version: ConversationVersion
    plan_id: UUID
    source_task_version: Revision
    task_contract_fingerprint: Digest


class StoredConversationContextV2(StoredConversationContext):
    schema_version: Literal[2] = 2
    consultation_parent: StoredParentV2 | None = None
    reference_results: tuple[StoredResultSnapshot, ...] = Field(default=(), max_length=5)
    active_reference_snapshot_id: Identifier | None = None
    selection_revision: Revision | None = None

    @model_validator(mode="after")
    def reference_identities(self) -> Self:
        ids = [snapshot.snapshot_id for snapshot in self.reference_results]
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate result snapshot")
        if self.active_reference_snapshot_id is not None:
            active = [
                s
                for s in self.reference_results
                if s.snapshot_id == self.active_reference_snapshot_id and s.active
            ]
            if len(active) != 1:
                raise ValueError("Missing active result snapshot")
        return self


class MemoryFence(RequestModel):
    epoch: ConversationVersion
    versions: dict[str, Revision] = Field(default_factory=dict)
    generation: Identifier | None = None


@dataclass(frozen=True)
class ServerConversationState:
    """Private G7 preparation facts; never decoded from public request JSON."""

    owner_id: str
    conversation_id: UUID
    request_id: UUID
    conversation_version: int
    turn_id: UUID
    raw: dict = field(repr=False)
    request_state: CanonicalRequestState = field(repr=False)
    memory_fence: MemoryFence = field(repr=False)
    raw_fingerprint: str
    request_fingerprint: str
    state_fingerprint: str
    memory_fingerprint: str
    recommendation_evidence_json: str | None = field(default=None, repr=False)
    recommendation_evidence_fingerprint: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class NextConversationState:
    """Candidate data only. The existing G7 transaction remains the sole committer."""

    owner_id: str
    conversation_id: UUID
    request_id: UUID
    base_version: int
    source_fingerprint: str
    context: StoredConversationContextV2 = field(repr=False)
    context_fingerprint: str


@dataclass(frozen=True)
class LegacyTaskInfo:
    task_id: str
    capability: str
    operation: str | None
    # None means unknown; it is not an empty condition set or default output request.
    conditions: None = None
    requirements: None = None


@dataclass(frozen=True)
class StateReadResult:
    status: Literal["complete", "partial", "blocked"]
    context: StoredConversationContext | StoredConversationContextV2 | None
    public_context: dict | None
    request_state: CanonicalRequestState | None
    issues: tuple[str, ...] = ()
    legacy_tasks: tuple[LegacyTaskInfo, ...] = ()
    requires_reference_revalidation: bool = True
    grants_execution: Literal[False] = False


class SessionCompletionBinding(RequestModel):
    session_id: UUID
    result_set_id: UUID
    state_version: Revision


class CompletionReceipt(RequestModel):
    """Server-extracted DB facts, not a client request or an execution capability."""

    owner_id: Text = Field(repr=False)
    conversation_id: UUID
    thread_id: UUID
    request_id: UUID
    status: Literal["IN_PROGRESS", "COMMITTED", "INTERRUPTED", "FAILED"]
    base_version: ConversationVersion
    committed_version: ConversationVersion | None = None
    turn_id: UUID | None = None
    context_fingerprint: Digest | None = None
    checkpoint_id: Identifier | None = None
    accepted_checkpoint_version: ConversationVersion | None = None
    memory_epoch: ConversationVersion
    memory_refs: tuple[StoredMemoryRef, ...] = ()
    memory_generation: Identifier | None = None
    session: SessionCompletionBinding | None = None


class CheckpointEvidence(RequestModel):
    checkpoint_id: Identifier
    thread_id: UUID
    request_id: UUID
    execution_status: Literal["running", "done", "failed"]


@dataclass(frozen=True)
class CompletionReadiness:
    display_replay_allowed: bool
    session_status: Literal["unavailable", "requires_native_authorization"]
    issues: tuple[str, ...] = ()
    grants_execution: Literal[False] = False


@dataclass(frozen=True)
class StateTransitionPlan:
    original: dict = field(repr=False)
    candidate: dict = field(repr=False)
    original_fingerprint: str
    candidate_fingerprint: str
    base_conversation_version: int
    public_shape_changed: bool
    # Actual enablement, persistence/CAS and native session authorization are outside this module.
    activation_performed: Literal[False] = False
