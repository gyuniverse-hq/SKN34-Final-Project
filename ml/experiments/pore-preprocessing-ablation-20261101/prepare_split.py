"""Create the pore-only seed-42 person split after applying the exclusion list."""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import numpy as np
from sklearn.model_selection import StratifiedGroupKFold

ML = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ML / "src"))

from skin_analysis.config import digest, write_json  # noqa: E402
from skin_analysis.smartphone.common import assert_disjoint, file_hash  # noqa: E402

SOURCE = ML / "runs/pore-unsharp75-contrast40-20261028/manifest/manifest.json"
EXCLUSIONS = ML / "experiments/pore-data-audit-20261101/exclusions.json"
OUTPUT = ML / "runs/pore-no-preproc-split-seed42-20261101/manifest/manifest.json"
SUMMARY = ML / "experiments/pore-preprocessing-ablation-20261101/split-summary.json"
SEED = 42
FOLDS = 7
VALID_FOLD = 1
TEST_FOLD = 0


def main() -> None:
    source = json.loads(SOURCE.read_text(encoding="utf-8"))
    source_fingerprint = source.pop("fingerprint")
    if digest(source) != source_fingerprint:
        raise ValueError("Source manifest fingerprint mismatch")
    exclusions = json.loads(EXCLUSIONS.read_text(encoding="utf-8"))
    if exclusions["status"] != "recorded_for_future_split":
        raise ValueError("Unexpected exclusion-list status")
    rule = exclusions["selection_rule"]
    if rule != {"task": "pore", "subject": "0427", "original_grade": 5}:
        raise ValueError(f"Unexpected pore exclusion rule: {rule}")

    all_pore = [r for r in source["records"] if r["task"] == "pore"]
    person_records = [r for r in all_pore if r["subject"] == rule["subject"]]
    expected_ids = {r["record_id"] for r in exclusions["records"]}
    actual_ids = {r["id"] for r in person_records}
    if actual_ids != expected_ids or len(person_records) != 6:
        raise ValueError(
            f"Exclusion list and source rows differ: listed={len(expected_ids)}, "
            f"source={len(actual_ids)}"
        )
    expected_photo_hashes = {
        r["record_id"]: r["source_image_sha256"] for r in exclusions["records"]
    }
    if any(r["image_sha256"] != expected_photo_hashes[r["id"]] for r in person_records):
        raise ValueError("Excluded source image bytes differ from the audit")
    if any(r["truth"] != rule["original_grade"] for r in person_records):
        raise ValueError("Excluded subject has a pore grade that differs from the list")

    records = [copy.deepcopy(r) for r in all_pore if r["subject"] != rule["subject"]]
    labels = np.asarray([r["truth"] for r in records])
    groups = np.asarray([r["group"] for r in records])
    splitter = StratifiedGroupKFold(n_splits=FOLDS, shuffle=True, random_state=SEED)
    assignment: dict[str, str] = {}
    for fold, (_, indices) in enumerate(splitter.split(np.zeros(len(records)), labels, groups)):
        split = "test" if fold == TEST_FOLD else "valid" if fold == VALID_FOLD else "train"
        for index in indices:
            group = records[index]["group"]
            previous = assignment.setdefault(group, split)
            if previous != split:
                raise ValueError(f"Group assigned to multiple splits: {group}")
    for record in records:
        record["split"] = assignment[record["group"]]

    assert_disjoint(records)
    if any(r["subject"] == rule["subject"] for r in records):
        raise ValueError("Excluded person remains in the pore manifest")

    summary = {}
    for split in ("train", "valid", "test"):
        rows = [r for r in records if r["split"] == split]
        summary[split] = {
            "roi": len(rows),
            "subjects": len({r["subject"] for r in rows}),
            "grade_support": [sum(r["truth"] == grade for r in rows) for grade in range(6)],
            "grade5_subjects": len({r["subject"] for r in rows if r["truth"] == 5}),
        }

    manifest = copy.deepcopy(source)
    manifest["records"] = records
    manifest["summary"] = {"pore": summary}
    manifest["source_photo_count"] = len({r["image_sha256"] for r in records})
    manifest["split_method"] = (
        "StratifiedGroupKFold(task:pore grade), subject+exact-photo groups; "
        f"seed={SEED}, folds={FOLDS}, valid_fold={VALID_FOLD}, test_fold={TEST_FOLD}; "
        "applied pore exclusion subject=0427"
    )
    manifest["settings"] = {
        **manifest.get("settings", {}),
        "seed": SEED,
        "folds": FOLDS,
        "valid_fold": VALID_FOLD,
        "test_fold": TEST_FOLD,
        "excluded_pore_subjects": [rule["subject"]],
    }
    manifest["exclusion_application"] = {
        "list": str(EXCLUSIONS.resolve()),
        "list_sha256": file_hash(EXCLUSIONS),
        "subject": rule["subject"],
        "removed_roi_ids": sorted(expected_ids),
        "removed_roi_count": len(expected_ids),
    }
    manifest["fingerprint"] = digest(manifest)

    cache_path = Path(manifest["root"]) / manifest["pixel_cache"]["path"]
    if not cache_path.is_file() or file_hash(cache_path) != manifest["pixel_cache"]["sha256"]:
        raise ValueError(f"The referenced pixel cache is missing or changed: {cache_path}")
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    write_json(OUTPUT, manifest)
    write_json(
        SUMMARY,
        {
            "schema": "pore-preprocessing-ablation-split-v1",
            "source_manifest_fingerprint": source_fingerprint,
            "manifest_fingerprint": manifest["fingerprint"],
            "exclusion_list_sha256": manifest["exclusion_application"]["list_sha256"],
            "split_seed": SEED,
            "folds": FOLDS,
            "valid_fold": VALID_FOLD,
            "test_fold": TEST_FOLD,
            "excluded_subject": rule["subject"],
            "excluded_rois": len(expected_ids),
            "remaining_roi_count": len(records),
            "remaining_subject_count": len({r["subject"] for r in records}),
            "splits": summary,
            "grade_total": [sum(r["truth"] == g for r in records) for g in range(6)],
            "output_manifest": str(OUTPUT.resolve()),
        },
    )
    print(json.dumps({"splits": summary, "manifest": str(OUTPUT)}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
