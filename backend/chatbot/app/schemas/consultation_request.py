"""I-01A request-local data only; not a wire format or an execution permission.

SemanticProposal is model-supplied. RequestEnvelope is supplied separately by the
server after canonical context preparation. No memory reader, owner, execution
token, budget or persistent v2 state is accepted in either model output.
"""

from dataclasses import dataclass
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

from app.schemas.catalog import ColorFamily
from app.schemas.chat import ChatRequest
from app.schemas.consultation_parent import (
    ConsultationChange,
    GoalKind,
    ProductOperation,
    QuestionChange,
)
from app.schemas.consultation_task import ProductRequirement
from app.schemas.skincare_recommendation import SkincareToolInput, SkinGoal, SkinType
from app.schemas.specialist_read import StyleReadFocus
from app.schemas.style_recipe import StyleCondition, Zone
from app.schemas.supervisor import ScreenContext, SearchPlan

Capability = GoalKind | Literal["general"]
ReadOperation = (
    ProductOperation
    | Literal[
        "explain",
        "price",
        "ingredient_check",
        "ingredient_compare",
        "recommend_profile",
        "consult",
        "guide",
        "registered_products",
        "step",
        "advice",
        "recommend_missing",
        "refine_missing",
    ]
)
ConditionField = Literal[
    "product_requirement",
    "category",
    "product_type",
    "max_price_krw",
    "price_basis",
    "ingredient_conditions",
    "texture",
    "fragrance_free",
    "moisturizing",
    "query",
    "skin_type",
    "skin_goals",
    "ar_option",
]
Text = Annotated[str, Field(min_length=1, max_length=2000, pattern=r"\S")]
Identifier = Annotated[str, Field(min_length=1, max_length=128, pattern=r"\S")]
Revision = Annotated[int, Field(strict=True, ge=1)]


class RequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ProductReference(RequestModel):
    kind: Literal["product"] = "product"
    product_id: Identifier
    option_id: Identifier | None = None
    shade_id: Identifier | None = None


class LookReference(RequestModel):
    kind: Literal["look"] = "look"
    look_id: Identifier
    look_type: Literal["look", "style"] = "look"


class TaskResultReference(RequestModel):
    kind: Literal["task_result"] = "task_result"
    task_id: Identifier


EntityReference = Annotated[
    ProductReference | LookReference | TaskResultReference, Field(discriminator="kind")
]
DisplayUnit = Literal["product_card", "option_row", "look_card", "task_result"]


class SelectedReference(RequestModel):
    selector: Literal["selected"] = "selected"
    target: Literal["product", "look"]
    revision: Revision


class ResultSetReference(RequestModel):
    selector: Literal["result_set"] = "result_set"
    snapshot_id: Identifier
    revision: Revision
    display_unit: DisplayUnit
    position: Annotated[int, Field(strict=True, ge=1, le=10)]


ReferenceProposal = Annotated[
    SelectedReference | ResultSetReference, Field(discriminator="selector")
]


class ResultSnapshot(RequestModel):
    """Explicit server-confirmed display order; never derive this from legacy IDs."""

    snapshot_id: Identifier
    revision: Revision
    display_unit: DisplayUnit
    entities: tuple[EntityReference, ...] = Field(min_length=1, max_length=10)
    source_task_id: Identifier
    active: bool = True

    @model_validator(mode="after")
    def valid_display(self) -> Self:
        if self.display_unit == "product_card":
            if len(self.entities) > 6 or any(e.kind != "product" for e in self.entities):
                raise ValueError("Product display requires at most six product cards")
            identities = [e.product_id for e in self.entities]
        elif self.display_unit == "option_row":
            if any(e.kind != "product" or e.option_id is None for e in self.entities):
                raise ValueError("Option rows require actual option IDs, not shade IDs")
            identities = [(e.product_id, e.option_id) for e in self.entities]
        elif self.display_unit == "look_card":
            if len(self.entities) > 6 or any(e.kind != "look" for e in self.entities):
                raise ValueError("Look display requires at most six actual look references")
            identities = [(e.look_type, e.look_id) for e in self.entities]
        else:
            if any(e.kind != "task_result" for e in self.entities):
                raise ValueError("Task display requires task result references")
            identities = [e.task_id for e in self.entities]
        if len(set(identities)) != len(identities):
            raise ValueError("Duplicate display identity")
        return self


class BoundReference(RequestModel):
    """A structural binding only. Catalog/access revalidation belongs to I-01B."""

    selector: Literal["selected", "result_set"]
    entity: EntityReference
    revision: Revision
    snapshot_id: Identifier | None = None
    display_unit: DisplayUnit | None = None
    position: Annotated[int, Field(strict=True, ge=1, le=10)] | None = None


