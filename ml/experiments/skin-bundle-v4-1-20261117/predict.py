"""Standalone inference for four ROI models and a full-image acne model."""

import argparse
import hashlib
import json
from pathlib import Path

import torch
from PIL import Image, ImageEnhance, ImageFilter, ImageOps
from torch import nn
from torchvision import transforms
from torchvision.models import mobilenet_v3_large

HERE = Path(__file__).resolve().parent
ROI_NORMALIZE = transforms.Compose(
    [
        transforms.ToTensor(),
        transforms.Normalize([0.485, 0.456, 0.406], [0.229, 0.224, 0.225]),
    ]
)
ACNE_NORMALIZE = transforms.Compose(
    [
        transforms.ToTensor(),
        transforms.Normalize([0.45815152, 0.361242, 0.29348266], [0.2814769, 0.226306, 0.20132513]),
    ]
)


def prepare(path):
    """The input for all original tasks is a task-specific pre-preprocessing ROI."""
    with Image.open(path) as image:
        if image.size != (256, 256):
            raise ValueError("Expected a task-specific 256x256 ROI before preprocessing")
        image = image.convert("RGB")
        image = image.filter(ImageFilter.UnsharpMask(radius=1, percent=75, threshold=0))
        return ROI_NORMALIZE(ImageEnhance.Contrast(image).enhance(1.4))


def prepare_acne(path):
    """Reproduce the 256px cache followed by 224px resize used in evaluation."""
    with Image.open(path) as image:
        image = ImageOps.exif_transpose(image).convert("RGB")
        image = image.resize((256, 256), Image.Resampling.BILINEAR)
        image = image.resize((224, 224), Image.Resampling.BILINEAR)
        return ACNE_NORMALIZE(image)


def predict(task, images):
    manifest = json.loads((HERE / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("schema") != "skin-binary-three-roi-type-and-acne-v1":
        raise ValueError("Unsupported bundle schema")
    if task not in manifest["models"]:
        raise ValueError("Unknown task")
    record = manifest["models"][task]
    root = HERE.resolve()
    weight_path = (root / record["file"]).resolve(strict=True)
    if not weight_path.is_relative_to(root):
        raise ValueError("Checkpoint escapes bundle")
    if hashlib.sha256(weight_path.read_bytes()).hexdigest() != record["sha256"]:
        raise ValueError("Checkpoint checksum mismatch")
    if not images or (task != "skin_type_roi" and len(images) != 1):
        raise ValueError("Provide one image, or one or more ROIs for skin_type_roi")
    if task == "acne":
        model = torch.jit.load(str(weight_path), map_location="cpu").eval()
        with torch.inference_mode():
            score = float(model(prepare_acne(images[0]).unsqueeze(0)).reshape(-1)[0])
        if not 0 <= score <= 1:
            raise ValueError("Invalid acne score")
        label = int(score >= record["threshold"])
        return dict(
            task=task,
            label=label,
            label_name=record["classes"][label],
            probability_caution=score,
            threshold=record["threshold"],
            score_type="uncalibrated_ldl_aggregated_score",
        )

    model = mobilenet_v3_large(weights=None)
    outputs = 3 if task == "skin_type_roi" else 1
    model.classifier[-1] = nn.Linear(model.classifier[-1].in_features, outputs)
    model.load_state_dict(
        torch.load(weight_path, map_location="cpu", weights_only=True)["model_state"], strict=True
    )
    model.eval()
    batch = torch.stack([prepare(path) for path in images])
    with torch.inference_mode():
        logits = model(batch).float()
        if task == "skin_type_roi":
            scores = logits.softmax(1).mean(0).tolist()
            index = max(range(3), key=lambda i: scores[i])
            return dict(
                task=task,
                label=record["classes"][index],
                scores=scores,
                classes=record["classes"],
                roi_count=len(images),
                score_type="mean_uncalibrated_softmax",
            )
        score = logits.reshape(-1).sigmoid()[0].item()
    label = int(score >= record["threshold"])
    return dict(
        task=task,
        label=label,
        label_name=record["classes"][label],
        probability_caution=score,
        threshold=record["threshold"],
        score_type="uncalibrated_sigmoid",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--task",
        required=True,
        choices=("pore", "pigmentation", "wrinkle", "skin_type_roi", "acne"),
    )
    parser.add_argument("--image", required=True, action="append")
    args = parser.parse_args()
    print(json.dumps(predict(args.task, args.image), ensure_ascii=False))


if __name__ == "__main__":
    main()
