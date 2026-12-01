"""Merge env experiment settings with admin DB overrides."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.repositories.admin_repository import AdminRepository

EXPERIMENTS_KEY = "experiments"
Mode = Literal["legacy", "collect", "model", "experiment"]


@dataclass(frozen=True)
class EffectiveExperiments:
    ar_palette_mode: Mode
    ar_palette_experiment: str
    cart_recommendation_experiment: str
    source: Literal["env", "override"]
    updated_at: datetime | None = None


def from_settings(settings: Settings) -> EffectiveExperiments:
    return EffectiveExperiments(
        ar_palette_mode=settings.ar_palette_mode,
        ar_palette_experiment=settings.ar_palette_experiment or "",
        cart_recommendation_experiment=settings.cart_recommendation_experiment or "",
        source="env",
    )


def merge(
    settings: Settings,
    override: dict | None,
    updated_at: datetime | None = None,
) -> EffectiveExperiments:
    base = from_settings(settings)
    if not override:
        return base
    mode = override.get("arPaletteMode") or override.get("ar_palette_mode") or base.ar_palette_mode
    if mode not in {"legacy", "collect", "model", "experiment"}:
        mode = base.ar_palette_mode
    ar_exp = override.get(
        "arPaletteExperiment",
        override.get("ar_palette_experiment", base.ar_palette_experiment),
    )
    cart_exp = override.get(
        "cartRecommendationExperiment",
        override.get("cart_recommendation_experiment", base.cart_recommendation_experiment),
    )
    return EffectiveExperiments(
        ar_palette_mode=mode,  # type: ignore[arg-type]
        ar_palette_experiment=str(ar_exp or ""),
        cart_recommendation_experiment=str(cart_exp or ""),
        source="override",
        updated_at=updated_at,
    )


async def load_effective(
    session: AsyncSession | None, settings: Settings
) -> EffectiveExperiments:
    if session is None:
        return from_settings(settings)
    row = await AdminRepository(session).runtime_setting(EXPERIMENTS_KEY)
    return merge(settings, row.value_json if row else None, row.updated_at if row else None)
