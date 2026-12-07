"""Versioned four-grade contracts, immutable experiment inputs and checkpoints."""

import hashlib
import json
import tomllib
from pathlib import Path

from ..config import PROJECT_ROOT, digest, write_json

DEFAULT_CONFIG = PROJECT_ROOT / "configs/acne04_wce_sam.toml"
LABELS = ["mild", "moderate", "severe", "very_severe"]
ARCHITECTURE = "acne04-resnet50-linear4-v1"
PREPROCESSING = {
    "schema": "acne04-full-image-256-rgb-imagenet-v1",
    "exif_transpose": True,
    "resize": [256, 256],
    "interpolation": "bilinear",
    "mean": [0.485, 0.456, 0.406],
    "std": [0.229, 0.224, 0.225],
}
TRAINING_FILES = [
    "acne04/common.py",
    "acne04/audit.py",
    "acne04/data.py",
    "acne04/train.py",
    "smartphone/train.py",
    "smartphone/backbones.py",
    "smartphone/sam.py",
    "runtime.py",
    "dataset.py",
    "config.py",
]


def file_hash(path):
    value = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def load_config(path=DEFAULT_CONFIG):
    config = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    for section, keys in {"data": ("root", "output"), "train": ("output",)}.items():
        for key in keys:
            config[section][key] = str((PROJECT_ROOT / config[section][key]).resolve())
    if config["data"]["folds"] != 5 or config["data"]["validation_folds"] != 6:
        raise ValueError("The fixed protocol requires five outer and six inner folds")
    if config["train"]["selected_fold"] != 0:
        raise ValueError("The delivered fold is preregistered as fold 0")
    return config


def training_source_hash():
    package = Path(__file__).resolve().parent.parent
    files = {name: file_hash(package / name) for name in TRAINING_FILES}
    files["uv.lock"] = file_hash(PROJECT_ROOT / "uv.lock")
    files["nia_metrics.py"] = file_hash(PROJECT_ROOT.parent / "server/nia/metrics.py")
    return digest(files)


def assert_splits(manifest):
    records = manifest["records"]
    lookup = {row["id"]: row for row in records}
    if len(lookup) != len(records) or len(manifest["folds"]) != 5:
        raise ValueError("Invalid record identities or outer folds")
    tested = []
    for fold in manifest["folds"]:
        assigned = []
        owners = {}
        for split in ("train", "valid", "test"):
            ids = fold[split]
            if not ids or len(set(ids)) != len(ids) or any(i not in lookup for i in ids):
                raise ValueError("Empty, duplicate or unknown split records")
            rows = [lookup[i] for i in ids]
            if {r["grade"] for r in rows} != set(range(4)):
                raise ValueError("Every split must contain all four grades")
            for row in rows:
                for field in ("id", "group", "sha256", "pixel_sha256"):
                    identity = field, row[field]
                    if identity in owners and owners[identity] != split:
                        raise ValueError(f"Cross-split leakage: {field}")
                    owners[identity] = split
            assigned.extend(ids)
        if len(assigned) != len(records) or set(assigned) != set(lookup):
            raise ValueError("Each fold must partition the complete eligible dataset")
        tested.extend(fold["test"])
    if len(tested) != len(records) or set(tested) != set(lookup):
        raise ValueError("Each image must be tested exactly once across outer folds")


def load_manifest(config, verify_cache=True):
    root = Path(config["data"]["output"])
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    claimed = manifest.pop("fingerprint")
    if (
        manifest.get("schema") != "acne04-data-v1"
        or digest(manifest) != claimed
        or manifest.get("preprocessing") != PREPROCESSING
        or manifest.get("data_config") != config["data"]
    ):
        raise ValueError("ACNE04 manifest/configuration fingerprint mismatch")
    manifest["fingerprint"] = claimed
    assert_splits(manifest)
    if verify_cache and file_hash(root / "pixels.npy") != manifest["cache"]["sha256"]:
        raise ValueError("Audited pixel cache changed")
    return manifest


__all__ = [
    "ARCHITECTURE",
    "DEFAULT_CONFIG",
    "LABELS",
    "PREPROCESSING",
    "assert_splits",
    "digest",
    "file_hash",
    "load_config",
    "load_manifest",
    "training_source_hash",
    "write_json",
]