class ArOptionRequirement(RequestModel):
    color_family: ColorFamily | None = None
    prefer_lighter: bool = Field(default=False, strict=True)
    limit: Annotated[int, Field(strict=True, ge=1, le=6)] | None = None


def normalize_condition_value(field: ConditionField, value: JsonValue) -> JsonValue:
    """Use existing native field types and limits; no utterance classification."""
    if value is None:
        raise ValueError("Use an explicit clear delta instead of a null condition")
    if field == "product_requirement":
        requirement = ProductRequirement.model_validate(value, strict=True)
        if bool(requirement.kind) == bool(requirement.name_term):
            raise ValueError("Exactly one product kind or literal name term is required")
        return requirement.model_dump(mode="json", exclude_none=True)
    if field == "skin_type":
        from pydantic import TypeAdapter

        return TypeAdapter(SkinType).validate_python(value, strict=True)
    if field == "skin_goals":
        tool_input = SkincareToolInput.model_validate({"goals": value}, strict=True)
        return tool_input.model_dump(mode="json")["goals"]
    if field == "ar_option":
        return ArOptionRequirement.model_validate(value, strict=True).model_dump(mode="json")
    plan = SearchPlan.model_validate({"intent": "search", field: value}, strict=True)
    return plan.model_dump(mode="json")[field]


class Condition(RequestModel):
    field: ConditionField
    value: JsonValue
    origin: Literal["current_user", "prior_user", "approved_memory", "knowledge_proposal"]
    strength: Literal["required", "preference", "advisory"]
    source_ref: Text
    source_quote: Text | None = None
    source_version: Revision | Identifier | None = None

    @field_validator("value")
    @classmethod
    def typed_value(cls, value, info):
        return (
            normalize_condition_value(info.data["field"], value) if "field" in info.data else value
        )

    @model_validator(mode="after")
    def provenance(self) -> Self:
        if self.origin in {"current_user", "prior_user"}:
            if not self.source_quote or self.strength == "advisory":
                raise ValueError("User conditions require an actual quote and user strength")
        elif self.origin == "approved_memory":
            if (
                self.field != "skin_type"
                or self.strength != "preference"
                or not isinstance(self.source_version, int)
            ):
                raise ValueError(
                    "Memory is a versioned skin-profile preference, not a user command"
                )
        elif self.strength != "advisory" or not self.source_version:
            raise ValueError("Knowledge proposals must remain versioned advisory conditions")
        return self


class ConditionDelta(RequestModel):
    field: ConditionField
    action: Literal["keep", "set", "clear", "unknown"]
    value: JsonValue = None
    strength: Literal["required", "preference"] = "required"
    quote: Text

    @model_validator(mode="after")
    def field_value(self) -> Self:
        if self.action == "set":
            normalize_condition_value(self.field, self.value)
        elif self.value is not None:
            raise ValueError("Only set can supply a condition value")
        return self


class OutputRequirements(RequestModel):
    include_explanation: bool = Field(default=True, strict=True)
    include_products: bool = Field(default=True, strict=True)


class RequirementDelta(RequestModel):
    field: Literal["include_explanation", "include_products"]
    value: bool = Field(strict=True)
    quote: Text


class MemoryNeed(RequestModel):
    """Category/purpose only. Does not authorize reading or assert memory use."""

    key: Literal["skin.type", "makeup.color", "inventory.product"] = "skin.type"
    purpose: Literal["recommendation_input"] = "recommendation_input"
    area: Literal["lip", "cheek"] | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def check_area(self):
        if (self.key == "makeup.color") != (self.area is not None):
            raise ValueError("Only a color memory need requires a makeup area")
        return self


class RecommendationInput(RequestModel):
    """Pre-Tool input contract. An unresolved memory slot is not an applied fact."""

    goals: tuple[SkinGoal, ...] = Field(default=(), max_length=7)
    skin_type: SkinType | None = None
    skin_type_source: Literal["user", "approved_memory"] | None = None
    pending_memory: MemoryNeed | None = None
    product_requirement: ProductRequirement | None = None


class UnresolvedRequirement(RequestModel):
    requirement_id: Identifier
    text: Text
    quote: Text


class UnresolvedRequirementChange(RequestModel):
    requirement_id: Identifier
    action: Literal["set", "keep", "clear"]
    quote: Text
    text: Text | None = None

    @model_validator(mode="after")
    def explicit_value(self) -> Self:
        if (self.action == "set") != (self.text is not None):
            raise ValueError("Only set supplies a requirement value")
        return self


class OwnedZoneChange(RequestModel):
    """One-turn declaration, not an inventory write or exact option ownership."""

    zone: Zone
    action: Literal["set", "clear"] = "set"
    status: Literal["present", "missing"] | None = None
    quote: str = Field(min_length=1, max_length=500, pattern=r"\S")

    @model_validator(mode="after")
    def coherent_action(self):
        if (self.action == "set") != (self.status is not None):
            raise ValueError("Only a set declaration requires a status")
        return self


