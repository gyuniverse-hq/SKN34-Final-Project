"""Build a standalone research bundle and verify it against the existing models."""

import hashlib
import importlib.util
import json
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

import numpy as np
import torch
from PIL import Image, ImageOps

ML = Path(__file__).resolve().parents[2]
PROJECT = ML.parent
HERE = Path(__file__).resolve().parent
OLD = ML / "runs/skin-binary-bundle-20261101/bundle"
ACNE = ML / "runs/acne-v3-ldl-binary-v4-20261117/binary_model.pt"
SOURCE_LDL = ML / "runs/acne-mobilenet-comparison-20261030"
AUDIT = ML / "runs/acne04-wce-sam-seed-42/audit"
OUTPUT = ML / "runs/skin-analysis-v4-1-20261117"
BUNDLE = OUTPUT / "skin-analysis-v4.1"
ARCHIVE = OUTPUT / "skin-analysis-v4.1.zip"
COMPARISON = PROJECT / "reports/skin-analysis/acne-v3-ldl-binary-v4-20261117"


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def sha(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(8 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(str(path))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def build():
    if OUTPUT.exists():
        raise FileExistsError(f"Refusing to replace existing output: {OUTPUT}")
    old_manifest = read(OLD / "manifest.json")
    if old_manifest.get("schema") != "skin-binary-three-and-roi-type-v1":
        raise ValueError("Unsupported source bundle")
    expected_tasks = {"pore", "pigmentation", "wrinkle", "skin_type_roi"}
    if set(old_manifest["models"]) != expected_tasks:
        raise ValueError("Unexpected source bundle models")
    evidence = read(COMPARISON / "metrics.json")
    if sha(ACNE) != evidence["binary_model_sha256"]:
        raise ValueError("Acne binary model differs from evaluated export")
    for record in old_manifest["models"].values():
        path = (OLD / record["file"]).resolve(strict=True)
        if not path.is_relative_to(OLD.resolve()) or sha(path) != record["sha256"]:
            raise ValueError("Source bundle weight hash mismatch")
    BUNDLE.mkdir(parents=True)
    shutil.copytree(OLD / "weights", BUNDLE / "weights", dirs_exist_ok=True)
    shutil.copytree(OLD / "reports", BUNDLE / "reports", dirs_exist_ok=True)
    for name in ("requirements.txt", "training-setup.json"):
        shutil.copy2(OLD / name, BUNDLE / name)
    shutil.copy2(OLD / "MODEL_SPEC.md", BUNDLE / "V4_BASELINE_MODEL_SPEC.md")
    shutil.copy2(OLD / "INTEGRATED_EVALUATION.md", BUNDLE / "V4_BASELINE_EVALUATION.md")
    shutil.copy2(HERE / "predict.py", BUNDLE / "predict.py")
    shutil.copy2(ACNE, BUNDLE / "weights/acne.pt")
    (BUNDLE / "reports/acne").mkdir()
    shutil.copy2(COMPARISON / "report.md", BUNDLE / "reports/acne/report.md")
    shutil.copy2(COMPARISON / "metrics.json", BUNDLE / "reports/acne/metrics.json")
    manifest = dict(old_manifest)
    manifest["schema"] = "skin-binary-three-roi-type-and-acne-v1"
    manifest["bundle_version"] = "4.1"
    manifest["models"] = dict(old_manifest["models"])
    manifest["models"]["acne"] = {
        "file": "weights/acne.pt",
        "sha256": sha(BUNDLE / "weights/acne.pt"),
        "source_sha256": evidence["v3_model_sha256"],
        "architecture": "MobileNetV3-Large LDL grade and count heads; TorchScript",
        "outputs": 1,
        "classes": ["양호", "주의"],
        "threshold": 0.5,
        "score_type": "uncalibrated_ldl_aggregated_score",
        "score_definition": "1 - normalized combined grade probability for grade 0",
        "original_grade_mapping": [0, 1, 1, 1],
        "input": "full RGB image; EXIF transpose; bilinear 256x256 then 224x224",
        "normalization_mean": [0.45815152, 0.361242, 0.29348266],
        "normalization_std": [0.2814769, 0.226306, 0.20132513],
        "selected_fold": 0,
        "research_status": "experimental_unvalidated; ACNE04 grade 0 is mild acne, no normal class",
        "license": (
            "ACNE04 source states academic use; deployment and redistribution rights unverified"
        ),
    }
    write(BUNDLE / "manifest.json", manifest)
    (BUNDLE / "MODEL_SPEC.md").write_text(
        "# 피부 분석 연구 번들 v4.1\n\n"
        "기존 skin-analysis-v4의 모공·주름·색소침착·피부타입 모델에 "
        "MobileNetV3-Large LDL 여드름 모델을 추가했다.\n\n"
        "## 입력과 출력\n\n"
        "| task | 입력 | 출력 |\n|---|---|---|\n"
        "| pore | 256×256 볼 ROI | 주의 점수·0.5 판정 |\n"
        "| pigmentation | 256×256 이마 또는 볼 ROI | 주의 점수·0.5 판정 |\n"
        "| wrinkle | 256×256 이마·미간·눈가 ROI | 주의 점수·0.5 판정 |\n"
        "| skin_type_roi | 256×256 ROI 하나 이상 | 세 유형 점수 평균 |\n"
        "| acne | 전체 이미지 1장 | 1~3등급 주의 점수·0.5 판정 |\n\n"
        "기존 4개 task의 전처리는 `V4_BASELINE_MODEL_SPEC.md`를 따른다. "
        "`training-setup.json`은 기존 4개 모델의 학습 설정을 기록한다. "
        "여드름 입력은 EXIF 방향 보정·RGB 변환 → bilinear 256×256 → bilinear 224×224 → "
        "mean [0.45815152, 0.361242, 0.29348266], std [0.2814769, 0.226306, 0.20132513] 정규화다. "
        "ROI 전용 Unsharp·대비 보정은 적용하지 않는다.\n\n"
        "여드름 점수는 등급 head와 병변 수 head에서 만든 등급 분포의 평균을 정규화한 뒤 "
        "`1 - P(0등급)`으로 계산한다. 모델의 0~1 출력을 다시 sigmoid에 통과시키지 않는다. "
        "0.5 미만은 양호, 이상은 주의다. 점수는 보정된 임상 확률이 아니다.\n\n"
        "ACNE04 원본 0등급은 경증 여드름이며 정상 피부는 학습·평가에 포함되지 않았다. "
        "여드름 비교는 측면 이미지의 fold 0에서 수행했으며 정면 셀피·실기기 검증은 하지 않았다. "
        "ACNE04의 상용·모델 재배포 권리는 확인되지 않았으므로 이 패키지는 연구용이다.\n\n"
        "## 실행\n\n```powershell\n"
        "python predict.py --task acne --image full_face.jpg\n"
        "python predict.py --task pore --image cheek_roi.jpg\n```\n\n"
        "이 번들은 Python·PyTorch 기반이다. 모바일 앱용 모델 변환·연결은 포함하지 않는다. "
        "평가는 `V4_BASELINE_EVALUATION.md`, `reports/acne/report.md`, "
        "`EXPORT_VERIFICATION.json`을 참조한다.\n",
        encoding="utf-8",
    )
    # The copied report is now in the bundle; point its links to local files only.
    acne_report = BUNDLE / "reports/acne/report.md"
    content = acne_report.read_text(encoding="utf-8")
    content = content.split("[V3 원래 학습 보고]")[0].rstrip() + "\n"
    acne_report.write_text(content, encoding="utf-8")
    return old_manifest, evidence


def verify(old_manifest, evidence):
    old_predictor = load_module("v4_original_predictor", OLD / "predict.py")
    new_predictor = load_module("v41_predictor", BUNDLE / "predict.py")
    reference_module = load_module("v3_acne_ldl_reference", ML / "experiments/acne-mobilenet-ldl-20261030/ldl_model.py")
    source = torch.load(
        SOURCE_LDL / "severity/fold-0/inference.pt", map_location="cpu", weights_only=True
    )
    reference = reference_module.LDLModel(pretrained=False).eval()
    reference.load_state_dict(source["model_state"], strict=True)
    torch.set_num_threads(4)
    results = {}
    with tempfile.TemporaryDirectory(prefix="v41-export-verification-") as folder:
        path = Path(folder) / "generated-roi.png"
        Image.new("RGB", (256, 256), (139, 104, 86)).save(path)
        for task, old_record in old_manifest["models"].items():
            old = old_predictor.predict(task, [path])
            new = new_predictor.predict(task, [path])
            for key in ("task", "label", "label_name", "score_type", "roi_count", "classes"):
                if old.get(key) != new.get(key):
                    raise ValueError(f"Changed original prediction: {task}/{key}")
            values = "scores" if task == "skin_type_roi" else "probability_caution"
            if not np.allclose(old[values], new[values], rtol=0, atol=1e-6):
                raise ValueError(f"Changed original scores: {task}")
            if sha(BUNDLE / old_record["file"]) != old_record["sha256"]:
                raise ValueError(f"Weight changed: {task}")
            results[task] = {"weights_identical": True, "standalone_prediction_matches": True}

    audit = read(AUDIT / "manifest.json")
    if sha(AUDIT / "pixels.npy") != audit["cache"]["sha256"]:
        raise ValueError("Acne pixel cache hash mismatch")
    if audit["fingerprint"] != evidence["test_manifest_fingerprint"]:
        raise ValueError("Acne dataset differs from comparison")
    cache = np.load(AUDIT / "pixels.npy", mmap_mode="r", allow_pickle=False)
    test_ids = set(audit["folds"][0]["test"])
    rows = [row for row in audit["records"] if row["id"] in test_ids]
    chosen = [row for grade in range(4) for row in [r for r in rows if r["grade"] == grade][:3]]
    if len(chosen) != 12:
        raise ValueError("Expected three samples per original grade")
    images_root = Path(audit["root"]) / "JPEGImages"
    max_error = 0.0
    for row in chosen:
        image_path = images_root / row["id"]
        with Image.open(image_path) as image:
            resized = (
                ImageOps.exif_transpose(image)
                .convert("RGB")
                .resize((256, 256), Image.Resampling.BILINEAR)
            )
            if not np.array_equal(np.asarray(resized), cache[row["cache_index"]]):
                raise ValueError("Acne first resize differs from evaluation cache")
        tensor = new_predictor.prepare_acne(image_path)
        with torch.inference_mode():
            grade, _, grouped = reference(tensor.unsqueeze(0))
            distribution = (grade + grouped) * 0.5
            reference_score = float(1 - distribution[0, 0] / distribution[0].sum())
        result = new_predictor.predict("acne", [image_path])
        error = abs(result["probability_caution"] - reference_score)
        max_error = max(max_error, error)
        if error > 1e-6 or result["label"] != int(reference_score >= 0.5):
            raise ValueError("Acne prediction differs from original LDL score")
    results["acne"] = {
        "source_samples": len(chosen),
        "per_grade": 3,
        "max_absolute_error": max_error,
        "threshold": 0.5,
        "source_export_sha256": sha(ACNE),
    }
    result = {
        "status": "passed",
        "models": results,
        "scope": (
            "Original four tasks: synthetic input; acne: 12 previously used test images; "
            "no model selection"
        ),
    }
    write(BUNDLE / "EXPORT_VERIFICATION.json", result)
    return result


def main():
    old_manifest, evidence = build()
    verified = verify(old_manifest, evidence)
    with zipfile.ZipFile(
        ARCHIVE, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=4
    ) as archive:
        for path in sorted(BUNDLE.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                archive.write(path, Path(BUNDLE.name) / path.relative_to(BUNDLE))
    print(
        json.dumps(
            {"archive": str(ARCHIVE), "sha256": sha(ARCHIVE), "verification": verified},
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
