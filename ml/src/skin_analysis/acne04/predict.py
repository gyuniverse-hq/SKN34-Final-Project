"""Standalone four-grade inference, independent of the binary acne HTTP service."""

import argparse
import json
from pathlib import Path

import torch
from torchvision.models import resnet50

from .common import ARCHITECTURE, LABELS, PREPROCESSING
from .data import prepare_image


def configure_inference_precision(device):
    """Use IEEE float32 rather than cuDNN's default TF32 convolution math."""
    if torch.device(device).type == "cuda":
        torch.backends.fp32_precision = "ieee"
        torch.backends.cuda.matmul.fp32_precision = "ieee"
        torch.backends.cudnn.fp32_precision = "ieee"
        torch.backends.cudnn.conv.fp32_precision = "ieee"
        torch.backends.cudnn.benchmark = False
        torch.backends.cudnn.deterministic = True


def load_model(path, device="cpu"):
    bundle = torch.load(path, map_location="cpu", weights_only=True)
    if (
        bundle.get("schema") != "acne04-inference-v1"
        or bundle.get("architecture") != ARCHITECTURE
        or bundle.get("labels") != LABELS
        or bundle.get("grades") != list(range(4))
        or bundle.get("decoding") != "softmax_argmax"
        or bundle.get("preprocessing") != PREPROCESSING
    ):
        raise ValueError("Incompatible ACNE04 four-grade inference contract")
    model = resnet50(weights=None, num_classes=4)
    model.load_state_dict(bundle["model_state"], strict=True)
    if any(not torch.isfinite(v).all() for v in model.state_dict().values()):
        raise ValueError("Non-finite ACNE04 checkpoint")
    configure_inference_precision(device)
    return model.to(device).eval().requires_grad_(False), bundle


@torch.inference_mode()
def predict_image(model, raw, device="cpu"):
    configure_inference_precision(device)
    logits = model(prepare_image(raw).unsqueeze(0).to(device)).float()
    if logits.shape != (1, 4) or not torch.isfinite(logits).all():
        raise ValueError("Invalid four-grade model output")
    scores = logits.softmax(1)[0].cpu().tolist()
    grade = int(logits.argmax(1).item())
    return {"grade": grade, "label": LABELS[grade], "probabilities": scores}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkpoint", required=True)
    parser.add_argument("--image", required=True)
    args = parser.parse_args()
    torch.set_num_threads(4)
    model, _ = load_model(args.checkpoint)
    print(json.dumps(predict_image(model, Path(args.image).read_bytes())), flush=True)


if __name__ == "__main__":
    main()
