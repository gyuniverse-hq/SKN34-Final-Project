"""Internal, bounded product review facts. No efficacy or current-offer decision."""

from datetime import datetime
from typing import Literal

from pydantic import ConfigDict, Field, model_validator

from app.schemas.base import ApiModel
from app.schemas.catalog import Product
from app.schemas.skincare import HybridResponse, SkincareProfileRequest


class ProductFactSearch(ApiModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    category: Literal["lip", "cheek", "eye", "base", "skincare", "suncare"]
    query: str = Field(default="", max_length=80)
    product_type: Literal["foundation", "cushion"] | None = None
    max_price_krw: int | None = Field(default=None, alias="maxPriceKRW", ge=0)
    product_ids: list[str] | None = Field(default=None, max_length=6)
    limit: int = Field(default=6, ge=1, le=6)
    skincare: SkincareProfileRequest | None = None

    @model_validator(mode="after")
    def scope(self):
        if self.product_type and self.category != "base":
            raise ValueError("Base product type requires base category")
        if self.skincare is not None and self.category != "skincare":
            raise ValueError("Skincare evidence requires skincare category")
        return self


class ProductReviewFact(ApiModel):
    evidence_id: str
    product_id: str
    title: str
    text: str
    source_type: Literal["collected_review_summary"] = "collected_review_summary"
    source: str
    source_version: str
    collected_at: datetime


class ProductFacts(ApiModel):
    product: Product
    facts: list[ProductReviewFact] = Field(max_length=6)


class ProductFactResponse(ApiModel):
    products: list[ProductFacts] = Field(max_length=6)
    exhaustive: Literal[False] = False
    recommendation: HybridResponse | None = Field(default=None, exclude_if=lambda v: v is None)
