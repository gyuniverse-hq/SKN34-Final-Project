"""Run a synthetic end-to-end catalog quality report against current project rules."""

import argparse
import json
from pathlib import Path

from quality_gate import digest, require, review_changes
from test_quality_gate import baseline, batch, change, product, shade


def run(output):
    require(not output.exists(), "Use a fresh proof output path")
    base = baseline()
    source_hash = digest(base)
    p, s = product("new-p"), shade("new-p")
    values = {k: v for k, v in p.items() if k not in ("id", "search_text")}
    shade_values = {k: v for k, v in s.items() if k not in ("product_id", "id")}
    source = {"reference": "synthetic test only", "note": "Invented data; not human-approved"}
    proposed = batch(
        base,
        change("shades", "insert", {"product_id": "new-p", "id": "s1"}, shade_values, source),
        change("products", "insert", {"id": "new-p"}, values, source),
        change("shades", "update", {"product_id": "p1", "id": "s1"}, {"name": "Coral"}, source),
    )
    review = review_changes(base, proposed)
    require(
        review["status"] == "REVIEW_REQUIRED" and review["counts"]["ERROR"] == 0,
        "Expected valid structural data with semantic review",
    )
    require(len(review["derived_projection"]) == 2, "Missing search projection effects")
    require(digest(base) == source_hash, "Baseline data changed")
    invalid = batch(
        base, change("shades", "update", {"product_id": "p1", "id": "s1"}, {"hex": "invalid"})
    )
    blocked = review_changes(base, invalid)
    require(
        blocked["status"] == "BLOCKED" and blocked["counts"]["ERROR"] > 0,
        "Invalid HEX was not blocked",
    )
    report = {
        "fixture_only": True,
        "baseline_sha256": source_hash,
        "valid_candidate": review,
        "invalid_candidate": blocked,
        "note": "Synthetic values only; no database access",
    }
    with output.open("x", encoding="utf-8", newline="\n") as file:
        json.dump(report, file, ensure_ascii=False, indent=2)
        file.write("\n")
    print("PASS: valid multi-table candidate requires semantic review; invalid HEX blocked")
    print("PASS: derived catalog search effects detected; source unchanged; no DB access:", output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    run(parser.parse_args().output)
