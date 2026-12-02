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
        and (
            condition.reason not in {"ingredient_absent", "ingredient_absent_registered_list"}
            or condition.query_identity is not None
        )
    )


def ingredient_condition_verdict(result: CatalogIngredients, condition: IngredientDecision) -> str:
    """Use the API's common decision only for verified, matching evidence."""
    if result.status == "error" or result.verdict == "ERROR" or condition.verdict == "ERROR":
        return "ERROR"
    if not ingredient_condition_verified(result, condition):
        return "UNKNOWN"
    return condition.verdict
