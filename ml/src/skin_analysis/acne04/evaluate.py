"""Evaluate frozen fold checkpoints once and publish aggregate research results."""

import argparse
import json
import statistics
from pathlib import Path

import matplotlib
import numpy as np
import torch
from server.nia.metrics import classification

from ..runtime import select_cuda
from ..smartphone.train import GradeModel, make_loader, predict
from .common import (
    DEFAULT_CONFIG,
    LABELS,
    digest,
    file_hash,
    load_config,
    load_manifest,
    training_source_hash,
    write_json,
)
from .data import Acne04Dataset, prepare_image
from .predict import load_model, predict_image
from .train import verify_originals

matplotlib.use("Agg")
from matplotlib import pyplot as plt  # noqa: E402


def figures(output, results):
    target = output / "figures"
    target.mkdir(exist_ok=True)
    figure, axes = plt.subplots(2, 3, figsize=(15, 8), constrained_layout=True)
    for ax, result in zip(axes.flat, results, strict=False):
        history = json.loads(
            (output / f"fold-{result['fold']}/history.json").read_text(encoding="utf-8")
        )
        epochs = [r["epoch"] for r in history]
        ax.plot(epochs, [r["train_macro_f1"] for r in history], label="Train")
        ax.plot(epochs, [r["valid_macro_f1"] for r in history], label="Validation")
        ax.axvline(result["selected_epoch"], color="grey", linestyle=":")
        ax.set(title=f"Fold {result['fold']}", xlabel="Epoch", ylabel="Macro-F1", ylim=(0, 1))
        ax.legend()
    axes.flat[-1].axis("off")
    figure.savefig(target / "learning-curves.png", dpi=150)
    plt.close(figure)
    figure, axes = plt.subplots(2, 3, figsize=(15, 9), constrained_layout=True)
    for ax, result in zip(axes.flat, results, strict=False):
        matrix = np.array(result["test"]["confusion"])
        ax.imshow(matrix, cmap="Blues")
        for (row, column), value in np.ndenumerate(matrix):
            ax.text(column, row, str(value), ha="center", va="center")
        ax.set(
            title=f"Fold {result['fold']}",
            xlabel="Predicted grade",
            ylabel="True grade",
            xticks=range(4),
            yticks=range(4),
        )
    axes.flat[-1].axis("off")
    figure.savefig(target / "confusion-matrices.png", dpi=150)
    plt.close(figure)


