"""Build a v4.1-format research bundle from newly trained checkpoints."""

import argparse
import hashlib
import importlib.util
import json
import shutil
import tempfile
from importlib.metadata import version
from pathlib import Path

import torch
from PIL import Image
from torch import nn
from torchvision.models import mobilenet_v3_large

HERE = Path(__file__).resolve().parent
TASKS = ("pore", "wrinkle", "pigmentation", "skin_type_roi")


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for task in (*TASKS, "acne"):
        p.add_argument("--" + task.replace("_", "-"), type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    if args.output.exists():
        raise FileExistsError(args.output)
    paths = {t: getattr(args, t) for t in (*TASKS, "acne")}
    for path in paths.values():
        if not path.is_file():
            raise FileNotFoundError(path)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.output.parent, prefix=".v41-build-") as temp:
        bundle = Path(temp) / "bundle"
        (bundle / "weights").mkdir(parents=True)
        records = {}
        for task in TASKS:
            ckpt = torch.load(paths[task], map_location="cpu", weights_only=True)
            state = ckpt["model_state"]
            classes = 3 if task == "skin_type_roi" else 1
            model = mobilenet_v3_large(weights=None)
            model.classifier[-1] = nn.Linear(model.classifier[-1].in_features, classes)
            model.load_state_dict(state, strict=True)
            target = bundle / "weights" / f"{task}.pt"
            torch.save({"model_state": state}, target)
            records[task] = {
                "file": f"weights/{task}.pt",
                "sha256": sha(target),
                "source_sha256": sha(paths[task]),
                "classes": ["건성", "중성", "지성"] if classes == 3 else ["양호", "유의"],
                "threshold": 0.5,
                "architecture": "mobilenet_v3_large",
            }
        model = torch.jit.load(str(paths["acne"]), map_location="cpu").eval()
        with torch.inference_mode():
            scores = model(torch.zeros(2, 3, 224, 224)).reshape(-1)
        if (
            scores.shape != (2,)
            or not torch.isfinite(scores).all()
            or not ((0 <= scores) & (scores <= 1)).all()
        ):
            raise ValueError("Acne model must produce one score in [0,1] per image")
        target = bundle / "weights/acne.pt"
        shutil.copy2(paths["acne"], target)
        records["acne"] = {
            "file": "weights/acne.pt",
            "sha256": sha(target),
            "classes": ["양호", "주의"],
            "threshold": 0.5,
            "architecture": "MobileNetV3-Large LDL TorchScript",
        }
        manifest = {
            "schema": "skin-binary-three-roi-type-and-acne-v1",
            "bundle_version": "4.1-retrained",
            "models": records,
            "note": "Newly trained weights; original v4.1 metrics do not apply.",
        }
        (bundle / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        shutil.copy2(HERE / "predict.py", bundle / "predict.py")
        (bundle / "requirements.txt").write_text(
            "\n".join(f"{name}=={version(name)}" for name in ("torch", "torchvision", "Pillow"))
            + "\n",
            encoding="utf-8",
        )
        (bundle / "MODEL_SPEC.md").write_text(
            "# skin-analysis-v4.1 재학습 번들\n\n"
            "새 가중치의 지표는 별도로 평가해야 합니다.\n\n"
            "모공·주름·색소침착: 256px ROI, 언샤프 75%, 대비 1.4, "
            "ImageNet 정규화, sigmoid 유의 점수.\n\n"
            "피부타입: 같은 ROI 전처리, 건성·중성·지성 softmax.\n\n"
            "여드름: 전체 이미지 256px 후 224px, ACNE04 정규화, "
            "LDL 두 head의 합산 분포에서 1-P(0). 0등급은 경증 여드름입니다.\n",
            encoding="utf-8",
        )
        spec = importlib.util.spec_from_file_location("v41_bundle_predict", bundle / "predict.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        image = bundle / "_smoke.png"
        Image.new("RGB", (256, 256), (128, 100, 80)).save(image)
        for task in (*TASKS, "acne"):
            module.predict(task, [image])
        image.unlink()
        (bundle / "EXPORT_VERIFICATION.json").write_text(
            json.dumps(
                {"status": "passed", "scope": "synthetic inference smoke test for all five models"},
                indent=2,
            ),
            encoding="utf-8",
        )
        bundle.rename(args.output)
    print(f"Bundle created: {args.output}")


if __name__ == "__main__":
    main()
