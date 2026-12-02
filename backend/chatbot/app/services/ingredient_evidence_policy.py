"""Current ingredient decisions; source records remain unchanged for audit."""

from app.schemas.catalog import CatalogIngredients, IngredientDecision


def ingredient_condition_verified(
    result: CatalogIngredients,
    condition: IngredientDecision,
) -> bool:
    return (
        result.verified
        and result.synthetic == condition.synthetic
        and (result.product_id, result.option_id, result.shade_id)
        == (condition.product_id, condition.option_id, condition.shade_id)
    )


def ingredient_condition_verdict(result: CatalogIngredients, condition: IngredientDecision) -> str:
    """Apply the approved complete-list policy only to a verified, matching source."""
    if result.status == "error" or result.verdict == "ERROR" or condition.verdict == "ERROR":
        return "ERROR"
    if not ingredient_condition_verified(result, condition):
        return "UNKNOWN"
    if condition.verdict != "UNKNOWN":
        return condition.verdict
    if condition.reason != "absence_not_verifiable" or condition.query_identity is None:
        return "UNKNOWN"
    if any(
        entry.identity is not None
        and entry.identity.mfds_ingredient_id == condition.query_identity.mfds_ingredient_id
        for entry in result.ingredients
    ):
        return "UNKNOWN"
    return "NOT_MATCH" if condition.operator == "includes" else "MATCH"
