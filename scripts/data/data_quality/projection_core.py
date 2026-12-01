"""Shared read-only change projection and finding comparison for domain gates."""

from __future__ import annotations

import copy

from quality_gate import MAX_OPERATIONS, VERSION, check_evidence, digest, require


def project_changes(
    baseline, batch, columns_by_table, primary_keys, row_key, references=(), *, allow_empty=False
):
    require(
        isinstance(batch, dict) and set(batch) == {"format_version", "baseline_sha256", "changes"},
        "Invalid change envelope",
    )
    require(
        type(batch["format_version"]) is int and batch["format_version"] == VERSION,
        "Unsupported change version",
    )
    require(batch["baseline_sha256"] == digest(baseline), "Baseline checksum differs")
    changes = batch["changes"]
    require(
        isinstance(changes, list)
        and (allow_empty or len(changes) > 0)
        and len(changes) <= MAX_OPERATIONS,
        "Empty or oversized change batch",
    )
    source = baseline["tables"]
    expected = {t: {row_key(t, row): row for row in rows} for t, rows in source.items()}
    seen, touched = set(), set()
    planned, findings = [], []
    for entry in changes:
        require(
            isinstance(entry, dict)
            and set(entry) == {"table", "operation", "key", "values", "evidence"},
            "Invalid change row",
        )
        table, operation = entry["table"], entry["operation"]
        key_map, vals = entry["key"], entry["values"]
        require(
            isinstance(table, str) and table in columns_by_table and table not in references,
            "Unsupported or reference-only table",
        )
        require(operation in ("insert", "update"), "Unsupported operation; no delete/PK changes")
        require(
            isinstance(key_map, dict) and set(key_map) == set(primary_keys[table]),
            "Unexpected primary-key fields",
        )
        key = row_key(table, key_map)
        require((table, key) not in seen, "Duplicate change key")
        seen.add((table, key))
        allowed = set(columns_by_table[table]) - set(primary_keys[table])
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
    return {t: list(rows.values()) for t, rows in expected.items()}, touched, planned, findings


def compare_findings(before, after, touched, initial):
    signatures = {digest(f) for f in before}
    findings, existing = list(initial), []
    for finding in after:
        key = (finding["table"], tuple(finding["key"]))
        if digest(finding) not in signatures or key in touched:
            findings.append(finding)
        else:
            existing.append(finding)

    def count(items):
        return {s: sum(r["severity"] == s for r in items) for s in ("ERROR", "REVIEW", "INFO")}

    counts = count(findings)
    return {
        "status": "BLOCKED"
        if counts["ERROR"]
        else "REVIEW_REQUIRED"
        if counts["REVIEW"]
        else "PASS",
        "counts": counts,
        "existing_untouched_findings": count(existing),
        "findings": findings,
    }
