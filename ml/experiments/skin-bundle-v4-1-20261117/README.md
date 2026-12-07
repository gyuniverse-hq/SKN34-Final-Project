# skin-analysis-v4.1 재학습

원본 데이터와 학습 환경을 준비해 모공·주름·색소침착·피부타입 ROI 및 여드름 모델을 다시 학습하고, 다섯 가중치로 v4.1 형식의 Python 추론 번들을 생성한다. 재학습 가중치와 평가지표는 기존 v4.1과 다를 수 있다.

## 사전 준비

- Python 3.12, `ml/pyproject.toml`에 명시된 PyTorch CUDA 환경 및 ImageNet 사전학습 가중치.
- 피부 데이터 원본 `TS.zip`, `VS.zip`, `TL.zip`, `VL.zip`: `smartphone-root` 아래 원본 디렉터리 계층 유지. 개인정보가 담긴 데이터와 캐시는 Git에 넣지 않는다.
- 피부 메타데이터 CSV: `subject_no`, `얼굴피부타입` 컬럼이 필요하다.
- ACNE04: `JPEGImages` 디렉터리와 `NNEW_trainval_0.txt`~`4.txt`, `NNEW_test_0.txt`~`4.txt`를 포함한 `acne-root`.
- 학습은 CUDA GPU가 있으면 사용하고 없으면 CPU를 사용한다. 필요하면 `--device cpu` 또는 `--device cuda:1`로 지정한다. CPU 학습은 많은 시간이 걸린다.

명령은 저장소 루트의 PowerShell에서 실행한다. 실행 결과는 `ml/runs/`에 생기며, 기존 결과는 덮어쓰지 않는다. 새 실험은 깨끗한 `ml/runs/`에서 수행한다.

```powershell
$py = 'ml/.venv/Scripts/python.exe'
$env:PYTHONPATH = 'ml/src;.'
$base = 'ml/experiments/skin-bundle-v4-1-20261117'
& $py "$base/configure.py" --smartphone-root '<스마트폰 원본 디렉터리>' --acne-root '<ACNE04 디렉터리>'
& $py -m skin_analysis.smartphone.prepare --config ml/runs/v41-local-config/smartphone.toml
& $py -m skin_analysis.smartphone.cache --config ml/runs/v41-local-config/smartphone.toml
& $py "$base/prepare_inputs.py" --source-manifest ml/runs/pore-unsharp75-contrast40-20261028/manifest/manifest.json --metadata '<메타데이터 CSV>'
& $py ml/experiments/pore-preprocessing-ablation-20261101/prepare_split.py
& $py ml/experiments/pore-preprocessing-ablation-20261101/train_pair.py setup
& $py ml/experiments/pore-preprocessing-ablation-20261101/train_pair.py train
& $py ml/experiments/skin-binary-bundle-20261101/experiment.py setup
& $py ml/experiments/skin-binary-bundle-20261101/experiment.py train --task all
& $py ml/experiments/skin-binary-bundle-20261101/experiment.py evaluate --task all
& $py ml/experiments/selected-models-20261030/skin-type-roi-mobilenet-20261030/prepare.py
& $py ml/experiments/selected-models-20261030/skin-type-roi-mobilenet-20261030/train.py train --model mobilenet_v3_large --sampling sqrt_extra
& $py -m skin_analysis.acne04.audit --config ml/runs/v41-local-config/acne.toml
& $py ml/experiments/acne-mobilenet-ldl-20261030/train_experiments.py --stage severity
& $py ml/experiments/acne-mobilenet-ldl-20261030/export_binary.py ml/runs/acne-mobilenet-comparison-20261030/severity/fold-0/inference.pt ml/runs/acne-v3-ldl-binary-v4-20261117/binary_model.pt
```

각 명령의 종료 상태를 확인한 뒤 다음 명령을 실행한다. 모공 비교 스크립트는 두 전처리 조건을 학습하며 `fixed-texture`가 v4.1 조건이다. 여드름은 5-fold를 학습하고 원래 사전 선택한 fold 0을 사용한다. 피부타입은 이진 세 모델과 원래 인물 분할이 다르다.

## 새 가중치로 번들 생성

```powershell
& $py "$base/rebuild_bundle.py" `
  --pore ml/runs/pore-preprocessing-ablation-20261101/fixed-texture/best.pt `
  --wrinkle ml/runs/skin-binary-bundle-20261101/wrinkle/best.pt `
  --pigmentation ml/runs/skin-binary-bundle-20261101/pigmentation/best.pt `
  --skin-type-roi ml/runs/skin-type-roi-mobilenet-20261030/results/mobilenet_v3_large/sqrt_extra/best.pt `
  --acne ml/runs/acne-v3-ldl-binary-v4-20261117/binary_model.pt `
  --output ml/runs/skin-analysis-v4.1-retrained
```

생성기는 각 체크포인트의 모델 구조와 합성 입력에 대한 다섯 추론을 확인하고 가중치 해시를 기록한다. 이 확인은 데이터셋 성능 평가를 대체하지 않는다. 출력에는 기존 v4.1의 시험 성적을 붙이지 않는다. `build.py`는 기존 가중치를 검증하는 역사적 실행기이며 새 가중치에는 위 `rebuild_bundle.py`를 사용한다.

여드름 점수는 `1 - P(0)`이다. ACNE04 0등급은 경증 여드름이며 정상 피부를 의미하지 않는다. 모델 사양은 `MODEL_SPEC.md`, 원래 설정은 `training-setup.json`을 참조한다.
