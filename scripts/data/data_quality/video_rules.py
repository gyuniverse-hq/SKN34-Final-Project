"""Pure video, mapping and look quality rules; advisory only, no DB writes."""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from datetime import datetime

from quality_gate import require

HEX = re.compile(r"#[0-9A-Fa-f]{6}")
YOUTUBE_ID = re.compile(r"[A-Za-z0-9_-]{11}")
MATCH_STATUSES = {"candidate", "confirmed", "rejected", "needs_review"}
LINK_TYPES = {"direct", "merged", "split", "corrected"}
PROJECTION = {
    "products": ("id", "tags"),
    "shades": ("product_id", "id", "name", "hex", "measure_method", "color_source"),
    "raw_oy_product": ("goods_no",),
    "raw_oy_product_option": ("option_id", "goods_no", "shade_code", "shade_name", "delisted_at"),
    "raw_oy_option_color": ("option_id", "collected_at", "hex_code", "color_method"),
    "raw_yt_product": ("yt_product_id", "brand_name", "product_name", "price_krw", "hex_code"),
    "raw_yt_product_mention": (
        "source_row_id",
        "yt_product_id",
        "source_product_record_id",
        "source",
        "video_id",
        "mention_number",
        "source_payload",
    ),
    "yt_oy_product_match": (
        "match_id",
        "yt_product_id",
        "oy_goods_no",
        "oy_option_id",
        "candidate_rank",
        "match_method",
        "similarity_score",
        "decision_status",
        "reviewer",
        "decided_at",
    ),
    "yt_catalog_product_link": (
        "source_yt_product_id",
        "serving_product_id",
        "link_type",
        "evidence_url",
    ),
    "youtube_videos": ("id", "video_id", "start_seconds"),
    "makeup_looks": (
        "id",
        "video_id",
        "look_type",
        "style_group",
        "style_tag",
        "celebrity_id",
        "catalog_title",
        "catalog_position",
        "catalog_start_seconds",
        "catalog_link_status",
        "is_catalog_published",
    ),
    "look_products": ("id", "look_id", "product_id", "shade_id", "verified"),
    "look_ar_settings": ("look_id", "makeup_zone", "hex", "intensity", "texture"),
    "look_video_tags": (
        "video_id",
        "review_status",
        "rubric_version",
        "attributes",
        "free_tags",
        "evidence",
    ),
}
PRIMARY_KEYS = {
    "products": ("id",),
    "shades": ("product_id", "id"),
    "raw_oy_product": ("goods_no",),
    "raw_oy_product_option": ("option_id",),
    "raw_oy_option_color": ("option_id", "collected_at"),
    "raw_yt_product": ("yt_product_id",),
    "raw_yt_product_mention": ("source_row_id",),
    "yt_oy_product_match": ("match_id",),
    "yt_catalog_product_link": ("source_yt_product_id", "serving_product_id"),
    "youtube_videos": ("id",),
    "makeup_looks": ("id",),
    "look_products": ("id",),
    "look_ar_settings": ("look_id", "makeup_zone"),
    "look_video_tags": ("video_id",),
}


def text(value):
    return isinstance(value, str) and bool(value.strip())


def number(value, lower, upper):
    return type(value) in (int, float) and lower <= value <= upper and math.isfinite(value)


def build_codebook(raw):
    """Preserve allowed choices and cardinality of the current repository codebook."""
    require(isinstance(raw, dict) and text(raw.get("rubric_version")), "Invalid codebook")
    fields = {}
    for _, group in raw["groups"]:
        for item in group:
            require(isinstance(item, list) and 3 <= len(item) <= 5, "Invalid codebook row")
            key, _, choices = item[:3]
            # Existing codebook rows omit the fourth flag for single-choice
            # fields. The fifth optional flag is not the cardinality flag.
            multiple = item[3] if len(item) >= 4 else False
            require(
                key not in fields and isinstance(choices, dict) and type(multiple) is bool,
                "Invalid codebook field",
            )
            fields[key] = {"values": set(choices), "multiple": multiple}
    scores = tuple(raw["scores"])
    require(len(scores) == len(set(scores)) and all(text(v) for v in scores), "Invalid scores")
    return {"version": raw["rubric_version"], "scores": scores, "fields": fields}


