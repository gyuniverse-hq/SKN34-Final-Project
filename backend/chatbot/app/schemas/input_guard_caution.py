"""Server-only persisted proof for a medical caution answer, never an API capability."""

from typing import Literal

from pydantic import Field, model_validator

from app.schemas.input_guard import Fingerprint, GuardModel
from app.schemas.input_guard_review import GuardBinding
from app.schemas.knowledge import Location


class CautionSourceProof(GuardModel):
    evidence_id: str = Field(min_length=1, max_length=32)
    location: Location
    approval_fingerprint: Fingerprint
    expires_at: float = Field(strict=True, gt=0, allow_inf_nan=False)


class CautionEvidenceReceipt(GuardModel):
    version: Literal[1, 2, 3] = 2
    binding: GuardBinding
    input_text_fingerprint: Fingerprint
    answer_fingerprint: Fingerprint
    knowledge_fingerprint: Fingerprint
    kind: Literal["LIMITED", "GROUNDED"]
    sources: list[CautionSourceProof] = Field(default_factory=list)
    catalog_fingerprint: Fingerprint | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def source_identity(self):
        ids = [source.evidence_id for source in self.sources]
        if bool(self.sources) != (self.kind == "GROUNDED") or len(ids) != len(set(ids)):
            raise ValueError("Caution receipt requires unique, applicable evidence")
        if (self.version == 3) != (self.catalog_fingerprint is not None):
            raise ValueError("Caution catalog evidence requires version 3")
        return self
