"""One read-only report for catalog, video/curation and troubleshooting changes."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from quality_gate import (
    MAX_OPERATIONS,
    VERSION,
    digest,
    index_baseline,
    load,
    require,
    review_changes,
)
from troubleshooting_gate import review_troubleshooting_changes
from troubleshooting_rules import PROJECTION as TROUBLESHOOTING
from troubleshooting_rules import audit_troubleshooting
from video_gate import REFERENCES, review_video_changes
from video_rules import PRIMARY_KEYS
from video_rules import PROJECTION as VIDEO

KIND = "combined_quality_projection"


def catalog_refs(catalog):
    return {
        table: sorted(
            [{c: row[c] for c in VIDEO[table]} for row in catalog["tables"][table]],
            key=lambda row: tuple(row[c] for c in PRIMARY_KEYS[table]),
        )
        for table in ("products", "shades")
    }


def validate_combined_baseline(baseline):
    require(
        isinstance(baseline, dict)
        and set(baseline) == {"format_version", "kind", "catalog", "video", "troubleshooting"},
        "Invalid combined baseline",
    )
    require(
        type(baseline["format_version"]) is int
        and baseline["format_version"] == VERSION
        and baseline["kind"] == KIND,
        "Unsupported combined baseline",
    )
    catalog, video, trouble = (baseline[k] for k in ("catalog", "video", "troubleshooting"))
    index_baseline(catalog)
    require(
        isinstance(video, dict) and isinstance(video.get("tables"), dict),
        "Missing video reference tables",
    )
    expected = catalog_refs(catalog)
    actual = {
        t: sorted(video["tables"][t], key=lambda r: tuple(r[k] for k in PRIMARY_KEYS[t]))
        for t in ("products", "shades")
    }
    require(digest(expected) == digest(actual), "Catalog and video reference snapshots differ")
    captures = [b.get("capture") for b in (catalog, video, trouble)]
    if any(captures):
        require(
            all(captures) and all(c["revision"] == captures[0]["revision"] for c in captures),
            "Combined snapshots use a different revision or capture kind",
        )
        require(
            all(c["captured_at"] == captures[0]["captured_at"] for c in captures),
            "Combined capture must use one consistent transaction snapshot",
        )


def review_combined(baseline, batch, raw_codebook):
    validate_combined_baseline(baseline)
    require(
        isinstance(batch, dict) and set(batch) == {"format_version", "baseline_sha256", "changes"},
        "Invalid combined change envelope",
    )
    require(
        type(batch["format_version"]) is int and batch["format_version"] == VERSION,
        "Unsupported combined change version",
    )
    require(batch["baseline_sha256"] == digest(baseline), "Baseline checksum differs")
    require(
        isinstance(batch["changes"], list) and 0 < len(batch["changes"]) <= MAX_OPERATIONS,
        "Empty or oversized combined change batch",
    )
    domains = {"catalog": [], "video": [], "troubleshooting": []}
    for row in batch["changes"]:
        require(isinstance(row, dict) and isinstance(row.get("table"), str), "Invalid change row")
        table = row["table"]
        if table in ("products", "shades"):
            domain = "catalog"
        elif table in VIDEO and table not in REFERENCES:
            domain = "video"
        elif table in TROUBLESHOOTING:
            domain = "troubleshooting"
        else:
            raise ValueError(f"Unsupported or reference-only combined table: {table}")
        domains[domain].append(row)

    def domain_batch(domain):
        return {
            "format_version": VERSION,
            "baseline_sha256": digest(baseline[domain]),
            "changes": domains[domain],
        }

    reports = {}
    if domains["catalog"]:
        catalog_report, after_catalog = review_changes(
            baseline["catalog"], domain_batch("catalog"), return_projection=True
        )
        reports["catalog"] = catalog_report
    else:
        after_catalog = baseline["catalog"]
    # Catalog projection must be valid before its values are trusted as references.
    if reports.get("catalog", {}).get("status") == "BLOCKED":
        skip = "Video projection not evaluated because catalog changes are blocked"
    else:
        reports["video"] = review_video_changes(
            baseline["video"],
            domain_batch("video"),
            raw_codebook,
            catalog_refs_after=catalog_refs(after_catalog),
        )
        skip = None
    if domains["troubleshooting"]:
        reports["troubleshooting"] = review_troubleshooting_changes(
            baseline["troubleshooting"], domain_batch("troubleshooting")
        )
    else:
        trouble = baseline["troubleshooting"]
        require(
            audit_troubleshooting(trouble["tables"])["serving_keys"] == trouble["serving_keys"],
            "Troubleshooting baseline view differs",
        )
    statuses = {r["status"] for r in reports.values()}
    status = (
        "BLOCKED"
        if "BLOCKED" in statuses
        else ("REVIEW_REQUIRED" if "REVIEW_REQUIRED" in statuses else "PASS")
    )
    counts = {s: sum(r["counts"][s] for r in reports.values()) for s in ("ERROR", "REVIEW", "INFO")}
    return {
        "version": VERSION,
        "ruleset": "combined-v1",
        "read_only": True,
        "status": status,
        "baseline_sha256": digest(baseline),
        "batch_sha256": digest(batch),
        "counts": counts,
        "submitted_changes_by_domain": {k: len(v) for k, v in domains.items()},
        "reports": reports,
        "dependent_skip": skip,
        "note": "Combined projected quality report; not a full-row write package or approval.",
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("baseline", "batch", "codebook", "output"):
        p.add_argument("--" + name, type=Path, required=True)
    a = p.parse_args()
    require(not a.output.exists(), "Use a fresh output path")
    try:
        report = review_combined(load(a.baseline), load(a.batch), load(a.codebook))
    except (ValueError, OSError, KeyError, TypeError) as exc:
        report = {
            "version": VERSION,
            "ruleset": "combined-v1",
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