def serving_option_fallback(product_id, option_id, options, shades, color):
    """Use the identical existing resolver, not a second similarity heuristic."""
    from app.core.video_shade_resolution import (
        RawShadeColor,
        RawShadeOption,
        ServingShade,
        resolve_confirmed_shade_fallback,
    )

    return resolve_confirmed_shade_fallback(
        product_id=product_id,
        raw_option_id=option_id,
        options=[
            RawShadeOption(r["option_id"], r["goods_no"], r["shade_code"], r["shade_name"])
            for r in options
        ],
        shades=[
            ServingShade(
                r["product_id"],
                r["id"],
                r["name"],
                r["hex"],
                r["measure_method"],
                r["color_source"],
            )
            for r in shades
        ],
        color=RawShadeColor(color["hex_code"], color["color_method"]) if color else None,
    )


def audit_video_projection(tables, codebook):
    """Inspect the supplied complete projection; unresolved identity is review-only."""
    require(set(tables) == set(PROJECTION), "Missing or unexpected video projection tables")
    indexes = {}
    findings = []

    def add(severity, code, table, row, message):
        findings.append(
            {
                "severity": severity,
                "code": code,
                "table": table,
                "key": [row[k] for k in PRIMARY_KEYS[table]],
                "message": message,
            }
        )

    def error(condition, code, table, row, message):
        if not condition:
            add("ERROR", code, table, row, message)

    def review(condition, code, table, row, message):
        if not condition:
            add("REVIEW", code, table, row, message)

    for table, columns in PROJECTION.items():
        expected = set(columns)
        if table == "look_video_tags":
            expected.update(codebook["scores"])
        require(isinstance(tables[table], list), f"Invalid rows: {table}")
        indexed = {}
        for row in tables[table]:
            require(isinstance(row, dict) and set(row) == expected, f"Invalid projection: {table}")
            for field, value in row.items():
                if field not in {"source_payload", "attributes", "free_tags", "evidence", "tags"}:
                    require(
                        not isinstance(value, (dict, list)),
                        f"Expected scalar field: {table}.{field}",
                    )
            key = tuple(row[k] for k in PRIMARY_KEYS[table])
            if table == "yt_oy_product_match":
                require(type(key[0]) is int and 0 < key[0] < 2**63, "Invalid match identity")
            else:
                require(all(text(v) for v in key), f"Invalid key: {table}")
            require(key not in indexed, f"Duplicate primary key: {table}")
            indexed[key] = row
        indexes[table] = indexed

    def keys(table):
        return indexes[table]

    def has(table, *key):
        return tuple(key) in keys(table)

    def duplicates(table, fields):
        counts = Counter(tuple(r[k] for k in fields) for r in tables[table])
        for row in tables[table]:
            error(
                counts[tuple(row[k] for k in fields)] == 1,
                "duplicate_business_key",
                table,
                row,
                f"Duplicate {', '.join(fields)}",
            )

    duplicates("youtube_videos", ("video_id",))
    duplicates("makeup_looks", ("video_id",))
    duplicates("raw_yt_product_mention", ("source_product_record_id",))
    duplicates("raw_yt_product_mention", ("source", "video_id", "mention_number"))
    duplicates("yt_oy_product_match", ("yt_product_id", "oy_goods_no", "oy_option_id"))
    duplicates("look_products", ("look_id", "product_id", "shade_id"))

    for row in tables["raw_yt_product"]:
        t = "raw_yt_product"
        price, color = row["price_krw"], row["hex_code"]
        error(
            text(row["brand_name"]) and text(row["product_name"]),
            "raw_name",
            t,
            row,
            "Research product name and brand required",
        )
        error(
            price is None or type(price) is int and 0 <= price <= 2**31 - 1,
            "raw_price",
            t,
            row,
            "Raw price must be null or a nonnegative integer",
        )
        error(
            color is None or isinstance(color, str) and bool(HEX.fullmatch(color)),
            "raw_hex",
            t,
            row,
            "Raw HEX format invalid",
        )

    external_ids = {r["video_id"] for r in tables["youtube_videos"]}
    for row in tables["raw_yt_product_mention"]:
        t = "raw_yt_product_mention"
        error(
            has("raw_yt_product", row["yt_product_id"]),
            "mention_product_fk",
            t,
            row,
            "Mention references missing research product",
        )
        error(
            text(row["source_product_record_id"]) and text(row["source"]),
            "source_identity",
            t,
            row,
            "Missing source record identity",
        )
        error(
            isinstance(row["video_id"], str) and bool(YOUTUBE_ID.fullmatch(row["video_id"])),
            "youtube_id",
            t,
            row,
            "Invalid external YouTube ID",
        )
        error(
            type(row["mention_number"]) is int and row["mention_number"] > 0,
            "mention_number",
            t,
            row,
            "Invalid mention number",
        )
        error(
            row["source_payload"] is None or isinstance(row["source_payload"], dict),
            "source_payload",
            t,
            row,
            "Source display payload must be object or null",
        )
        review(
            row["video_id"] in external_ids,
            "video_registration",
            t,
            row,
            "External video is not registered; verify scope",
        )

    confirmed = Counter(
        r["yt_product_id"]
        for r in tables["yt_oy_product_match"]
        if r["decision_status"] == "confirmed"
    )
    explicit_sources = {r["source_yt_product_id"] for r in tables["yt_catalog_product_link"]}
    for row in tables["raw_yt_product"]:
        yt_id = row["yt_product_id"]
        direct = keys("products").get((yt_id,))
        if (
            direct is not None
            and yt_id.startswith("yt-")
            and not (confirmed[yt_id] or yt_id in explicit_sources)
        ):
            # The actual API's same-ID serving path requires a youtube tag.
            tags = direct["tags"]
            review(
                isinstance(tags, list) and "youtube" in tags,
                "direct_serving_tag",
                "raw_yt_product",
                row,
                "Same-ID serving product lacks the YouTube resolver tag",
            )
    options_by_goods, shades_by_product = defaultdict(list), defaultdict(list)
    for source_option in tables["raw_oy_product_option"]:
        options_by_goods[source_option["goods_no"]].append(source_option)
    for shade in tables["shades"]:
        shades_by_product[shade["product_id"]].append(shade)
    latest = {}
    for color in tables["raw_oy_option_color"]:
        collected = datetime.fromisoformat(color["collected_at"])
        require(collected.tzinfo is None, "Unexpected raw color timestamp timezone")
        option_id = color["option_id"]
        if option_id not in latest or collected > latest[option_id][0]:
            latest[option_id] = (collected, color)
    for row in tables["yt_oy_product_match"]:
        t = "yt_oy_product_match"
        yt, goods, option = row["yt_product_id"], row["oy_goods_no"], row["oy_option_id"]
        error(row["decision_status"] in MATCH_STATUSES, "match_status", t, row, "Invalid status")
        error(
            has("raw_yt_product", yt) and has("raw_oy_product", goods),
            "match_product_fk",
            t,
            row,
            "Missing research or OY product",
        )
        candidate = keys("raw_oy_product_option").get((option,)) if option is not None else None
        if option is not None:
            error(
                candidate is not None and candidate["goods_no"] == goods,
                "option_owner",
                t,
                row,
                "Option missing or belongs to a different product",
            )
        score = row["similarity_score"]
        review(
            score is None or number(score, 0, 1),
            "similarity_scale",
            t,
            row,
            "Similarity score scale needs confirmation",
        )
        if row["decision_status"] == "confirmed":
            error(
                confirmed[yt] == 1,
                "multiple_confirmations",
                t,
                row,
                "Research product has multiple confirmed OY matches",
            )
            review(
                text(row["reviewer"]) and text(row["decided_at"]),
                "confirmation_review",
                t,
                row,
                "Confirmation lacks explicit review metadata",
            )
            review(
                isinstance(goods, str) and has("products", "oy-" + goods.lower()),
                "not_served",
                t,
                row,
                "Confirmed raw OY target has no serving product",
            )
            if (
                isinstance(goods, str)
                and has("products", "oy-" + goods.lower())
                and candidate is not None
                and candidate["goods_no"] == goods
            ):
                pid = "oy-" + goods.lower()
                exact = has("shades", pid, option)
                if not exact:
                    # The production repository only attempts fallback on active
                    # source options and uses the latest color even if HEX is NULL.
                    color = latest.get(option, (None, None))[1]
                    resolved = None
                    if candidate["delisted_at"] is None and color is not None:
                        resolved = serving_option_fallback(
                            pid, option, options_by_goods[goods], shades_by_product[pid], color
                        )
                    review(
                        resolved is not None,
                        "unresolved_confirmed_shade",
                        t,
                        row,
                        "Confirmed raw option has no exact or evidence-resolved serving shade",
                    )

    for row in tables["yt_catalog_product_link"]:
        t = "yt_catalog_product_link"
        error(
            has("raw_yt_product", row["source_yt_product_id"])
            and has("products", row["serving_product_id"]),
            "catalog_link_fk",
            t,
            row,
            "Explicit link references missing source or product",
        )
        error(row["link_type"] in LINK_TYPES, "catalog_link_type", t, row, "Invalid link type")
        review(text(row["evidence_url"]), "link_evidence", t, row, "Link evidence needs review")

    for row in tables["youtube_videos"]:
        t = "youtube_videos"
        error(
            isinstance(row["video_id"], str) and bool(YOUTUBE_ID.fullmatch(row["video_id"])),
            "youtube_id",
            t,
            row,
            "Invalid external YouTube ID",
        )
        error(
            type(row["start_seconds"]) is int and row["start_seconds"] >= 0,
            "video_start",
            t,
            row,
            "Invalid player start",
        )
    for row in tables["makeup_looks"]:
        t = "makeup_looks"
        error(has("youtube_videos", row["video_id"]), "look_video_fk", t, row, "Missing video")
        kind = row["look_type"]
        style, tag, celeb = row["style_group"], row["style_tag"], row["celebrity_id"]
        link = row["catalog_link_status"]
        valid = (
            kind is None
            and style is None
            and tag is None
            and celeb is None
            and link is None
            or kind == "style"
            and text(style)
            and text(tag)
            and celeb is None
            and link is None
            or kind == "celebrity"
            and text(celeb)
            and style is None
            and tag is None
        )
        error(valid, "look_classification", t, row, "Invalid style/celebrity classification")
        error(
            link in (None, "metadata_available", "needs_review"),
            "look_link_status",
            t,
            row,
            "Invalid catalog link status",
        )
        for field in ("catalog_position", "catalog_start_seconds"):
            value = row[field]
            error(
                value is None or type(value) is int and value >= 0,
                "catalog_nonnegative",
                t,
                row,
                f"Invalid {field}",
            )
        error(
            type(row["is_catalog_published"]) is bool,
            "publish_type",
            t,
            row,
            "Invalid publish flag",
        )
        if row["is_catalog_published"] is True:
            error(
                kind is not None
                and text(row["catalog_title"])
                and row["catalog_position"] is not None
                and (kind != "celebrity" or link is not None),
                "publication_contract",
                t,
                row,
                "Published look lacks required curation",
            )

    for row in tables["look_products"]:
        t = "look_products"
        error(has("makeup_looks", row["look_id"]), "look_product_fk", t, row, "Missing look")
        pid, shade = row["product_id"], row["shade_id"]
        error(pid is None or has("products", pid), "product_fk", t, row, "Missing serving product")
        error(
            shade is None or pid is not None and has("shades", pid, shade),
            "shade_owner",
            t,
            row,
            "Shade does not belong to linked product",
        )
        error(type(row["verified"]) is bool, "verified_type", t, row, "Invalid verified flag")
    for row in tables["look_ar_settings"]:
        t = "look_ar_settings"
        error(has("makeup_looks", row["look_id"]), "ar_look_fk", t, row, "Missing look")
        error(
            isinstance(row["hex"], str) and bool(HEX.fullmatch(row["hex"])),
            "ar_hex",
            t,
            row,
            "Invalid AR HEX",
        )
        error(number(row["intensity"], 0, 1), "ar_intensity", t, row, "Invalid AR intensity")
    for row in tables["look_video_tags"]:
        t = "look_video_tags"
        error(has("youtube_videos", row["video_id"]), "tag_video_fk", t, row, "Missing tag video")
        error(
            row["review_status"] in ("ai_merged", "user_reviewed"),
            "tag_status",
            t,
            row,
            "Invalid review status",
        )
        review(
            row["rubric_version"] == codebook["version"],
            "rubric_version",
            t,
            row,
            "Tag uses different rubric; verify before comparing",
        )
        for field in codebook["scores"]:
            value = row[field]
            error(
                value is None or number(value, 0, 4), "tag_score", t, row, f"Invalid score {field}"
            )
        attrs = row["attributes"]
        error(isinstance(attrs, dict), "tag_attributes_type", t, row, "Attributes must be object")
        if isinstance(attrs, dict) and row["rubric_version"] == codebook["version"]:
            for field, values in attrs.items():
                rule = codebook["fields"].get(field)
                valid = (
                    rule is not None
                    and isinstance(values, list)
                    and all(isinstance(v, str) and v in rule["values"] for v in values)
                )
                error(valid, "tag_codebook", t, row, f"Invalid attribute/choice {field}")
                if valid:
                    error(
                        len(values) == len(set(values)),
                        "tag_duplicate",
                        t,
                        row,
                        f"Duplicate attribute choices {field}",
                    )
                    review(
                        rule["multiple"] or len(values) <= 1,
                        "tag_cardinality",
                        t,
                        row,
                        f"Single-choice attribute has multiple values {field}",
                    )
                    review(
                        "none" not in values or len(values) == 1,
                        "tag_none_conflict",
                        t,
                        row,
                        f"None conflicts with another choice {field}",
                    )
        error(
            isinstance(row["free_tags"], list) and isinstance(row["evidence"], dict),
            "tag_payload",
            t,
            row,
            "Tag free_tags/evidence shape differs",
        )
    return findings
