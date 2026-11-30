"""Read-only quality gate for planned video/mapping/curation changes.

This projection is not a write package. Reference-only catalog/OY rows cannot
be changed here. Later local-ingest orchestration must combine full row plans.
"""

from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path

from quality_gate import MAX_OPERATIONS, VERSION, check_evidence, digest, load, require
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


def review_video_changes(baseline, batch, raw_codebook):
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
    require(
        isinstance(batch, dict) and set(batch) == {"format_version", "baseline_sha256", "changes"},
        "Invalid video change envelope",
    )
    require(
        type(batch["format_version"]) is int and batch["format_version"] == VERSION,
        "Unsupported change version",
    )
    baseline_hash = digest(baseline)
    require(batch["baseline_sha256"] == baseline_hash, "Baseline checksum differs")
    changes = batch["changes"]
    require(
        isinstance(changes, list) and 0 < len(changes) <= MAX_OPERATIONS,
        "Empty or oversized change batch",
    )
    source = baseline["tables"]
    before = audit_video_projection(source, codebook)
    expected = {t: {row_key(t, row): row for row in rows} for t, rows in source.items()}
    seen, touched = set(), set()
    planned, findings = [], []
    for entry in changes:
        require(
            isinstance(entry, dict)
            and set(entry) == {"table", "operation", "key", "values", "evidence"},
            "Invalid video change row",
        )
        table, operation = entry["table"], entry["operation"]
        key_map, vals = entry["key"], entry["values"]
        require(
            isinstance(table, str) and table in PROJECTION and table not in REFERENCES,
            "Unsupported or reference-only table",
        )
        require(operation in ("insert", "update"), "Unsupported operation; no delete/PK changes")
        require(
            isinstance(key_map, dict) and set(key_map) == set(PRIMARY_KEYS[table]),
            "Unexpected primary-key fields",
        )
        key = row_key(table, key_map)
        require((table, key) not in seen, "Duplicate change key")
        seen.add((table, key))
        allowed = set(columns(table, codebook)) - set(PRIMARY_KEYS[table])
        require(
            isinstance(vals, dict) and vals and set(vals) <= allowed,
            "Unknown or forbidden projection field",
        )
        check_evidence(entry["evidence"])
        old = expected[table].get(key)
        if operation == "insert":
            require(old is None, "INSERT key already exists")
            require(set(vals) == allowed, "INSERT must contain all projected writable fields")
            row = {**key_map, **copy.deepcopy(vals)}
            fields = set(vals)
        else:
            require(old is not None, "UPDATE key not found")
            row = {**old, **copy.deepcopy(vals)}
            fields = {f for f in vals if digest(vals[f]) != digest(old[f])}
            if not fields:
                planned.append(
                    {"table": table, "operation": "no_op", "key": key_map, "changed_fields": []}
                )
                continue
        expected[table][key] = row
        touched.add((table, key))
        planned.append(
            {
                "table": table,
                "operation": operation,
                "key": key_map,
                "changed_fields": sorted(fields),
            }
        )
        findings.append(
            {
                "severity": "REVIEW",
                "code": "semantic_evidence",
                "table": table,
                "key": list(key),
                "message": "Verify changed source/curation evidence"
                if entry["evidence"]
                else "Evidence missing; human verification required",
            }
        )
    final_tables = {t: list(rows.values()) for t, rows in expected.items()}
    after = audit_video_projection(final_tables, codebook)
    old_signatures = {digest(f) for f in before}
    existing = []
    for finding in after:
        signature = digest(finding)
        key = (finding["table"], tuple(finding["key"]))
        if signature not in old_signatures or key in touched:
            findings.append(finding)
        else:
            existing.append(finding)
    counts = {
        severity: sum(r["severity"] == severity for r in findings)
        for severity in ("ERROR", "REVIEW", "INFO")
    }
    unchanged_counts = {
        severity: sum(r["severity"] == severity for r in existing)
        for severity in ("ERROR", "REVIEW", "INFO")
    }
    return {
        "format_version": VERSION,
        "ruleset": RULESET,
        "read_only": True,
        "baseline_sha256": baseline_hash,
        "batch_sha256": digest(batch),
        "codebook_sha256": digest(raw_codebook),
        "baseline_capture": baseline.get("capture"),
        "status": "BLOCKED"
        if counts["ERROR"]
        else "REVIEW_REQUIRED"
        if counts["REVIEW"]
        else "PASS",
        "counts": counts,
        "existing_untouched_findings": unchanged_counts,
        "planned": planned,
        "findings": findings,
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
    except (ValueError, OSError) as exc:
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
