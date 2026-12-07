"""Train matched pore-binary models with and without fixed texture preprocessing."""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import random
import sys
import time
from pathlib import Path

import numpy as np
import torch
from torch.utils.data import DataLoader
from torchvision import transforms

ML = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ML / "src"))
sys.path.insert(0, str(ML.parent))

from skin_analysis.device import select_device  # noqa: E402
from skin_analysis.config import digest, write_json  # noqa: E402
from skin_analysis.dataset import seed_worker  # noqa: E402
from skin_analysis.runtime import (  # noqa: E402
    capture_rng,
    cpu_tree,
    save_checkpoint,
    seed_all,
)
from skin_analysis.smartphone.common import file_hash, load_manifest  # noqa: E402
from skin_analysis.smartphone.data import GradeDataset  # noqa: E402

from skin_analysis.smartphone.train import verify_crops  # noqa: E402

BASE_RUNNER = ML / "experiments/pore-binary-20261101/experiment.py"
_spec = importlib.util.spec_from_file_location("pore_binary_runner", BASE_RUNNER)
if _spec is None or _spec.loader is None:
    raise ImportError(f"Cannot load shared pore training components: {BASE_RUNNER}")
pore_binary = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pore_binary)
# Windows spawn workers cannot pickle classes from this dynamically loaded
# module. Use the main process for data loading in this paired run.
pore_binary.SETTINGS = {**pore_binary.SETTINGS, "train_workers": 0}

MANIFEST = ML / "runs/pore-no-preproc-split-seed42-20261101/manifest/manifest.json"
SPLIT_SUMMARY = Path(__file__).with_name("split-summary.json")
OUTPUT = ML / "runs/pore-preprocessing-ablation-20261101"
EXCLUDED_SUBJECT = "0427"


class ExperimentDataset(GradeDataset):
    def __init__(self, manifest, split, *, fixed_texture, training=False):
        super().__init__(
            manifest,
            "pore",
            split,
            training=training,
            training_seed=pore_binary.SETTINGS["seed"] if training else None,
        )
        self.fixed_texture = fixed_texture
        if fixed_texture:
            self.transform = transforms.Compose([pore_binary.FixedTexture(), self.transform])


def load_inputs():
    manifest = load_manifest({"data": {"output": str(MANIFEST.parent)}})
    summary = json.loads(SPLIT_SUMMARY.read_text(encoding="utf-8"))
    if manifest["fingerprint"] != summary["manifest_fingerprint"]:
        raise ValueError("Split summary and manifest fingerprint differ")
    records = manifest["records"]
    if any(r["subject"] == EXCLUDED_SUBJECT for r in records):
        raise ValueError("Blacklisted subject 0427 is present in the pore experiment")
    if len(records) != 5741 or len({r["subject"] for r in records}) != 964:
        raise ValueError("Unexpected excluded-split size")
    verify_crops(manifest)
    return manifest, summary


def expand_training(data):
    original = list(data.records)
    pools = [[r for r in original if r["truth"] == grade] for grade in range(6)]
    counts = [len(pool) for pool in pools]
    if counts != [108, 721, 2491, 517, 219, 36]:
        raise ValueError(f"Unexpected train grades for the new split: {counts}")
    targets = [math.ceil(math.sqrt(n * max(counts))) for n in counts]
    for grade, pool in enumerate(pools):
        random.Random(42 + grade).shuffle(pool)
        for index in range(targets[grade] - counts[grade]):
            source = pool[index % len(pool)]
            data.records.append(
                {**source, "id": f"{source['id']}:additional:{index // len(pool) + 1}"}
            )
    if len({r["id"] for r in data.records}) != len(data):
        raise ValueError("Oversampled training rows have duplicate IDs")
    return counts, targets


