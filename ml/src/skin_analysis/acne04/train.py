"""Fixed-budget ACNE04 WCE/SAM training; test images are never loaded here."""

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

import torch
from server.nia.metrics import classification
from torchvision.models import ResNet50_Weights

from ..runtime import (
    capture_rng,
    cpu_tree,
    environment_metadata,
    restore_rng,
    save_checkpoint,
    seed_all,
    select_cuda,
)
from ..smartphone.sam import optimization_spec
from ..smartphone.sam import train_epoch as sam_train_epoch
from ..smartphone.train import GradeModel, criterion_for, make_loader, optimizer_for, predict
from .common import (
    ARCHITECTURE,
    DEFAULT_CONFIG,
    LABELS,
    PREPROCESSING,
    digest,
    file_hash,
    load_config,
    load_manifest,
    training_source_hash,
    write_json,
)
from .data import Acne04Dataset


def initialize(seed):
    seed_all(seed)
    model = GradeModel(4, pretrained=True)
    weights_path = (
        Path(torch.hub.get_dir())
        / "checkpoints"
        / ResNet50_Weights.IMAGENET1K_V2.url.rsplit("/", 1)[1]
    )
    original = torch.load(weights_path, map_location="cpu", weights_only=True)
    for key, value in model.network.state_dict().items():
        if not key.startswith("fc.") and not torch.equal(value, original[key]):
            raise ValueError("Initial backbone differs from ImageNet V2")
    initialization = {
        "source": "torchvision/ResNet50_Weights.IMAGENET1K_V2",
        "sha256": file_hash(weights_path),
        "head_seed": seed,
        "backbone_tensor_equality_verified": True,
        "new_head_outputs": 4,
    }
    seed_all(seed)
    return model, initialization


def verify_originals(manifest):
    root = Path(manifest["root"]) / "JPEGImages"
    for row in manifest["records"]:
        if file_hash(root / row["id"]) != row["sha256"]:
            raise ValueError("Original image changed since audit")
    for name, expected in manifest["annotations"].items():
        if file_hash(Path(manifest["root"]) / name) != expected:
            raise ValueError("Original annotation list changed since audit")


def best_key(metrics):
    return metrics["macro_f1"], -metrics["mae"]


