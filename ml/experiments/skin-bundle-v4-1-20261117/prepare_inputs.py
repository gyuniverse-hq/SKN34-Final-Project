"""Prepare caches and type labels for the v4.1 training scripts."""

import argparse
import copy
import csv
import json
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageEnhance, ImageFilter

ML = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ML / "src"))
from skin_analysis.config import digest  # noqa: E402
from skin_analysis.smartphone.common import file_hash, load_manifest  # noqa: E402


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source-manifest", type=Path, required=True)
    p.add_argument("--metadata", type=Path, required=True)
    args = p.parse_args()
    source = load_manifest({"data": {"output": str(args.source_manifest.parent)}})
    root = Path(source["root"])
    cache_path = root / source["pixel_cache"]["path"]
    if file_hash(cache_path) != source["pixel_cache"]["sha256"]:
        raise ValueError("Original ROI cache hash mismatch")
    fixed = ML / "runs/mobilenet-skin-bundle-20261030/data"
    inventory = ML / "runs/skin-type-mobilenet-20261030/inventory.json"
    if fixed.exists() or inventory.exists():
        raise FileExistsError(
            "Existing fixed cache or type inventory; choose a clean run workspace"
        )
    rows = copy.deepcopy([r for r in source["records"] if r["task"] in ("pigmentation", "wrinkle")])
    ids = sorted({r["cache_index"] for r in rows})
    original = np.load(cache_path, mmap_mode="r", allow_pickle=False)
    fixed.mkdir(parents=True)
    output = np.lib.format.open_memmap(
        fixed / "pixels-fixed.npy", mode="w+", dtype="uint8", shape=(len(ids), 256, 256, 3)
    )
    for n, index in enumerate(ids):
        image = Image.fromarray(original[index]).filter(
            ImageFilter.UnsharpMask(radius=1, percent=75, threshold=0)
        )
        output[n] = np.asarray(ImageEnhance.Contrast(image).enhance(1.4))
    output.flush()
    del output
    lookup = {old: new for new, old in enumerate(ids)}
    for row in rows:
        row["cache_index"] = lookup[row["cache_index"]]
    manifest = copy.deepcopy(source)
    old_fp = manifest.pop("fingerprint")
    manifest.update(
        records=rows,
        root=str(fixed.resolve()),
        fixed_texture_preprocessing_baked=True,
        experiment_texture_preprocessing={
            "radius": 1.0,
            "percent": 75,
            "threshold": 0,
            "contrast_factor": 1.4,
        },
        source_manifest_fingerprint=old_fp,
        pixel_cache={
            "path": "pixels-fixed.npy",
            "sha256": file_hash(fixed / "pixels-fixed.npy"),
            "count": len(ids),
            "dtype": "uint8",
            "shape": [256, 256, 3],
        },
    )
    manifest["fingerprint"] = digest(manifest)
    (fixed / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    owners = {}
    for row in source["records"]:
        prior = owners.setdefault(row["subject"], row["split"])
        if prior != row["split"]:
            raise ValueError("Person occurs in more than one split")
    mapping = {"건성": 0, "중성": 1, "지성": 2}
    with args.metadata.open(encoding="utf-8-sig", newline="") as f:
        metadata = list(csv.DictReader(f))
    subjects = set()
    labels = []
    for row in metadata:
        subject = row["subject_no"].strip().zfill(4)
        if subject in subjects:
            raise ValueError("Duplicate metadata subject")
        subjects.add(subject)
        label = row["얼굴피부타입"].strip()
        if subject in owners and label in mapping:
            labels.append(
                {"subject": subject, "split": owners[subject], "class_index": mapping[label]}
            )
    info = {
        "records": labels,
        "source_manifest_fingerprint": old_fp,
        "metadata_sha256": file_hash(args.metadata),
        "mapping": mapping,
    }
    info["fingerprint"] = digest(info)
    inventory.parent.mkdir(parents=True, exist_ok=True)
    inventory.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    print("Prepared fixed ROI cache and skin-type inventory")


if __name__ == "__main__":
    main()