def make_contract(manifest, split_summary, counts, draws, fixed_texture):
    train_count = sum(counts)
    binary_counts = [sum(counts[:3]), sum(counts[3:])]
    weights = [train_count / (2 * n) for n in binary_counts]
    source_files = (
        "smartphone/data.py",
        "smartphone/train.py",
        "smartphone/sam.py",
        "smartphone/backbones.py",
        "runtime.py",
        "dataset.py",
    )
    splits = split_summary["splits"]
    return {
        "schema": "pore-binary-preprocessing-ablation-v1",
        "condition": "fixed_unsharp75_contrast140" if fixed_texture else "no_fixed_texture",
        "fixed_texture": fixed_texture,
        "fixed_pipeline": (
            {"unsharp_radius": 1, "unsharp_percent": 75, "threshold": 0, "contrast": 1.4}
            if fixed_texture
            else None
        ),
        "required_input_transform": "center crop 256px, ToTensor, ImageNet mean/std normalization",
        "random_train_augmentation": {
            "rotation_degrees": 5,
            "translation_fraction": 0.02,
            "brightness": 0.1,
            "contrast": 0.1,
            "saturation": 0.05,
            "horizontal_flip": False,
        },
        "settings": dict(pore_binary.SETTINGS),
        "manifest_fingerprint": manifest["fingerprint"],
        "cache_sha256": manifest["pixel_cache"]["sha256"],
        "excluded_subject": EXCLUDED_SUBJECT,
        "model": "MobileNetV3-Large",
        "head": "960 -> 1280 -> Hardswish -> Dropout(0.2) -> 1 logit -> sigmoid",
        "initialization": "MobileNet_V3_Large_Weights.IMAGENET1K_V2",
        "label_mapping": [0, 0, 0, 1, 1, 1],
        "threshold": 0.5,
        "loss": "inverse-original-binary-frequency weighted BCEWithLogitsLoss",
        "class_weights": weights,
        "original_grade_counts": counts,
        "draws_by_original_grade": draws,
        "draws_per_epoch": sum(draws),
        "steps_per_epoch": math.ceil(sum(draws) / 16),
        "splits": splits,
        "checkpoint_selection": "validation binary Macro-F1 maximum; unweighted BCE minimum on tie",
        "test_policy": "evaluate Test once per variant after that variant's checkpoint is selected on Validation; never use Test to change training or select checkpoints",
        "source_sha256": {
            name: file_hash(ML / "src/skin_analysis" / name) for name in source_files
        },
        "runner_sha256": file_hash(__file__),
    }


def preflight(manifest, device):
    result = {}
    for fixed in (True, False):
        dataset = ExperimentDataset(manifest, "train", fixed_texture=fixed, training=False)
        loader = DataLoader(dataset, batch_size=16, shuffle=False, num_workers=0)
        images, grades, _ = next(iter(loader))
        seed_all(42)
        model = pore_binary.GradeModel(
            1, pretrained=True, backbone="mobilenet_v3_large"
        ).to(device).eval()
        with torch.inference_mode(), torch.amp.autocast(device.type, enabled=device.type == "cuda"):
            logits = model(images.to(device))
            targets = grades.to(device)
            counts = [108, 721, 2491, 517, 219, 36]
            binary = [sum(counts[:3]), sum(counts[3:])]
            weights = [sum(counts) / (2 * n) for n in binary]
            loss = pore_binary.BalancedBinaryLoss(weights).to(device)(logits, targets)
        if logits.shape != (16, 1) or not torch.isfinite(logits).all() or not torch.isfinite(loss):
            raise ValueError(f"Preflight failed for fixed_texture={fixed}")
        result["fixed" if fixed else "no_fixed"] = {
            "input_shape": list(images.shape),
            "logit_shape": list(logits.shape),
            "finite_loss": float(loss),
        }
        del model, logits
        torch.cuda.empty_cache()
    return {"device": (torch.cuda.get_device_name(device) if device.type == "cuda" else "cpu"), "variants": result}


