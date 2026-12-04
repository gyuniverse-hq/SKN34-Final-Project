"""Qualified Guard gateway; the runtime service owns configuration and activation."""

import asyncio
import copy
import math

from app.services.input_guard_policy_service import review_guard_policy
from app.services.input_guard_qualification_service import (
    inspect_qualified,
    qualification_main_version,
    qualification_questions,
    qualify_inspection,
)
from app.services.input_guard_service import resolve_guard


class InputGuardGateway:
    def __init__(self, engine, candidate, *, inspection_seconds, parent_seconds):
        if (
            engine.contract_version != 3
            or engine.question_version != qualification_main_version(candidate)
            or any(
                type(v) not in (int, float) or not math.isfinite(v) or v <= 0
                for v in (inspection_seconds, parent_seconds)
            )
            or inspection_seconds >= parent_seconds
        ):
            raise ValueError("Guard requires a qualified candidate and bounded cleanup budget")
        qualification_questions(candidate, ())
        self.engine, self.candidate = engine, copy.deepcopy(candidate)
        self.inspection_seconds, self.parent_seconds = inspection_seconds, parent_seconds

    async def inspect(self, adapter, *, parent_deadline):
        return await inspect_qualified(
            self.engine,
            adapter,
            self.candidate,
            deadline=min(
                asyncio.get_running_loop().time() + self.inspection_seconds, parent_deadline
            ),
        )

    async def recheck_caution(self, resolution, adapter):
        """Reuse observations when current capability can only restrict an admitted M1."""
        if resolution.action != "ALLOW_WITH_CAUTION":
            return resolution
        sources = await adapter.qualification_sources()
        inspection, facts = qualify_inspection(
            resolution.inspection,
            resolution.inspection.qualification,
            sources,
            candidate=self.candidate,
        )
        return resolve_guard(inspection, review_guard_policy(inspection, facts))
