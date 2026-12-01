"""Read-only quality gate for troubleshooting changes; never approves advice."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from projection_core import compare_findings, project_changes
from quality_gate import VERSION, digest, load, require
from troubleshooting_rules import PRIMARY_KEYS, PROJECTION, audit_troubleshooting, identity
from video_gate import validate_capture

KIND = "troubleshooting_quality_projection"
RULESET = "troubleshooting-v1"


def review_troubleshooting_changes(baseline, batch):
    require(
        isinstance(baseline, dict)
        and set(baseline)
        in (
            {"format_version", "kind", "tables", "serving_keys"},
            {"format_version", "kind", "tables", "serving_keys", "capture"},
        ),
        "Invalid troubleshooting baseline",
    )
    require(
        type(baseline["format_version"]) is int
        and baseline["format_version"] == VERSION
        and baseline["kind"] == KIND,
        "Unsupported troubleshooting baseline",
    )
    if "capture" in baseline:
        validate_capture(baseline["capture"])
        require(
            baseline["capture"]["projection_columns"]
            == {t: list(fields) for t, fields in PROJECTION.items()},
            "Unexpected captured projection columns",
        )
    before = audit_troubleshooting(baseline["tables"])
    require(
        before["serving_keys"] == baseline["serving_keys"],
        "Baseline serving projection differs; review current view contract",
    )
    final, touched, planned, initial = project_changes(
        baseline, batch, PROJECTION, PRIMARY_KEYS, identity
    )
    after = audit_troubleshooting(final)
    result = compare_findings(before["findings"], after["findings"], touched, initial)
    prior, future = (
        {tuple(k) for k in before["serving_keys"]},
        {tuple(k) for k in after["serving_keys"]},
    )
    return {
        "version": VERSION,
        "ruleset": RULESET,
        "read_only": True,
        "baseline_sha256": digest(baseline),
        "batch_sha256": digest(batch),
        "baseline_capture": baseline.get("capture"),
        **result,
        "planned": planned,
        "expected_serving_before": len(prior),
        "expected_serving_after": len(future),
        "expected_serving_added": [list(k) for k in sorted(future - prior)],
        "expected_serving_removed": [list(k) for k in sorted(prior - future)],
        "note": "Predicted eligibility only; no medical, editorial or publication approval.",
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("baseline", "batch", "output"):
        p.add_argument("--" + name, type=Path, required=True)
    a = p.parse_args()
    require(not a.output.exists(), "Use a fresh proof output path")
    try:
        report = review_troubleshooting_changes(load(a.baseline), load(a.batch))
    except (ValueError, OSError, TypeError, KeyError) as exc:
        report = {
            "version": VERSION,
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