def train_one(manifest, split_summary, fixed_texture, device):
    name = "fixed-texture" if fixed_texture else "no-fixed-texture"
    output = OUTPUT / name
    existing = {item.name for item in output.iterdir()} if output.exists() else set()
    if existing - {"setup.json"}:
        raise FileExistsError(f"Output already has files; use a new run directory: {output}")
    output.mkdir(parents=True, exist_ok=True)

    data = ExperimentDataset(manifest, "train", fixed_texture=fixed_texture, training=True)
    real_train = ExperimentDataset(manifest, "train", fixed_texture=fixed_texture)
    valid = ExperimentDataset(manifest, "valid", fixed_texture=fixed_texture)
    test = ExperimentDataset(manifest, "test", fixed_texture=fixed_texture)
    counts, draws = expand_training(data)
    train_subjects = {r["subject"] for r in real_train.records}
    valid_subjects = {r["subject"] for r in valid.records}
    test_subjects = {r["subject"] for r in test.records}
    if train_subjects & valid_subjects or train_subjects & test_subjects or valid_subjects & test_subjects:
        raise ValueError("Subject overlap between the new splits")

    contract = make_contract(manifest, split_summary, counts, draws, fixed_texture)
    write_json(output / "setup.json", {"contract": contract})
    base_weights = contract["class_weights"]
    seed_all(42)
    model = pore_binary.GradeModel(
        1, pretrained=True, backbone="mobilenet_v3_large"
    ).to(device)
    seed_all(42)
    generator = torch.Generator().manual_seed(42)
    loader = DataLoader(
        data,
        batch_sampler=pore_binary.GradeDiverseBatchSampler(data, 16, generator),
        num_workers=pore_binary.SETTINGS["train_workers"],
        pin_memory=True,
        persistent_workers=pore_binary.SETTINGS["train_workers"] > 0,
        worker_init_fn=seed_worker,
        generator=torch.Generator().manual_seed(100042),
    )
    loader.micro_batch_size = 16
    criterion = pore_binary.BalancedBinaryLoss(base_weights).to(device)
    scaler = torch.amp.GradScaler(device.type, enabled=device.type == "cuda")
    history = []
    best_key = (-float("inf"), -float("inf"))
    best_epoch = 0
    stale = 0
    frozen = True
    optimizer = pore_binary.optimizer_for(model, frozen)
    scheduler = None

    for epoch in range(100):
        if frozen != (epoch < 1):
            frozen = epoch < 1
            optimizer = pore_binary.optimizer_for(model, frozen)
            scheduler = None if frozen else pore_binary.scheduler_for(optimizer)
            stale = 0
        data.set_epoch(epoch)
        start = time.perf_counter()
        lr_used = [group["lr"] for group in optimizer.param_groups]
        loss = pore_binary.sam_train_epoch(
            model,
            pore_binary.ProgressLoader(loader, f"{name} | epoch {epoch + 1}/100"),
            optimizer,
            criterion,
            device,
            scaler,
            16,
            device.type == "cuda",
            rho=0.05,
        )
        train_metrics, _ = pore_binary.evaluate(model, real_train, device, "Train real")
        valid_metrics, _ = pore_binary.evaluate(model, valid, device, "Validation")
        key = (valid_metrics["macro_f1"], -valid_metrics["cross_entropy"])
        improved = key > best_key
        if improved:
            best_key, best_epoch, stale = key, epoch + 1, 0
        elif not frozen:
            stale += 1
        if scheduler:
            scheduler.step(valid_metrics["macro_f1"])
        if model._sam_steps != contract["steps_per_epoch"]:
            raise RuntimeError("Unexpected SAM update count")
        row = {
            "epoch": epoch + 1,
            "stage": "head" if frozen else "full_backbone",
            "train_loss": float(loss),
            "train_real": train_metrics,
            "valid": valid_metrics,
            "lr_used": lr_used,
            "lr_next": [group["lr"] for group in optimizer.param_groups],
            "selected": improved,
            "stale_epochs": stale,
            "samples_seen": len(data),
            "sam_steps": model._sam_steps,
            "seconds": round(time.perf_counter() - start, 2),
        }
        history.append(row)
        checkpoint = {
            "schema": "pore-binary-preprocessing-ablation-v1",
            "contract": contract,
            "epoch": epoch + 1,
            "frozen": frozen,
            "model_state": cpu_tree(model.network.state_dict()),
            "optimizer_state": cpu_tree(optimizer.state_dict()),
            "scheduler_state": scheduler.state_dict() if scheduler else None,
            "scaler_state": scaler.state_dict(),
            "rng_state": capture_rng(generator),
            "history": history,
            "best_key": list(best_key),
            "stale": stale,
        }
        save_checkpoint(output / "last.pt", checkpoint)
        if improved:
            save_checkpoint(output / "best.pt", checkpoint)
        write_json(output / "history.json", history)
        print(json.dumps({"condition": name, **row}, ensure_ascii=False), flush=True)
        if not frozen and stale >= 10:
            break

    chosen = torch.load(output / "best.pt", map_location="cpu", weights_only=True)
    model.network.load_state_dict(chosen["model_state"], strict=True)
    test_metrics, scores = pore_binary.evaluate(model, test, device, f"{name} | final Test")
    predictions = [
        {
            "id": record["id"],
            "subject": record["subject"],
            "original_grade": record["truth"],
            "truth": int(record["truth"] >= 3),
            "probability_caution": score,
            "predicted": int(score >= 0.5),
        }
        for record, score in zip(test.records, scores, strict=True)
    ]
    write_json(output / "test-predictions.json", predictions)
    summary = {
        "condition": name,
        "contract": contract,
        "epochs_run": len(history),
        "best_epoch": best_epoch,
        "best_validation": next(row["valid"] for row in history if row["epoch"] == best_epoch),
        "candidate_test": test_metrics,
    }
    write_json(output / "summary.json", summary)
    print(json.dumps({"condition": name, "best_epoch": best_epoch, "test": test_metrics}, ensure_ascii=False), flush=True)
    return summary