def train_fold(config, fold, resume=None):
    torch.set_num_threads(4)
    settings = config["train"]
    if fold not in range(5) or settings["optimizer"] != "sam_adamw":
        raise ValueError("Expected a fold in 0..4 and SAM-AdamW")
    if settings["loss"] != "weighted_cross_entropy":
        raise ValueError("This protocol requires weighted cross entropy")
    manifest = load_manifest(config)
    verify_originals(manifest)
    signature = digest(
        {
            "config": config,
            "manifest": manifest["fingerprint"],
            "source": training_source_hash(),
        }
    )
    output = Path(settings["output"]) / f"fold-{fold}"
    if resume is None and output.exists():
        raise FileExistsError("Existing training run; explicitly resume its last.pt")
    if resume is not None and Path(resume).resolve() != (output / "last.pt").resolve():
        raise ValueError("Resume must use the same fold's last.pt")
    checkpoint = torch.load(resume, weights_only=True, map_location="cpu") if resume else None
    if checkpoint and (
        checkpoint.get("schema") != "acne04-training-v1"
        or checkpoint["signature"] != signature
        or checkpoint["fold"] != fold
        or checkpoint["architecture"] != ARCHITECTURE
    ):
        raise ValueError("Resume data, code, configuration or fold differs")
    output.mkdir(parents=True, exist_ok=True)
    device = select_cuda(settings["device_uuid"])
    seed_all(settings["seed"])
    if checkpoint:
        model = GradeModel(4, pretrained=False)
        model.network.load_state_dict(checkpoint["model_state"], strict=True)
        initialization = checkpoint["initialization"]
    else:
        model, initialization = initialize(settings["seed"])
    model = model.to(device)
    training = Acne04Dataset(manifest, config["data"]["output"], fold, "train", settings["seed"])
    validation = Acne04Dataset(manifest, config["data"]["output"], fold, "valid")
    train_evaluation = Acne04Dataset(manifest, config["data"]["output"], fold, "train")
    generator = torch.Generator().manual_seed(settings["seed"])
    train_loader = make_loader(training, settings, generator, training=True)
    valid_loader = make_loader(validation, settings)
    train_eval_loader = make_loader(train_evaluation, settings)
    criterion, loss_spec = criterion_for(
        [r["grade"] for r in training.records], 4, settings, device
    )
    optimization = optimization_spec(settings)
    scaler = torch.amp.GradScaler("cuda", enabled=settings["amp"])
    start = checkpoint["epoch"] + 1 if checkpoint else 0
    history = checkpoint["history"] if checkpoint else []
    selected_key = tuple(checkpoint["best_key"]) if checkpoint else (-1.0, -float("inf"))
    frozen = start < settings["freeze_epochs"]
    optimizer, scheduler = optimizer_for(model, settings, frozen)
    if checkpoint:
        if checkpoint["stage"] == ("head" if frozen else "full_backbone"):
            optimizer.load_state_dict(checkpoint["optimizer_state"])
            if scheduler:
                scheduler.load_state_dict(checkpoint["scheduler_state"])
        scaler.load_state_dict(checkpoint["scaler_state"])
        restore_rng(checkpoint["rng_state"], generator)
    environment = environment_metadata()
    total = settings["freeze_epochs"] + settings["finetune_epochs"]
    for epoch in range(start, total):
        tick = time.perf_counter()
        training.set_epoch(epoch)
        now_frozen = epoch < settings["freeze_epochs"]
        if now_frozen != frozen:
            frozen = now_frozen
            optimizer, scheduler = optimizer_for(model, settings, frozen)
        loss = sam_train_epoch(
            model,
            train_loader,
            optimizer,
            criterion,
            device,
            scaler,
            settings["effective_batch"],
            settings["amp"],
            rho=settings["sam_rho"],
        )
        truth, predicted, _, valid_loss = predict(model, valid_loader, device)
        metrics = classification(truth, predicted, 4)
        key = best_key(metrics)
        improved = key > selected_key
        if improved:
            selected_key = key
        if scheduler:
            scheduler.step()
        # Diagnostic train evaluation must leave the next training RNG unchanged.
        state = capture_rng(generator)
        try:
            train_truth, train_predicted, _, train_eval_loss = predict(
                model, train_eval_loader, device
            )
            train_metrics = classification(train_truth, train_predicted, 4)
        finally:
            restore_rng(state, generator)
        row = {
            "fold": fold,
            "epoch": epoch + 1,
            "stage": "head" if frozen else "full_backbone",
            "train_loss": loss,
            "train_eval_loss": train_eval_loss,
            "train_macro_f1": train_metrics["macro_f1"],
            "train_accuracy": train_metrics["accuracy"],
            "valid_loss": valid_loss,
            "valid_macro_f1": metrics["macro_f1"],
            "valid_accuracy": metrics["accuracy"],
            "valid_mae": metrics["mae"],
            "selected": improved,
            "seconds": time.perf_counter() - tick,
            "sam_steps": model._sam_steps,
            "amp_overflow_retries": model._amp_overflow_retries,
        }
        history.append(row)
        saved = {
            "schema": "acne04-training-v1",
            "architecture": ARCHITECTURE,
            "labels": LABELS,
            "grades": list(range(4)),
            "decoding": "softmax_argmax",
            "preprocessing": PREPROCESSING,
            "fold": fold,
            "signature": signature,
            "model_state": cpu_tree(model.network.state_dict()),
            "initialization": initialization,
            "manifest_fingerprint": manifest["fingerprint"],
            "epoch": epoch,
            "stage": row["stage"],
            "history": history,
            "best_key": list(selected_key),
            "train_config": settings,
            "optimizer_state": cpu_tree(optimizer.state_dict()),
            "scheduler_state": scheduler.state_dict() if scheduler else None,
            "scaler_state": scaler.state_dict(),
            "rng_state": capture_rng(generator),
            "environment": environment,
            "loss_spec": loss_spec,
            "optimization_spec": optimization,
            "selection": "validation macro-F1 maximum; MAE minimum; earliest epoch",
        }
        save_checkpoint(output / "last.pt", saved)
        if improved:
            save_checkpoint(output / "best.pt", saved)
        write_json(output / "history.json", history)
        print(json.dumps(row), flush=True)
    best = torch.load(output / "best.pt", weights_only=True, map_location="cpu")
    exported = {
        k: best[k]
        for k in (
            "architecture",
            "labels",
            "grades",
            "decoding",
            "preprocessing",
            "fold",
            "signature",
            "model_state",
            "initialization",
            "manifest_fingerprint",
            "epoch",
            "train_config",
            "loss_spec",
            "optimization_spec",
            "selection",
            "environment",
        )
    }
    exported["schema"] = "acne04-inference-v1"
    save_checkpoint(output / "inference.pt", exported)
    write_json(
        output / "summary.json",
        {
            "fold": fold,
            "epochs": len(history),
            "selected_epoch": best["epoch"] + 1,
            "selected_valid": history[best["epoch"]],
            "sha256": file_hash(output / "inference.pt"),
            "signature": signature,
            "manifest_fingerprint": manifest["fingerprint"],
        },
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    parser.add_argument("--fold", default="all", choices=["all", "0", "1", "2", "3", "4"])
    parser.add_argument("--resume")
    args = parser.parse_args()
    if args.fold == "all":
        if args.resume:
            raise ValueError("Resume one specified fold, then start remaining folds explicitly")
        for fold in range(5):
            subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "skin_analysis.acne04.train",
                    "--config",
                    str(Path(args.config).resolve()),
                    "--fold",
                    str(fold),
                ],
                check=True,
            )
    else:
        train_fold(load_config(args.config), int(args.fold), args.resume)


if __name__ == "__main__":
    main()