def markdown_report(report):
    audit, results = report["audit"], report["folds"]
    lines = [
        "# ACNE04 여드름 4등급 전이학습 결과",
        "",
        "ImageNet V2 ResNet-50에서 ACNE04로 학습한 독립적인 4등급 연구 모델이다.",
        "**0=경증, 1=중등도, 2=중증, 3=매우 중증**이며 정상 피부 클래스는 없다.",
        "",
        "## 데이터와 평가 설계",
        "",
        f"- 원본 {audit['original_images']:,}장 → 사용 {audit['eligible_images']:,}장, "
        f"제외 {audit['excluded_images']:,}장.",
        f"- 제외 사유: {json.dumps(audit['exclusion_reasons'], ensure_ascii=False)}.",
        "- TXT 등급을 사용한다. 파일명 등급과 병변 개수는 학습 목표로 사용하지 않는다.",
        "- 동일 콘텐츠의 상충 라벨을 격리하고 동일 라벨 중복을 제거했다.",
        "- pHash 거리 6 이하 그룹을 같은 분할에 유지했다. 인물 ID는 검증되지 않았다.",
        "- 새 그룹 5-fold의 평가 비율은 약 20%, 나머지의 train:valid는 5:1이다.",
        "- 원 논문의 파일별 분할을 재현한 결과와 직접 동일한 벤치마크 점수로 비교하지 않는다.",
        "- 각 fold의 test는 checkpoint 선택 후 평가에만 사용했다.",
        "",
        "| Fold | Train | Valid | Test | 선택 epoch | Test Accuracy | Test Macro-F1 | MAE |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for result, counts in zip(results, audit["distributions"], strict=True):
        metric = result["test"]
        lines.append(
            f"| {result['fold']} | {counts['train']['n']} | {counts['valid']['n']} | "
            f"{counts['test']['n']} | {result['selected_epoch']} | "
            f"{metric['accuracy']:.2%} | {metric['macro_f1']:.2%} | {metric['mae']:.4f} |"
        )
    lines += [
        "",
        "## 학습과 결과",
        "",
        "- 제곱근 WCE(α=0.5, 학습 빈도 정규화, 상한4), AdamW, SAM ρ=0.05.",
        "- 256px 전체 이미지, ImageNet 정규화, 기존 NIA 약한 증강.",
        "- batch 16, seed 42, head 2 epoch + 전체 미세조정 18 epoch.",
        "- 학습률: head 0.001 → 0.0001, backbone 0.00001; weight decay 0.0001.",
        "- 검증 Macro-F1 최대 → MAE 최소 → 이른 epoch 순으로 선택.",
        "",
        "| 지표 | 5-fold 평균 | 표본 표준편차 |",
        "|---|---:|---:|",
    ]
    for name, summary in report["aggregate"].items():
        if name == "mae":
            lines.append(f"| {name} (등급) | {summary['mean']:.4f} | {summary['std']:.4f} |")
        else:
            lines.append(f"| {name} | {summary['mean']:.2%} | {summary['std']:.2%} |")
    lines += [
        "",
        "### 등급별 평가",
        "",
        "| 등급 | 의미 | Precision 평균 | Recall 평균 | F1 평균 | 전체 평가 표본 |",
        "|---|---|---:|---:|---:|---:|",
    ]
    for grade, name in enumerate(LABELS):
        rows = [r["test"]["per_grade"][grade] for r in results]
        values = [statistics.mean(r[k] for r in rows) for k in ("precision", "recall", "f1")]
        lines.append(
            f"| {grade} | {name} | {values[0]:.2%} | {values[1]:.2%} | "
            f"{values[2]:.2%} | {sum(r['support'] for r in rows)} |"
        )
    selected = report["selected_model"]
    relative = Path(selected["path"]).relative_to(Path(__file__).resolve().parents[4])
    figures_path = "../../" + relative.parent.parent.as_posix() + "/figures"
    lines += [
        "",
        f"![학습·검증 Macro-F1 곡선]({figures_path}/learning-curves.png)",
        "",
        f"![Fold별 혼동행렬]({figures_path}/confusion-matrices.png)",
        "",
        "### 학습 집합에서 계산한 WCE 가중치",
        "",
        "| Fold | 등급 0 | 등급 1 | 등급 2 | 등급 3 |",
        "|---|---:|---:|---:|---:|",
    ]
    for result in results:
        values = " | ".join(f"{value:.4f}" for value in result["training_weights"])
        lines.append(f"| {result['fold']} | {values} |")
    lines += [
        "",
        "## 제공 모델과 사용",
        "",
        "- 제공 fold는 평가 전 고정한 **fold 0**이다. Test 최고점으로 고르지 않았다.",
        f"- 가중치: {relative.as_posix()}",
        f"- SHA-256: {selected['sha256']}",
        "- 내보낸 가중치와 선택 checkpoint의 텐서 동일성을 확인했다.",
        "- 평가·추론은 IEEE FP32를 사용하며 CUDA 행렬·합성곱의 TF32를 비활성화했다.",
        "- CPU/CUDA 재로딩 추론의 최대 확률 차이: "
        f"{max(r['cpu_cuda_max_probability_difference'] for r in results):.2e}.",
        "- 출력: grade(0~3), label, 등급 순서의 probabilities 네 개.",
        "- softmax는 보정된 임상 확률이 아니다.",
        "- 실제 정상 피부의 여드름 유무 판별과 기존 유무 모델 연결은 별도 검증 대상이다.",
        "- 약 70도 측면의 ACNE04 사진으로 학습했으며 정면 셀피 일반화는 미검증이다.",
        "- 5-fold 편차는 seed 42의 분할 간 차이이며 학습 seed 변동을 포함하지 않는다.",
        "- 2등급(중증)의 평균 Recall은 "
        f"{statistics.mean(r['test']['per_grade'][2]['recall'] for r in results):.2%}로, "
        "해당 등급의 구별 성능을 보완할 필요가 있다.",
        "- 원본 이미지·가중치·개별 예측은 Git에서 제외하고 로컬 실행 폴더에 저장한다.",
        "",
        "실행 명령(저장소 루트):",
        "",
        chr(96) * 3 + "powershell",
        "uv run --project ml --locked python -m skin_analysis.acne04.audit",
        "uv run --project ml --locked python -m skin_analysis.acne04.train --fold all",
        "uv run --project ml --locked python -m skin_analysis.acne04.evaluate",
        "uv run --project ml --locked python -m skin_analysis.acne04.predict "
        "--checkpoint ml/runs/acne04-wce-sam-seed-42/fold-0/inference.pt "
        '--image "<local-image.jpg>"',
        chr(96) * 3,
        "",
        "기존 실행을 덮어쓰지 않는다. 중단된 fold는 같은 설정에서 "
        "--fold N --resume <동일 fold의 last.pt>로 재개한다.",
        "",
        "## 출처",
        "",
        f"- [ACNE04 공식 코드·데이터]({audit['source']})",
        f"- [ICCV 2019 원 논문]({audit['paper']})",
        "- [PyTorch TF32·IEEE FP32 설정](https://docs.pytorch.org/docs/2.14/notes/cuda.html)",
        "- 공식 저장소는 학술용 무료 사용 조건을 명시한다.",
        "",
    ]
    return "\n".join(lines)


def evaluate(config):
    torch.set_num_threads(4)
    output = Path(config["train"]["output"])
    if (output / "report.json").exists():
        raise FileExistsError("Final evaluation is immutable")
    manifest = load_manifest(config)
    verify_originals(manifest)
    signature = digest(
        {
            "config": config,
            "manifest": manifest["fingerprint"],
            "source": training_source_hash(),
        }
    )
    device = select_cuda(config["train"]["device_uuid"])
    results = []
    for fold in range(5):
        folder = output / f"fold-{fold}"
        summary = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
        path = folder / "inference.pt"
        if summary["sha256"] != file_hash(path) or summary["signature"] != signature:
            raise ValueError("Checkpoint changed or training inputs differ")
        model, bundle = load_model(path, device)
        if bundle["signature"] != signature or bundle["fold"] != fold:
            raise ValueError("Checkpoint fold/signature mismatch")
        data = Acne04Dataset(manifest, config["data"]["output"], fold, "test")
        wrapped = GradeModel(4)
        wrapped.network = model
        truth, predicted, probabilities, loss = predict(
            wrapped, make_loader(data, config["train"]), device
        )
        if not np.isfinite(probabilities).all():
            raise ValueError("Non-finite held-out probabilities")
        metric = classification(truth, predicted, 4)
        raw = (Path(manifest["root"]) / "JPEGImages" / data.records[0]["id"]).read_bytes()
        torch.testing.assert_close(prepare_image(raw), data[0][0], rtol=0, atol=0)
        cpu_model, _ = load_model(path)
        best = torch.load(folder / "best.pt", map_location="cpu", weights_only=True)
        for key, value in cpu_model.state_dict().items():
            if not torch.equal(value, best["model_state"][key]):
                raise ValueError("Exported weights differ from selected checkpoint")
        cpu_scores = predict_image(cpu_model, raw)["probabilities"]
        gpu_scores = predict_image(model, raw, device)["probabilities"]
        torch.testing.assert_close(
            torch.tensor(cpu_scores), torch.tensor(gpu_scores), rtol=1e-4, atol=1e-5
        )
        write_json(
            folder / "test-predictions.json",
            [
                {"id": row["id"], "truth": actual, "grade": prediction, "probabilities": scores}
                for row, actual, prediction, scores in zip(
                    data.records, truth, predicted, probabilities, strict=True
                )
            ],
        )
        result = {
            "fold": fold,
            "selected_epoch": bundle["epoch"] + 1,
            "test": metric,
            "test_loss": loss,
            "checkpoint_sha256": file_hash(path),
            "training_weights": bundle["loss_spec"]["weights"],
            "cpu_cuda_max_probability_difference": max(
                abs(a - b) for a, b in zip(cpu_scores, gpu_scores, strict=True)
            ),
        }
        results.append(result)
        print(json.dumps(result), flush=True)
        del wrapped, model, cpu_model, best
        torch.cuda.empty_cache()
    aggregate = {
        key: {
            "mean": statistics.mean(r["test"][key] for r in results),
            "std": statistics.stdev(r["test"][key] for r in results),
        }
        for key in ("accuracy", "macro_precision", "macro_recall", "macro_f1", "mae", "within_one")
    }
    selected = output / "fold-0/inference.pt"
    report = {
        "schema": "acne04-evaluation-v1",
        "manifest_fingerprint": manifest["fingerprint"],
        "signature": signature,
        "audit": manifest["report"],
        "folds": results,
        "aggregate": aggregate,
        "inference_precision": "ieee_float32_matmul_and_convolution_tf32_disabled",
        "selected_model": {
            "fold": 0,
            "path": str(selected),
            "sha256": file_hash(selected),
            "rule": "fold 0 preregistered before test evaluation",
        },
    }
    figures(output, results)
    markdown = markdown_report(report)
    repository = Path(__file__).resolve().parents[4]
    figure_prefix = "../../" + output.relative_to(repository).as_posix() + "/figures/"
    (output / "report.md").write_text(markdown.replace(figure_prefix, "figures/"), encoding="utf-8")
    (Path(__file__).resolve().parents[4] / "reports/skin-analysis/acne04-training.md").write_text(
        markdown, encoding="utf-8"
    )
    write_json(output / "report.json", report)
    print(
        json.dumps({"aggregate": aggregate, "selected_model": report["selected_model"]}), flush=True
    )
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    args = parser.parse_args()
    evaluate(load_config(args.config))


if __name__ == "__main__":
    main()
