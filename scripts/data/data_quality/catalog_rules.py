"""Use VISHUE's existing catalog schema and search projection for affected products."""

from __future__ import annotations

PRODUCT_LIMITS = {
    "id": 64,
    "brand": 100,
    "name": 200,
    "name_ko": 200,
    "category": 20,
    "makeup_zone": 20,
    "texture": 20,
    "search_keyword": 200,
}
SHADE_LIMITS = {
    "product_id": 64,
    "id": 64,
    "name": 100,
    "hex": 7,
    "measure_method": 20,
    "color_source": 20,
    "finish": 20,
}


def storage_types(table):
    """Current physical storage types; lengths share the row validator constants."""
    if table == "products":
        return {
            **{k: f"character varying({v})" for k, v in PRODUCT_LIMITS.items()},
            "position": "integer",
            "price_krw": "integer",
            "volume": "text",
            "description": "text",
            "key_ingredients": "jsonb",
            "tags": "jsonb",
            "image_url": "text",
            "search_text": "text",
        }, {"makeup_zone", "texture"}
    if table == "shades":
        return {
            **{k: f"character varying({v})" for k, v in SHADE_LIMITS.items()},
            "position": "integer",
            "color_confidence": "double precision",
        }, {"measure_method", "color_source", "color_confidence", "finish"}
    raise ValueError("Unsupported storage table")


def validate_product(product, shades):
    # These imports are intentionally lazy. Run with backend/api's project
    # environment, not an unrelated Python installation.
    from pydantic import ValidationError

    from app.repositories.catalog_repository import build_search_text
    from app.schemas.catalog import CatalogBundle, Product, Shade
    from app.services.catalog_service import validate_catalog

    issues = []

    def add(table, row, code, field, message):
        key = [row["id"]] if table == "products" else [row["product_id"], row["id"]]
        issues.append(
            {"table": table, "key": key, "code": code, "field": field, "message": message}
        )

    def check_storage(row, table, limits):
        for field, bound in limits.items():
            value = row[field]
            if value is not None and (not isinstance(value, str) or len(value) > bound):
                add(
                    table, row, "storage_length", field, f"Expected text at most {bound} characters"
                )
        if type(row["position"]) is not int or not 0 <= row["position"] <= 2147483647:
            add(table, row, "position", "position", "Position must be a nonnegative PostgreSQL int")

    def pydantic_issues(table, row, error):
        for detail in error.errors(include_input=False, include_url=False):
            add(table, row, "schema", ".".join(map(str, detail["loc"])), detail["type"])

    check_storage(product, "products", PRODUCT_LIMITS)
    shade_models = []
    for shade in shades:
        check_storage(shade, "shades", SHADE_LIMITS)
        if not isinstance(shade["name"], str) or not shade["name"].strip():
            add("shades", shade, "shade_name", "name", "Nonempty shade name required")
        confidence = shade["color_confidence"]
        if confidence is not None and (
            type(confidence) not in (int, float) or not 0 <= confidence <= 1
        ):
            add("shades", shade, "confidence", "color_confidence", "Expected number from 0 to 1")
        try:
            model = Shade.model_validate(
                {k: v for k, v in shade.items() if k not in ("product_id", "position")}, strict=True
            )
            shade_models.append(model)
        except ValidationError as exc:
            pydantic_issues("shades", shade, exc)
    values = {k: v for k, v in product.items() if k not in ("position", "search_text")}
    values["shades"] = shade_models
    for field in ("brand", "name", "name_ko", "search_keyword", "image_url"):
        if not isinstance(product[field], str) or not product[field].strip():
            add("products", product, "required_text", field, "Nonempty catalog field required")
    if type(product["price_krw"]) is not int or not 0 < product["price_krw"] <= 2147483647:
        add("products", product, "price", "price_krw", "Expected positive PostgreSQL integer")
    try:
        model = Product.model_validate(values, strict=True)
    except ValidationError as exc:
        pydantic_issues("products", product, exc)
        return issues, None
    if len(shade_models) == len(shades):
        try:
            validate_catalog(CatalogBundle(products=[model]))
        except ValueError as exc:
            add("products", product, "import_contract", None, str(exc))
    return issues, build_search_text(model) if not issues else None