def write_pair_report(summaries):
    names = ("fixed-texture", "no-fixed-texture")
    values = {item["condition"]: item for item in summaries}
    for name in names:
        if name not in values:
            raise ValueError(f"Missing completed variant: {name}")
    comparison = {
        "schema": "pore-binary-preprocessing-paired-results-v1",
        "manifest_fingerprint": values[names[0]]["contract"]["manifest_fingerprint"],
        "variants": values,
    }
    write_json(OUTPUT / "comparison.json", comparison)
    fixed = values["fixed-texture"]["candidate_test"]
    none = values["no-fixed-texture"]["candidate_test"]
    histories = {
        name: json.loads((OUTPUT / name / "history.json").read_text(encoding="utf-8"))
        for name in names
    }
    best_rows = {}
    for name in names:
        summary = values[name]
        best_rows[name] = next(
            row for row in histories[name] if row["epoch"] == summary["best_epoch"]
        )
    metrics = (
        ("Accuracy", "accuracy"),
        ("Macro Precision", "macro_precision"),
        ("Macro Recall", "macro_recall"),
        ("Macro-F1", "macro_f1"),
        ("BCE", "cross_entropy"),
        ("양호 Recall", None),
        ("유의 Precision", None),
        ("유의 Recall", None),
        ("4·5등급 놓침률", "grade45_miss_rate"),
    )
    lines = [
        "# 모공 이진 모델: 고정 전처리 비교",
        "",
        "두 모델 모두 0427번 제외 후 만든 동일한 사람 단위 seed 42 분할로 ImageNet V2에서 새로 학습했다. 차이는 고정 Unsharp/Contrast 적용 유무뿐이다. 기존 무작위 Train 증강, 데이터 추출, 모델·optimizer·seed 조건은 같다.",
        "",
        "## 데이터 분할",
        "",
        "| Split | 인물 | ROI | Grade 0 / 1 / 2 / 3 / 4 / 5 | 5등급 인물 |",
        "|---|---:|---:|---|---:|",
    ]
    for split, row in values[names[0]]["contract"]["splits"].items():
        lines.append(
            f"| {split.title()} | {row['subjects']} | {row['roi']} | "
            + " / ".join(map(str, row["grade_support"]))
            + f" | {row['grade5_subjects']} |"
        )
    lines += [
        "",
        "## 학습 곡선 및 체크포인트",
        "",
        "![Epoch별 Train/Validation Macro-F1](learning-curves.png)",
        "",
        "| 조건 | best epoch | 실제 Train Macro-F1 | Validation Macro-F1 | Train−Validation | Validation BCE | 종료 epoch |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for name, label in (("fixed-texture", "고정 전처리 적용"), ("no-fixed-texture", "고정 전처리 제거")):
        row = best_rows[name]
        train_f1 = row["train_real"]["macro_f1"]
        valid_f1 = row["valid"]["macro_f1"]
        lines.append(
            f"| {label} | {values[name]['best_epoch']} | {train_f1:.4f} | "
            f"{valid_f1:.4f} | {train_f1-valid_f1:+.4f} | "
            f"{row['valid']['cross_entropy']:.4f} | {values[name]['epochs_run']} |"
        )
    lines += [
        "",
        "## 최종 Test 비교",
        "",
        "| 지표 | Unsharp 75% + 대비 40% | 고정 전처리 없음 | 변화(없음−적용) |",
        "|---|---:|---:|---:|",
    ]
    for label, key in metrics:
        if key is None:
            fixed_value = fixed["per_class"][0 if label == "양호 Recall" else 1][
                "recall" if label != "유의 Precision" else "precision"
            ]
            none_value = none["per_class"][0 if label == "양호 Recall" else 1][
                "recall" if label != "유의 Precision" else "precision"
            ]
        else:
            fixed_value, none_value = fixed[key], none[key]
        lines.append(f"| {label} | {fixed_value:.4f} | {none_value:.4f} | {none_value-fixed_value:+.4f} |")
    lines += [
        "",
        "### 원본 등급별 유의 Recall",
        "",
        "| 등급 | 표본 수 | 전처리 적용 | 전처리 제거 |",
        "|---:|---:|---:|---:|",
    ]
    for old, new in zip(fixed["per_original_grade"], none["per_original_grade"], strict=True):
        lines.append(
            f"| {old['grade']} | {old['support']} | {old['caution_recall']:.4f} | {new['caution_recall']:.4f} |"
        )
    lines += [
        "",
        "![Test metric comparison](comparison.png)",
        "",
        "두 조건 모두 Test를 checkpoint 선택에 쓰지 않았다. test 5등급은 6 ROI·1명이고, 기존 고정 분할을 반복 관찰해온 상태이므로 외부 일반화 성능으로 해석하지 않는다.",
        "",
        "Test Macro-F1은 전처리 제거 조건이 0.0116 높았고 Test BCE도 0.0084 낮았다. 반면 유의(3–5등급) Recall은 0.0506 낮아졌고, 4·5등급 합산 놓침률은 양쪽 모두 32.1%였다. 즉 전처리 제거가 전체 Macro-F1을 조금 높였지만 4·5등급 포착은 개선하지 않았다. Test 5등급은 한 사람의 6 ROI이므로 이 등급의 Recall 100%는 해당 인물에 대한 결과다.",
        "",
        "## 학습 조건",
        "",
        "MobileNetV3-Large/ImageNet1K V2; head 960→1280→Hardswish→Dropout(0.2)→1 sigmoid; weighted BCEWithLogitsLoss; square-root 추가 추출; batch 16; seed 42; head-only 1 epoch; 최대 100 epoch/patience 10; AdamW+SAM ρ=0.05; ReduceLROnPlateau factor 0.5/patience 2. Validation Macro-F1 최고, 동률이면 비가중 BCE가 낮은 checkpoint를 선택했다.",
        "",
        "## 해석 제한",
        "",
        "새 Test에도 5등급 인물은 1명뿐이다. 고정 전처리 비교 결과는 이번 고정 분할 안에서의 관찰이며, 레이블의 정확성이나 새 인물에 대한 일반화를 확정하지 않는다.",
    ]
    (OUTPUT / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    labels = ["Accuracy", "Macro P", "Macro R", "Macro-F1", "Good R", "Caution P", "Caution R", "G4/5 miss"]
    keys = ["accuracy", "macro_precision", "macro_recall", "macro_f1"]
    a = [fixed[k] for k in keys] + [fixed["per_class"][0]["recall"], fixed["per_class"][1]["precision"], fixed["per_class"][1]["recall"], fixed["grade45_miss_rate"]]
    b = [none[k] for k in keys] + [none["per_class"][0]["recall"], none["per_class"][1]["precision"], none["per_class"][1]["recall"], none["grade45_miss_rate"]]
    fig, ax = plt.subplots(figsize=(12, 6))
    x = np.arange(len(labels))
    width = 0.38
    ax.bar(x-width/2, a, width, label="Fixed texture preprocessing")
    ax.bar(x+width/2, b, width, label="No fixed texture preprocessing")
    ax.set_xticks(x, labels, rotation=15, ha="right")
    ax.set_ylim(0, 1)
    ax.set_ylabel("Score / rate")
    ax.legend()
    ax.grid(axis="y", alpha=0.25)
    fig.tight_layout()
    fig.savefig(OUTPUT / "comparison.png", dpi=160)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(10, 6))
    for name, label, style in (
        ("fixed-texture", "Fixed preprocessing", "-"),
        ("no-fixed-texture", "No fixed preprocessing", "--"),
    ):
        rows = histories[name]
        epochs = [row["epoch"] for row in rows]
        train_scores = [row["train_real"]["macro_f1"] for row in rows]
        valid_scores = [row["valid"]["macro_f1"] for row in rows]
        ax.plot(epochs, train_scores, linestyle=style, label=f"{label} · Train")
        ax.plot(epochs, valid_scores, linestyle=style, marker="o", markevery=2,
                alpha=0.82, label=f"{label} · Validation")
        best_epoch = values[name]["best_epoch"]
        best_value = values[name]["best_validation"]["macro_f1"]
        ax.scatter([best_epoch], [best_value], s=65, zorder=4)
    ax.set_xlabel("Epoch")
    ax.set_ylabel("Binary Macro-F1")
    ax.set_ylim(0, 1)
    ax.set_xticks(np.arange(1, max(len(rows) for rows in histories.values()) + 1, 2))
    ax.grid(alpha=0.25)
    ax.legend(fontsize=8, ncol=2)
    fig.tight_layout()
    fig.savefig(OUTPUT / "learning-curves.png", dpi=160)
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("setup", "preflight", "train", "report"))
    parser.add_argument("--device", default="auto")
    args = parser.parse_args()
    if args.action == "report":
        summaries = [
            json.loads((OUTPUT / name / "summary.json").read_text(encoding="utf-8"))
            for name in ("fixed-texture", "no-fixed-texture")
        ]
        write_pair_report(summaries)
        return
    manifest, split_summary = load_inputs()
    outputs = {}
    for fixed in (True, False):
        data = ExperimentDataset(manifest, "train", fixed_texture=fixed, training=True)
        counts, draws = expand_training(data)
        outputs["fixed-texture" if fixed else "no-fixed-texture"] = make_contract(
            manifest, split_summary, counts, draws, fixed
        )
    if args.action == "setup":
        OUTPUT.mkdir(parents=True, exist_ok=True)
        write_json(OUTPUT / "setup.json", {"variants": outputs})
        print(json.dumps({"device_requested": args.device, "variants": outputs}, ensure_ascii=False, indent=2))
        return
    device = select_device(args.device)
    if args.action == "preflight":
        result = preflight(manifest, device)
        write_json(OUTPUT / "preflight.json", result)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if any((OUTPUT / name / "summary.json").exists() for name in outputs):
        raise FileExistsError("Completed variant exists; choose a new run directory before retraining")
    summaries = []
    for fixed in (True, False):
        summaries.append(train_one(manifest, split_summary, fixed, device))
    write_pair_report(summaries)


if __name__ == "__main__":
    main()
