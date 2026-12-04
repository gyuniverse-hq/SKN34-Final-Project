"""Catalog-bound client reports; no claim of physical state or execution authority."""

import json
from hashlib import sha256
from typing import Literal
from uuid import UUID

from pydantic import ConfigDict, Field, StrictBool, model_validator

from app.schemas.chat import ArContext, ArIdentifier
from app.schemas.input_guard import Fingerprint, GuardModel
from app.schemas.session_input_guard import GuardTime, SessionGuardArRef, SessionGuardRef

ArReportZone = Literal[
    "lip",
    "highlighter",
    "contour",
    "blush",
    "eyeshadow",
    "eyeliner",
    "mascara",
    "brow",
    "foundation",
]
AR_SELECTION_ZONES = (
    "lip",
    "highlighter",
    "contour",
    "blush",
    "eyeshadow",
    "eyeliner",
    "mascara",
    "brow",
    "foundation",
)


def registered_selection(context: ArContext, zone: str):
    legacy = getattr(context, zone, None) if zone in AR_SELECTION_ZONES else None
    selected = (context.selections or {}).get(zone)
    if selected is not None and legacy is not None and selected != legacy:
        raise ValueError("Conflicting AR selection sources")
    return selected if selected is not None else legacy


class GuardArCatalogSelection(GuardModel):
    zone: ArReportZone
    product_id: ArIdentifier
    shade_id: ArIdentifier
    label: str = Field(strict=True, min_length=1, max_length=500)
    catalog_fingerprint: Fingerprint


class GuardArRegistration(GuardModel):
    guard_context: SessionGuardRef = Field(repr=False)
    ar_session_id: UUID
    ar_context: ArContext

    @model_validator(mode="after")
    def validate_session_identity(self):
        if self.ar_context.session_id not in (None, self.ar_session_id):
            raise ValueError("AR report session does not match its context")
        return self


class GuardArStateReport(GuardModel):
    model_config = ConfigDict(**GuardModel.model_config, frozen=True)

    owner_id: str = Field(strict=True, min_length=1, max_length=128, repr=False)
    scope_id: UUID
    ar_session_id: UUID
    revision: int = Field(strict=True, ge=1, le=2**53 - 1)
    expires_at: GuardTime
    context: ArContext
    catalog_selections: tuple[GuardArCatalogSelection, ...] = Field(
        max_length=len(AR_SELECTION_ZONES)
    )
    source: Literal["CLIENT_REGISTERED_STATE_REPORT"] = "CLIENT_REGISTERED_STATE_REPORT"
    physical_application_verified: StrictBool = False

    @model_validator(mode="after")
    def exact_selections_only(self):
        expected = {
            (zone, selection.product_id, selection.shade_id)
            for zone in AR_SELECTION_ZONES
            if (selection := registered_selection(self.context, zone)) is not None
        }
        observed = {(s.zone, s.product_id, s.shade_id) for s in self.catalog_selections}
        if (
            self.physical_application_verified
            or observed != expected
            or len(observed) != len(self.catalog_selections)
        ):
            raise ValueError("AR report selections or physical claim changed")
        return self

    def reference(self):
        digest = sha256(
            json.dumps(
                self.model_dump(mode="json"),
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            ).encode()
        ).hexdigest()
        return SessionGuardArRef(
            ar_session_id=self.ar_session_id,
            revision=self.revision,
            source_fingerprint=digest,
            expires_at=self.expires_at,
        )
