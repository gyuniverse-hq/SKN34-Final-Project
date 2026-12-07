"""Audit local ACNE04 images and create grouped, leakage-checked five-fold splits."""

import argparse
import hashlib
import re
from collections import Counter, defaultdict
from pathlib import Path

import imagehash
import numpy as np
from PIL import Image, ImageOps
from sklearn.model_selection import StratifiedGroupKFold

from ..acne.audit import UnionFind
from .common import (
    DEFAULT_CONFIG,
    LABELS,
    PREPROCESSING,
    assert_splits,
    digest,
    file_hash,
    load_config,
    write_json,
)

SOURCE = "https://github.com/xpwu95/LDL"
PAPER = (
    "https://openaccess.thecvf.com/content_ICCV_2019/papers/"
    "Wu_Joint_Acne_Image_Grading_and_Counting_via_Label_Distribution_Learning_"
    "ICCV_2019_paper.pdf"
)


def read_lists(root):
    rows = {}
    files = {}
    membership = {}
    for fold in range(5):
        for part in ("trainval", "test"):
            path = root / f"NNEW_{part}_{fold}.txt"
            files[path.name] = file_hash(path)
            members = set()
            for line in path.read_text(encoding="utf-8").splitlines():
                fields = line.split()
                if len(fields) != 3:
                    raise ValueError(f"Expected filename, grade, lesion count: {path.name}")
                name, grade, count = fields
                if not re.fullmatch(r"[^/\\]+\.jpg", name, flags=re.IGNORECASE):
                    raise ValueError("Image names must be JPG basenames")
                grade, count = int(grade), int(count)
                expected = 0 if count <= 5 else 1 if count <= 20 else 2 if count <= 50 else 3
                if grade not in range(4) or count < 1 or grade != expected or name in members:
                    raise ValueError("Invalid grade/count or duplicate list entry")
                if name in rows and rows[name]["grade"] != grade:
                    raise ValueError("Image grade changes between provided lists")
                rows.setdefault(name, {"id": name, "grade": grade, "lesion_counts": {}})
                rows[name]["lesion_counts"][path.name] = count
                members.add(name)
            membership[part, fold] = members
    names = {p.name for p in (root / "JPEGImages").glob("*") if p.suffix.lower() == ".jpg"}
    if names != set(rows):
        raise ValueError("Image files and annotation lists differ")
    for fold in range(5):
        train, test = membership["trainval", fold], membership["test", fold]
        if train & test or train | test != names:
            raise ValueError("Provided trainval/test lists do not partition the images")
    return [rows[name] for name in sorted(rows)], files


def clean_and_group(records, distance):
    """Quarantine conflicting exact content; group perceptually similar survivors."""
    exact = UnionFind(len(records))
    owners = {}
    for i, row in enumerate(records):
        for field in ("sha256", "pixel_sha256"):
            key = field, row[field]
            if key in owners:
                exact.join(i, owners[key])
            owners.setdefault(key, i)
    groups = defaultdict(list)
    for i, row in enumerate(records):
        groups[exact.find(i)].append(row)
    kept, excluded = [], []
    for group in groups.values():
        if len({r["grade"] for r in group}) > 1:
            excluded.extend(dict(r, exclusion="conflicting_exact_content_labels") for r in group)
        else:
            kept.append(group[0])
            excluded.extend(
                dict(r, exclusion="same_label_exact_duplicate", duplicate_of=group[0]["id"])
                for r in group[1:]
            )
    near = UnionFind(len(kept))
    hashes = [int(r["phash"], 16) for r in kept]
    pairs = 0
    for i, value in enumerate(hashes):
        for j in range(i):
            if (value ^ hashes[j]).bit_count() <= distance:
                near.join(i, j)
                pairs += 1
    for i, row in enumerate(kept):
        row["group"] = f"similarity-{near.find(i):06d}"
    return kept, excluded, pairs


