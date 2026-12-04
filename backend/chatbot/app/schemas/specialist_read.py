"""Request-local specialist focus; never persisted or accepted as execution authority."""

from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.chat import BeautyContext, RecentChatMessage
from app.schemas.compound_consultation import CompoundContext
from app.schemas.owned_look_context import OwnedLookContext
from app.schemas.style_recipe import StyleCondition, StyleContext, Zone


class StyleReadFocus(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    operation: Literal["guide", "step", "advice", "registered_products"]
    zone: Zone | None = None
    advice_kind: Literal["position", "tool", "technique"] | None = None
    step: int | None = Field(default=None, strict=True, ge=1, le=100)
    direction: Literal["next", "previous"] | None = None
    allow_general: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def coherent_focus(self) -> Self:
        step_selectors = int(self.step is not None) + int(self.direction is not None)
        if step_selectors != (1 if self.operation == "step" else 0):
            raise ValueError("A step read requires exactly one of step or direction")
        if self.advice_kind is not None and self.operation != "advice":
            raise ValueError("Advice kind belongs to an advice read")
        if self.operation == "advice" and self.zone is None:
            raise ValueError("Focused advice requires a zone")
        if self.allow_general and self.operation != "advice":
            raise ValueError("General tips are separate from source recipe/product reads")
        return self


class NativeReadContext(BaseModel):
    """Server-prepared inputs included in the execution fingerprint, without credentials."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    style_focus: StyleReadFocus | None = None
    style: StyleContext | None = None
    style_conditions: tuple[StyleCondition, ...] | None = Field(default=None, max_length=7)
    compound: CompoundContext | None = None
    owned: OwnedLookContext | None = None
    show_guidance: bool = Field(default=False, strict=True)
    recent_messages: tuple[RecentChatMessage, ...] = Field(default=(), max_length=8)
    product: BeautyContext | None = None

    @model_validator(mode="after")
    def bounded_history(self) -> Self:
        if sum(len(m.text) for m in self.recent_messages) > 8000:
            raise ValueError("Native history exceeds the existing conversation limit")
        if self.product is not None and self.product.session is not None:
            raise ValueError("Native read context must not carry a Redis session capability")
        return self
