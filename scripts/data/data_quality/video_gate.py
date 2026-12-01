"""Read-only quality gate for planned video/mapping/curation changes.

This projection is not a write package. Reference-only catalog/OY rows cannot
be changed here. Later local-ingest orchestration must combine full row plans.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from projection_core import compare_findings, project_changes
from quality_gate import VERSION, digest, load, require
from video_rules import PRIMARY_KEYS, PROJECTION, audit_video_projection, build_codebook, text

KIND = "video_quality_projection"
RULESET = "video-v1"
REFERENCES = {
    "products",
    "shades",
    "raw_oy_product",
    "raw_oy_product_option",
    "raw_oy_option_color",
}


def columns(table, codebook):
    cols = PROJECTION[table]
    return cols + tuple(codebook["scores"]) if table == "look_video_tags" else cols


def row_key(table, row):
    key = tuple(row[k] for k in PRIMARY_KEYS[table])
    if table == "yt_oy_product_match":
        require(type(key[0]) is int and 0 < key[0] < 2**63, "Invalid match identity")
    else:
        require(all(text(v) for v in key), f"Invalid {table} primary key")
    return key


def validate_capture(meta):
    require(
        isinstance(meta, dict)
        and set(meta) == {"database", "read_only", "captured_at", "revision", "projection_columns"},
        "Invalid capture metadata",
    )
    require(
        meta["database"] == "vishue_db" and meta["read_only"] is True,
        "Unexpected video capture target",
    )
    require(
        isinstance(meta["revision"], list)
        and len(meta["revision"]) == 1
        and text(meta["revision"][0])
        and text(meta["captured_at"]),
        "Invalid capture metadata",
    )


def review_video_changes(baseline, batch, raw_codebook, *, catalog_refs_after=None):
    codebook = build_codebook(raw_codebook)
    require(
        isinstance(baseline, dict)
        and set(baseline)
        in (
            {"format_version", "kind", "codebook_sha256", "tables"},
            {"format_version", "kind", "codebook_sha256", "tables", "capture"},
        ),
        "Invalid video baseline envelope",
    )
    require(
        type(baseline["format_version"]) is int
        and baseline["format_version"] == VERSION
        and baseline["kind"] == KIND,
        "Unsupported video baseline",
    )
    require(baseline["codebook_sha256"] == digest(raw_codebook), "Current codebook differs")
    if "capture" in baseline:
        validate_capture(baseline["capture"])
        expected_columns = {t: list(columns(t, codebook)) for t in PROJECTION}
        require(
            baseline["capture"]["projection_columns"] == expected_columns,
            "Unexpected captured projection columns",
        )
    before = audit_video_projection(baseline["tables"], codebook)
    scope = {t: columns(t, codebook) for t in PROJECTION}
    final_tables, touched, planned, initial = project_changes(
        baseline,
        batch,
        scope,
        PRIMARY_KEYS,
        row_key,
        REFERENCES,
        allow_empty=catalog_refs_after is not None,
    )
    if catalog_refs_after is not None:
        require(
            set(catalog_refs_after) == {"products", "shades"},
            "Unexpected catalog reference projection",
        )
        final_tables.update(catalog_refs_after)
    result = compare_findings(
        before, audit_video_projection(final_tables, codebook), touched, initial
    )
    return {
        "format_version": VERSION,
        "ruleset": RULESET,
        "read_only": True,
        "baseline_sha256": digest(baseline),
        "batch_sha256": digest(batch),
        "codebook_sha256": digest(raw_codebook),
        "baseline_capture": baseline.get("capture"),
        **result,
        "planned": planned,
        "catalog_reference_projection_sha256": (
            digest(catalog_refs_after) if catalog_refs_after is not None else None
        ),
        "note": "Projected checks only. No auto approval, write package or live DB parity.",
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("baseline", "batch", "codebook", "output"):
        p.add_argument("--" + name, type=Path, required=True)
    a = p.parse_args()
    require(not a.output.exists(), "Use a fresh proof output path")
    try:
        report = review_video_changes(load(a.baseline), load(a.batch), load(a.codebook))
    except (ValueError, OSError, TypeError, KeyError) as exc:
        report = {
            "format_version": VERSION,
            "ruleset": RULESET,
            "read_only": True,
            "status": "BLOCKED",
            "counts": {"ERROR": 1, "REVIEW": 0, "INFO": 0},
            "findings": [{"severity": "ERROR", "code": "invalid_input", "message": str(exc)}],
        }
    with a.output.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(report, f, ensure_ascii=False, allow_nan=False, indent=2)
        f.write("\n")
    print(report["status"], report["counts"], a.output)
    return 0 if report["status"] == "PASS" else 2


if __name__ == "__main__":
    raise SystemExit(main())
