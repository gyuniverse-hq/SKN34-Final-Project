"""Pure ingredient evaluation and read-only lookup orchestration; no catalog mutation."""

import unicodedata

from fastapi import Depends
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.db import get_session
from app.core.errors import ApiError
from app.core.ingredient_alias_approval import (
    IngredientApprovalError,
    get_ingredient_alias_approvals,
)
from app.repositories.ingredient_repository import IngredientRepository
from app.schemas.ingredient import (
    IngredientCondition,
    IngredientDecision,
    IngredientIdentity,
    IngredientLookupResult,
    IngredientReadResult,
)


def normalize_ingredient_name(value: str) -> str:
    """Conservative comparison: preserve punctuation, qualifiers and concentration text."""
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def ingredient_scope_choices(value: str) -> tuple[str, ...]:
    if normalize_ingredient_name(value) in {
        "알코올",
        "알코올 성분",
        "알코올성분",
        "alcohol",
        "alcohols",
    }:
        return ("에탄올", "변성알코올", "지방알코올")
    return ()


def evaluate_ingredient(
    condition: IngredientCondition,
    lookup: IngredientLookupResult,
    query_identity: IngredientIdentity | None = None,
) -> IngredientDecision:
    def decision(verdict, reason, *, evidence_id=None, synthetic=False):
        return IngredientDecision(
            product_id=condition.product_id,
            shade_id=condition.shade_id,
            option_id=condition.option_id,
            ingredient_name=condition.ingredient_name,
            operator=condition.operator,
            verdict=verdict,
            reason=reason,
            evidence_id=evidence_id,
            synthetic=synthetic,
            query_identity=query_identity,
        )

    if lookup.status == "error":
        return decision("ERROR", lookup.error_code)
    scope_ambiguous = bool(ingredient_scope_choices(condition.ingredient_name))
    if lookup.status == "not_found":
        reason = "ingredient_scope_ambiguous" if scope_ambiguous else "evidence_not_found"
        return decision("UNKNOWN", reason)
    evidence = lookup.evidence
    assert evidence is not None  # enforced by the lookup contract
    if not condition.option_id:
        return decision("UNKNOWN", "selection_required", synthetic=evidence.synthetic)
    if (condition.product_id, condition.shade_id, condition.option_id) != (
        evidence.product_id,
        evidence.shade_id,
        evidence.option_id,
    ):
        return decision("UNKNOWN", "selection_mismatch", synthetic=evidence.synthetic)

    def supported(verdict, reason):
        return decision(
            verdict, reason, evidence_id=evidence.evidence_id, synthetic=evidence.synthetic
        )

    if scope_ambiguous:
        return supported("UNKNOWN", "ingredient_scope_ambiguous")
    if evidence.mapping_status != "verified":
        return supported("UNKNOWN", "mapping_not_verified")
    if evidence.source not in {"product_notice", "option_ingredients"}:
        return supported("UNKNOWN", "not_product_ingredient_evidence")
    if evidence.review_status != "verified":
        return supported("UNKNOWN", "evidence_not_reviewed")
    if not evidence.source_ref or not (
        evidence.collected_at or (evidence.reviewed_at and evidence.review_ref)
    ):
        return supported("UNKNOWN", "provenance_incomplete")
    if evidence.ingredient_coverage == "unknown" or not evidence.ingredients:
        return supported("UNKNOWN", "ingredients_unavailable")
    target = normalize_ingredient_name(condition.ingredient_name)
    names = [normalize_ingredient_name(item.name) for item in evidence.ingredients]
    if not target or not all(names):
        return supported("UNKNOWN", "invalid_ingredient_name")
    if target in names or (
        query_identity is not None
        and any(
            item.identity is not None
            and item.identity.mfds_ingredient_id == query_identity.mfds_ingredient_id
            and item.identity.source_hash == query_identity.source_hash
            for item in evidence.ingredients
        )
    ):
        return supported(
            "MATCH" if condition.operator == "includes" else "NOT_MATCH", "ingredient_present"
        )
    # The approved registered-list policy does not waive integrity or identity checks.
    sequences = [item.sequence for item in evidence.ingredients]
    if (
        None in sequences
        or sorted(sequences) != list(range(1, len(sequences) + 1))
        or len(names) != len(set(names))
    ):
        return supported("UNKNOWN", "ingredient_list_inconsistent")
    if query_identity is None or any(item.identity is None for item in evidence.ingredients):
        return supported("UNKNOWN", "ingredient_identity_unresolved")
    if any(
        item.identity.mfds_ingredient_id == query_identity.mfds_ingredient_id
        for item in evidence.ingredients
    ):
        return supported("UNKNOWN", "ingredient_identity_version_mismatch")
    reason = (
        "ingredient_absent"
        if evidence.ingredient_coverage == "full" and evidence.normalization_status == "verified"
        else "ingredient_absent_registered_list"
    )
    return supported("NOT_MATCH" if condition.operator == "includes" else "MATCH", reason)