class TaskProposal(RequestModel):
    task_id: Identifier
    capability: Capability
    operation: ReadOperation
    source_quotes: tuple[Text, ...] = Field(min_length=1)
    conditions: tuple[ConditionDelta, ...] = ()
    requirements: tuple[RequirementDelta, ...] = ()
    references: tuple[ReferenceProposal, ...] = ()
    memory_needs: tuple[MemoryNeed, ...] = ()
    depends_on: tuple[Identifier, ...] = ()
    style_focus: StyleReadFocus | None = None
    style_conditions: tuple[StyleCondition, ...] | None = Field(default=None, max_length=7)
    unresolved_requirements: tuple[UnresolvedRequirement, ...] = Field(default=(), max_length=8)
    owned_changes: tuple[OwnedZoneChange, ...] = Field(
        default=(),
        max_length=9,
        exclude_if=lambda value: not value,
    )


class SelectionChange(RequestModel):
    """Meaning only; the server resolves actual Catalog identities, never the model."""

    mode: Literal["name", "other"]
    selection_revision: Revision
    quote: Text


class TaskDelta(ConsultationChange):
    """Reuse the existing task lifecycle; field actions are a distinct namespace."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    read_operation: ReadOperation | None = None
    condition_changes: tuple[ConditionDelta, ...] = ()
    requirement_changes: tuple[RequirementDelta, ...] = ()
    references: tuple[ReferenceProposal, ...] = ()
    memory_needs: tuple[MemoryNeed, ...] | None = None
    style_focus: StyleReadFocus | None = None
    style_conditions: tuple[StyleCondition, ...] | None = Field(default=None, max_length=7)
    unresolved_changes: tuple[UnresolvedRequirementChange, ...] = Field(default=(), max_length=8)
    selection_change: SelectionChange | None = None
    owned_changes: tuple[OwnedZoneChange, ...] = Field(
        default=(),
        max_length=9,
        exclude_if=lambda value: not value,
    )


class QuestionTarget(RequestModel):
    """An existing pending question, scoped independently from result ordinals."""

    task_id: Identifier
    input_key: Literal["ownership", "situation", "selection", "consent"]
    need_id: Identifier | None = None
    parent_version: Revision
    text: str | None = None
    zone: Zone | None = None


class TaskSnapshot(RequestModel):
    task_id: Identifier
    capability: Capability
    # None / conditions_known=False explicitly represent an incomplete legacy view.
    operation: ReadOperation | None = None
    conditions_known: bool = Field(default=False, strict=True)
    conditions: tuple[Condition, ...] = ()
    # Explicit user withdrawal suppresses lower-priority defaults without deleting evidence.
    cleared_condition_fields: tuple[ConditionField, ...] = ()
    requirements: OutputRequirements = Field(default_factory=OutputRequirements)
    references: tuple[BoundReference, ...] = ()
    memory_needs: tuple[MemoryNeed, ...] = ()
    depends_on: tuple[Identifier, ...] = ()
    style_focus: StyleReadFocus | None = None
    style_conditions: tuple[StyleCondition, ...] | None = Field(default=None, max_length=7)
    unresolved_requirements: tuple[UnresolvedRequirement, ...] = Field(default=(), max_length=8)

    @model_validator(mode="after")
    def explicit_withdrawal(self) -> Self:
        if len(set(self.cleared_condition_fields)) != len(self.cleared_condition_fields):
            raise ValueError("Duplicate cleared field")
        if any(
            c.field in self.cleared_condition_fields and c.origin.endswith("user")
            for c in self.conditions
        ):
            raise ValueError("A cleared field cannot silently suppress a user condition")
        return self


class CanonicalRequestState(RequestModel):
    """Server input, never decoded from SemanticProposal or public context JSON."""

    plan_id: UUID | None = None
    version: Revision = 1
    tasks: tuple[TaskSnapshot, ...] = Field(default=(), max_length=5)
    selected: ScreenContext | None = None
    selection_revision: Revision | None = None
    result_snapshots: tuple[ResultSnapshot, ...] = ()
    pending_questions: tuple[QuestionTarget, ...] = ()

    @model_validator(mode="after")
    def unique_state(self) -> Self:
        for identifiers in (
            [t.task_id for t in self.tasks],
            [s.snapshot_id for s in self.result_snapshots],
            [(q.task_id, q.input_key, q.need_id) for q in self.pending_questions],
        ):
            if len(set(identifiers)) != len(identifiers):
                raise ValueError("Duplicate canonical identity")
        if self.tasks and self.plan_id is None:
            raise ValueError("Existing tasks require a canonical plan ID")
        if any(q.parent_version != self.version for q in self.pending_questions):
            raise ValueError("Stale canonical question")
        if any(q.task_id not in {t.task_id for t in self.tasks} for q in self.pending_questions):
            raise ValueError("Question owner is missing")
        return self


@dataclass(frozen=True)
class RequestEnvelope:
    request: ChatRequest
    state: CanonicalRequestState


class DeviceReportRequest(RequestModel):
    kind: Literal["skin_type"]
    quote: Text


class ReferenceCountHint(RequestModel):
    count: Annotated[int, Field(strict=True, ge=1, le=3)]
    quote: Text


class RecommendationReasonRequest(RequestModel):
    quote: Text


class SemanticProposal(RequestModel):
    mode: Literal["direct", "tasks"]
    answer: Text | None = None
    device_report: DeviceReportRequest | None = None
    recommendation_reason: RecommendationReasonRequest | None = None
    reference_count: ReferenceCountHint | None = None
    plan_id: UUID | None = None
    version: Revision | None = None
    product_set_size: int | None = Field(default=None, strict=True, ge=2, le=5)
    detail_shade_family: ColorFamily | None = None
    new_tasks: tuple[TaskProposal, ...] = Field(default=(), max_length=5)
    changes: tuple[TaskDelta, ...] = Field(default=(), max_length=5)
    question_changes: tuple[QuestionChange, ...] = ()

    @model_validator(mode="after")
    def exclusive_mode(self) -> Self:
        if self.device_report is not None and self.mode != "direct":
            raise ValueError("Device report is available only for a direct response")
        if self.recommendation_reason is not None and (
            self.mode != "direct" or self.device_report is not None
        ):
            raise ValueError("Recommendation reason requires an independent direct response")
        if self.detail_shade_family is not None and (
            self.mode != "tasks"
            or self.product_set_size is not None
            or self.changes
            or self.question_changes
            or len(self.new_tasks) != 1
            or (self.new_tasks[0].capability, self.new_tasks[0].operation) != ("product", "detail")
        ):
            raise ValueError("A shade-family answer needs one product detail read")
        if self.product_set_size is not None and (
            self.mode != "tasks"
            or self.changes
            or self.question_changes
            or len(self.new_tasks) != self.product_set_size
            or any(
                task.capability != "product" or task.operation != "search" or task.depends_on
                for task in self.new_tasks
            )
        ):
            raise ValueError("A product set needs one independent search per requested role")
        work = bool(self.new_tasks or self.changes or self.question_changes)
        if self.mode == "direct":
            if not self.answer or work:
                raise ValueError("Direct response cannot also request specialist work")
        elif self.answer is not None or not work:
            raise ValueError("Task mode requires work and cannot contain a direct response")
        return self


class ValidatedTaskSpec(TaskSnapshot):
    operation: ReadOperation
    conditions_known: Literal[True] = True
    source_quotes: tuple[Text, ...]
    effective_conditions: tuple[Condition, ...]
    recommendation_verification: Literal["not_required", "required"]
    # Verification needs evidence; it does not force a RAG/model call on every recommendation.
    knowledge_for_recommendation: Literal["not_required", "as_needed"]
    recommendation_input: RecommendationInput | None = None
    owned_changes: tuple[OwnedZoneChange, ...] = Field(
        default=(),
        max_length=9,
        exclude_if=lambda value: not value,
    )


class NormalizedTaskChange(RequestModel):
    lifecycle: ConsultationChange
    task: ValidatedTaskSpec | None = None

    @model_validator(mode="after")
    def coherent_lifecycle(self) -> Self:
        if self.lifecycle.operation == "update":
            if self.task is None or self.task.task_id != self.lifecycle.task_id:
                raise ValueError("Update requires the same validated task")
        elif self.task is not None:
            raise ValueError("Withdraw/preserve must not carry executable task changes")
        return self


class ValidatedRequestDecision(RequestModel):
    """Validated request contract, deliberately NOT an executable envelope."""

    mode: Literal["direct", "tasks"]
    request_id: UUID | None = None
    plan_id: UUID | None = None
    version: Revision | None = None
    answer: Text | None = None
    device_report: Literal["skin_type"] | None = None
    recommendation_reason: bool = False
    new_tasks: tuple[ValidatedTaskSpec, ...] = ()
    changes: tuple[NormalizedTaskChange, ...] = ()
    question_changes: tuple[QuestionChange, ...] = ()

    @model_validator(mode="after")
    def exclusive_mode(self) -> Self:
        work = bool(self.new_tasks or self.changes or self.question_changes)
        if self.mode == "direct":
            if not self.answer or work:
                raise ValueError("Direct response and specialist work are mutually exclusive")
        elif self.answer is not None or not work:
            raise ValueError("Task decision cannot also contain a direct response")
        return self
