# 모공 이진 모델 고정 전처리 비교 계획

## 목적

고정 질감 전처리(UnsharpMask 75%, Contrast ×1.4)가 모공 이진 모델 성능에 미치는 영향을 확인한다. 0427번을 제외한 새 인물 분할을 두 조건에 공통으로 적용한다. 분할이 바뀌므로 두 조건 모두 ImageNet V2에서 새로 학습해 학습 표본을 맞춘다.

## 비교 조건

| 항목 | A: 고정 전처리 | B: 고정 전처리 제거 |
|---|---|---|
| 모델 | MobileNetV3-Large, ImageNet V2에서 새 학습 | 동일 구조·초기 가중치에서 새 학습 |
| 전처리 | ROI 256×256, Unsharp radius 1 / 75% / threshold 0, Contrast ×1.4, ImageNet 정규화 | Unsharp와 Contrast 제거, ROI 256×256 및 ImageNet 정규화 유지 |
| Train 무작위 증강 | 기존 affine·색상 증강 유지 | 동일하게 유지 |
| 학습 정답 | 0–2등급 양호, 3–5등급 유의 | 동일 |
| 분할·데이터 | 사람 단위 새 seed 42 분할, 합성 데이터 제외 | 동일 manifest와 원본 데이터 사용 |

이 비교에서 “전처리 제거”는 고정 Unsharp·Contrast를 뜻한다. 모델 입력 크기 조정과 ImageNet 정규화는 모델에 필요한 입력 변환이므로 유지한다. Train 무작위 증강도 고정 조건으로 유지해 고정 질감 전처리만 비교한다.

## 학습 설정 고정

두 조건 모두 MobileNetV3-Large / ImageNet1K V2, head `960 → 1280 → Hardswish → Dropout(0.2) → 1 logit → sigmoid`, weighted BCEWithLogitsLoss, 원본 6등급 기준 제곱근 추가 추출, batch 16, 학습 seed 42, head-only 1 epoch 후 전체 미세조정, 최대 100 epoch, patience 10, AdamW + SAM(ρ=0.05), ReduceLROnPlateau(factor 0.5, patience 2)를 사용한다. A와 B의 초기화·샘플링·학습 seed를 맞춘다. 체크포인트는 각 조건의 Validation 이진 Macro-F1 최대, 동률이면 비가중 BCE 최소로 선택한다.

새 Train 등급 수는 `108 / 721 / 2,491 / 517 / 219 / 36`이다. 제곱근 추가 추출 후 epoch당 `519 / 1,341 / 2,491 / 1,135 / 739 / 300`회, 총 6,525회 노출하며 batch 16 기준 408 SAM 업데이트다. 이진 클래스 가중치는 원본 Train 기준 양호 0.6163, 유의 2.6503이다.

## 제외 반영 분할

제외 목록의 subject `0427`에 속한 포어 ROI 6개를 모두 제거한 뒤, 남은 pore ROI에 `StratifiedGroupKFold(n_splits=7, shuffle=True, random_state=42)`를 적용했다. 5개 fold는 Train, fold 1은 Validation, fold 0은 Test다. 분할은 사람/group 기준이며 기존 manifest와 캐시는 보존했다.

| 분할 | 인물 | ROI | 등급별 ROI (0–5) | 5등급 인물 |
|---|---:|---:|---|---:|
| Train | 687 | 4,092 | 108 / 721 / 2,491 / 517 / 219 / 36 | 6 |
| Validation | 139 | 827 | 24 / 145 / 497 / 105 / 44 / 12 | 2 |
| Test | 138 | 822 | 24 / 143 / 497 / 105 / 47 / 6 | 1 |
| 합계 | 964 | 5,741 | 156 / 1,009 / 3,485 / 727 / 310 / 54 | 9 |

새 Test에도 5등급은 ROI 6개·인물 1명이다. 이 표본 규모는 그대로 해석상 제한으로 보고한다.

## 비교 및 보고 지표

- Validation/Test 이진 Macro-F1, Accuracy, Macro Precision/Recall, BCE, 클래스별 Precision/Recall/F1 및 혼동행렬
- 원본 등급별 유의 Recall, 특히 4·5등급을 양호로 놓친 수와 비율
- epoch별 Train·Validation 지표와 학습 곡선
- 기준 모델 Test 예측과 비교 모델의 동일 ROI별 판정 변화

두 모델 모두 새 분할로 학습한다. 각 모델의 체크포인트는 Validation에서 고르고, 해당 체크포인트를 Test에서 한 번 평가한다. Test 결과로 학습 설정이나 체크포인트를 바꾸지 않는다. 기존 `pore-binary-20261101` 결과는 이전 분할에서 학습되어 새 Test 인물과 겹칠 수 있으므로 직접 대조 기준으로 쓰지 않는다.

## 분할 유의사항

생성된 pore 전용 manifest는 `ml/runs/pore-no-preproc-split-seed42-20261101/manifest/manifest.json`이다. 제외 목록 6개 ID와 원본 라벨을 대조했고, 새 manifest에서 0427번 ROI가 0개인지, split 간 subject/group/hash 중복이 없는지, 각 crop과 pixel cache가 유효한지 확인했다. Manifest fingerprint는 `70e095553bf9d413a7b8e4353537af006d5a796f48f51e0b58c445a678970753`이다.

## 실행 결과

2026-11-01, RTX 4070 Ti SUPER에서 두 조건을 모두 학습했다. 고정 전처리 조건은 34 epoch에서 조기 종료됐고 best epoch는 24였다. 전처리 제거 조건은 36 epoch에서 조기 종료됐고 best epoch는 26이었다. 각 epoch별 실제 Train 및 Validation 지표, 최종 Test 예측, best/last 체크포인트, Test 비교 그래프와 학습 곡선은 `ml/runs/pore-preprocessing-ablation-20261101/`에 저장했다.

| 조건 | 종료 epoch | best epoch | Train Macro-F1 | Validation Macro-F1 | Test Macro-F1 | Test 유의 Recall |
|---|---:|---:|---:|---:|---:|---:|
| Unsharp 75% + Contrast ×1.4 | 34 | 24 | 0.834 | 0.626 | 0.646 | 0.614 |
| 고정 전처리 제거 | 36 | 26 | 0.901 | 0.640 | 0.658 | 0.563 |

전처리 제거 조건은 Test Macro-F1이 0.012 높았지만, 유의 Recall은 0.051 낮았다. 4·5등급을 양호로 놓친 비율은 두 조건 모두 32.1%로 같았다. Train과 Validation 간격이 커 과적합 징후가 남아 있고, Test 5등급은 6 ROI·1명뿐이므로 결과를 새 인물에 대한 일반화 우세로 확정하지 않는다. 자세한 표와 그래프는 `ml/runs/pore-preprocessing-ablation-20261101/report.md`를 본다.