def to_supervisor_condition(result: IngredientDecision) -> dict[str, str | None]:
    """Project the richer API decision into P0-1 ConditionCheck without cross-service imports."""
    return {
        "condition": result.condition,
        "verdict": result.verdict,
        "productId": result.product_id,
        "reason": result.reason,
    }


class IngredientService:
    def __init__(self, repository: IngredientRepository):
        self._repository = repository

    async def get_ingredients(
        self,
        product_id: str,
        shade_id: str | None,
        option_id: str | None = None,
        ingredient_name: str | None = None,
        operator: str = "includes",
    ) -> IngredientReadResult:
        if ingredient_name is not None and not ingredient_name.strip():
            raise ApiError(400, "Ingredient name is required", "invalid_ingredient")
        try:
            get_ingredient_alias_approvals()
            result = await self._repository.lookup(product_id, shade_id, option_id)
        except IngredientApprovalError as exc:
            raise ApiError(
                503, "Ingredient approval file unavailable", "ingredient_alias_approvals_invalid"
            ) from exc
        except SQLAlchemyError as exc:
            raise ApiError(
                503, "Ingredient source unavailable", "ingredient_lookup_failed"
            ) from exc
        blocking_issues = set(result.issues) - (
            {"source_timezone_unknown"} if result.mapping_status == "directly_reviewed" else set()
        )
        evidence = result.evidence
        if evidence is not None:
            result.ingredient_coverage = evidence.ingredient_coverage
            result.review_status = evidence.review_status
            result.normalization_status = evidence.normalization_status
            result.source = evidence.source_ref
            result.collected_at = evidence.collected_at
            result.evidence_id = evidence.evidence_id
            result.reviewed_at = evidence.reviewed_at
            result.review_ref = evidence.review_ref
            if (
                not blocking_issues
                and evidence.source_ref
                and (evidence.collected_at or (evidence.reviewed_at and evidence.review_ref))
                and evidence.ingredients
            ):
                result.ingredients = evidence.ingredients
                result.status = "ok"
        if ingredient_name:
            condition = IngredientCondition(
                product_id=product_id,
                shade_id=shade_id,
                option_id=result.option_id,
                ingredient_name=ingredient_name,
                operator=operator,
            )
            lookup = (
                IngredientLookupResult(status="ok", evidence=evidence)
                if evidence
                else IngredientLookupResult(status="not_found")
            )
            try:
                identity = (
                    await self._repository.resolve_identity(ingredient_name)
                    if evidence
                    and not blocking_issues
                    and not ingredient_scope_choices(ingredient_name)
                    else None
                )
            except SQLAlchemyError as exc:
                raise ApiError(
                    503, "Ingredient identity source unavailable", "ingredient_lookup_failed"
                ) from exc
            check = evaluate_ingredient(condition, lookup, identity)
            if blocking_issues:
                check.verdict, check.reason = "UNKNOWN", "evidence_requires_review"
            elif evidence is None and check.reason != "ingredient_scope_ambiguous":
                check.reason = result.reason
            result.conditions = [check]
            result.verdict = check.verdict
            # The status continues to represent evidence availability; the reason
            # reflects this specific question, for both verified and unknown verdicts.
            result.reason = check.reason
        if get_settings().is_production and (result.synthetic or (evidence and evidence.synthetic)):
            result.synthetic = True
            result.status, result.verdict = "unknown", "UNKNOWN"
            result.review_status = "unreviewed"
            result.reason = "synthetic_test_only"
            result.ingredients = []
            result.evidence_id = None
            for check in result.conditions:
                check.verdict, check.reason = "UNKNOWN", "synthetic_test_only"
                check.evidence_id = None
        return result


def get_ingredient_service(session: AsyncSession = Depends(get_session)) -> IngredientService:
    return IngredientService(IngredientRepository(session))