def make_folds(records, seed):
    labels = np.array([r["grade"] for r in records])
    groups = np.array([r["group"] for r in records])
    positions = np.zeros(len(records))
    folds = []
    outer = StratifiedGroupKFold(5, shuffle=True, random_state=seed)
    for index, (development, test) in enumerate(outer.split(positions, labels, groups)):
        inner = StratifiedGroupKFold(6, shuffle=True, random_state=seed + index)
        train, valid = next(
            inner.split(positions[development], labels[development], groups[development])
        )
        fold = {"index": index}
        for name, indices in (
            ("train", development[train]),
            ("valid", development[valid]),
            ("test", test),
        ):
            fold[name] = [records[int(i)]["id"] for i in indices]
        folds.append(fold)
    assert_splits({"records": records, "folds": folds})
    return folds


def audit(config):
    root, output = Path(config["data"]["root"]), Path(config["data"]["output"])
    if (output / "manifest.json").exists():
        raise FileExistsError("Audit is immutable; use a new output to audit changed data")
    records, annotation_hashes = read_lists(root)
    output.mkdir(parents=True, exist_ok=True)
    pixels = np.lib.format.open_memmap(
        output / "pixels.npy", mode="w+", dtype=np.uint8, shape=(len(records), 256, 256, 3)
    )
    prefix_disagreements = 0
    for i, row in enumerate(records):
        path = root / "JPEGImages" / row["id"]
        row["sha256"] = file_hash(path)
        with Image.open(path) as source:
            source.load()
            rgb = ImageOps.exif_transpose(source).convert("RGB")
            row["size"] = list(rgb.size)
            row["pixel_sha256"] = hashlib.sha256(str(rgb.size).encode() + rgb.tobytes()).hexdigest()
            row["phash"] = str(imagehash.phash(rgb))
            pixels[i] = np.asarray(rgb.resize((256, 256), Image.Resampling.BILINEAR))
        row["cache_index"] = i
        match = re.match(r"levle([0-3])_", row["id"])
        prefix_disagreements += bool(match and int(match[1]) != row["grade"])
        if (i + 1) % 100 == 0 or i + 1 == len(records):
            print(f"Audited {i + 1}/{len(records)} images", flush=True)
    pixels.flush()
    del pixels
    eligible, excluded, pairs = clean_and_group(records, config["data"]["phash_distance"])
    folds = make_folds(eligible, config["data"]["seed"])
    lookup = {r["id"]: r for r in eligible}
    distributions = []
    for fold in folds:
        distributions.append(
            {
                split: {
                    "n": len(fold[split]),
                    "grades": dict(
                        sorted(Counter(lookup[i]["grade"] for i in fold[split]).items())
                    ),
                }
                for split in ("train", "valid", "test")
            }
        )
    report = {
        "source": SOURCE,
        "paper": PAPER,
        "original_images": len(records),
        "eligible_images": len(eligible),
        "excluded_images": len(excluded),
        "exclusion_reasons": dict(Counter(r["exclusion"] for r in excluded)),
        "filename_label_disagreements": prefix_disagreements,
        "varying_lesion_counts": sum(len(set(r["lesion_counts"].values())) > 1 for r in records),
        "perceptually_close_pairs": pairs,
        "similarity_groups": len({r["group"] for r in eligible}),
        "distributions": distributions,
        "notes": [
            "TXT grades are authoritative; filenames are not relabelled.",
            "Lesion counts are audit metadata only; no counting target or patient identity.",
            "Grouped splits are newly generated, not identical to the published benchmark lists.",
            "No verified patient IDs: patient-independent generalization is not established.",
            "Grade 0 is mild acne; healthy skin is not a class.",
        ],
    }
    manifest = {
        "schema": "acne04-data-v1",
        "root": str(root),
        "data_config": config["data"],
        "labels": LABELS,
        "preprocessing": PREPROCESSING,
        "annotations": annotation_hashes,
        "records": eligible,
        "folds": folds,
        "cache": {"shape": [len(records), 256, 256, 3], "sha256": file_hash(output / "pixels.npy")},
        "report": report,
    }
    manifest["fingerprint"] = digest(manifest)
    write_json(output / "excluded.json", excluded)
    write_json(output / "report.json", report)
    write_json(output / "manifest.json", manifest)
    print(report, flush=True)
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    args = parser.parse_args()
    audit(load_config(args.config))


if __name__ == "__main__":
    main()
