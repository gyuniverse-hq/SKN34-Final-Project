# 여드름 MobileNetV3-Large 실험 세팅

상태: 2026-10-30. 이진 MobileNet 및 patience 12 심각도 LDL MobileNet 5-fold 학습 완료. 결과 보고서·그래프 생성 및 연구용 모델 번들 반영 완료. 기존 원본 실험 결과는 보존한다.

## 이진 분류: 현재 피부 분석 모델 기준

| 항목 | 설정안 |
|---|---|
| 데이터 | AI-Hub 합성 정상·여드름 정면 데이터. 이미지 1,800개 및 정답 JSON 감사 완료. |
| 데이터 분할 | 새로 생성한 그룹 분할 seed 42: Train 1,117 / Validation 243 / Test 238. 공식 Validation 200개 별도 보관, 2개 격리. 정확한 인물 독립성은 미확인. |
| 모델 | MobileNetV3-Large ImageNet1K V2, `960 → 1280 → Hardswish → Dropout 0.2 → 1`, sigmoid. |
| 입력 | 원본 전체 이미지 EXIF 보정 → RGB 256×256 bilinear → 언샤프 75%, radius 1, threshold 0 → 대비 1.4 → ImageNet 정규화. Train만 약한 affine·색상 증강. 기존 이진 ResNet에는 언샤프·대비가 없으므로 백본 외에도 전처리가 달라진다. |
| 추출 / 손실 | Train 전체 사용 + 클래스별 제곱근 추가 추출, 원본 빈도 α=0.5 가중 BCE. 거의 균등한 데이터이므로 실제 추가량·가중치는 데이터에서 계산해 기록. |
| 학습 예산 | Batch 16, 최대 100 epoch, early stopping patience 10, head-only 1 epoch 후 전체 미세 조정. |
| 최적화 | AdamW + SAM ρ=0.05, weight decay 0.0001, head LR 0.001 이후 0.0001 / backbone 0.00001. |
| 스케줄러·선택 | ReduceLROnPlateau, validation Macro-F1, factor 0.5, patience 2; 최고 Macro-F1, 동률 시 validation BCE 최소. 분류 threshold 0.5 사용. |
| 평가 | accuracy, macro-F1, 정상·여드름 precision/recall, AUROC, 혼동행렬. Test는 최적 checkpoint 선택 후 평가. |

기존 이진 ResNet은 물리 batch 16·유효 32, 고정 20 epoch, 부분 fine-tuning, AdamW+Cosine, 합성 데이터만 사용했다. 이번 요청으로 현재 기준으로 바꾸므로 결과 차이는 백본 외에 **학습 방식과 전처리 변경**도 포함한다. 기존 분할 manifest는 없고 새로 만들었으므로 원래 ResNet과 같은 표본 분할인지 확인할 수 없다. 공정한 직접 비교가 필요하면 같은 새 분할과 조건으로 ResNet을 다시 학습해야 한다.

## 심각도: 기존 LDL + SGD 방식 유지

| 항목 | 설정안 |
|---|---|
| 데이터 | ACNE04 실제 사진 1,411장, 기존 그룹 단위 5-fold 유지. 인물 독립성 미확인, 측면 위주. |
| 모델 | MobileNetV3-Large ImageNet V2, 공통 feature 960 → 등급 4 / 병변 count 65의 독립 head. Dropout 없음. 기존 ResNet LDL의 2-head를 MobileNet에 맞춤. |
| 라벨 | 0 경증, 1 중등도, 2 중증, 3 매우 중증. 정상 클래스 없음. 각 fold 병변 count 사용. |
| 입력 | 기존 LDL과 동일: 256 resize → Train 224 random crop, 수평 반전, ±20° 회전; 기존 공식 평균·표준편차 사용. Test는 기존 평가 전처리. |
| 손실 | Gaussian LDL σ=3, λ=0.6, 등급 4·count 65 bin 및 일관성 항; 원 코드 KL 스케일과 ε=1e-4 재현. |
| 학습 | 5-fold 각각 최대 120 epoch, batch 32, 조기 종료 patience 12, FP32. 기존처럼 BN affine·통계 고정. 기존 120 epoch 예산의 10% patience를 적용한다. |
| 최적화 | SGD lr 0.001, momentum 0.9, weight decay 0.0005. 30·60·90 epoch마다 LR ×0.5. |
| 선택·평가 | Validation Macro-F1 → MAE 최소 → 이른 epoch. 같은 fold별 Test 및 5-fold 평균±표준편차. 배포 후보 fold 0 사전 지정. |

기존 ResNet 실험에서 LDL+SGD는 5-fold Test Macro-F1 **76.41% ± 3.97%p**, WCE+AdamW+SAM은 **75.80% ± 3.70%p**였다. Fold 0은 각각 80.37%, 72.76%. 두 방식은 손실 외에도 초기 가중치·BN·학습률 등이 달라 LDL만의 효과로 볼 수 없다. 이번에는 LDL 레시피를 유지하되 백본·가중치를 변경한다.

## 완료 상태

- 이진 데이터 감사 완료: `binary-audit/manifest.json`, `binary-audit/report.json`. 이전 ResNet 체크포인트의 데이터 fingerprint와 새 manifest는 다르므로 같은 분할인지 확정할 수 없다.
- 이진 MobileNet 학습 완료, `binary/seed-42/`; 보고서 성능 및 제약사항 기록.
- LDL용 MobileNet 4등급·65 count head: `ldl_model.py`; patience 12 기준 5-fold 모두 완료, `severity/fold-0..4/`.
- 과거 심각도 WCE 소스는 Git 기록에서 별도 `recovered/`에 복원했지만 이번에 선택한 LDL 학습에는 그대로 쓰지 않는다. 원 LDL 비교 실험의 코드·변환도 복원하고 MobileNet 두 head와 결합해 재현성 점검이 필요하다.
- 보고서 및 그래프: `report/acne-mobilenet-training-report.md`, `report/figures/`. 결과 가중치와 모델 설명은 `ml/runs/skin-type-mobilenet-20261030/bundle/`에 반영했다.
