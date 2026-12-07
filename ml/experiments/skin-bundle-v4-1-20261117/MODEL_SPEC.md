# 피부 분석 연구 번들 v4.1

기존 skin-analysis-v4의 모공·주름·색소침착·피부타입 모델에 MobileNetV3-Large LDL 여드름 모델을 추가했다.

## 입력과 출력

| task | 입력 | 출력 |
|---|---|---|
| pore | 256×256 볼 ROI | 주의 점수·0.5 판정 |
| pigmentation | 256×256 이마 또는 볼 ROI | 주의 점수·0.5 판정 |
| wrinkle | 256×256 이마·미간·눈가 ROI | 주의 점수·0.5 판정 |
| skin_type_roi | 256×256 ROI 하나 이상 | 세 유형 점수 평균 |
| acne | 전체 이미지 1장 | 1~3등급 주의 점수·0.5 판정 |

기존 4개 task의 전처리는 `V4_BASELINE_MODEL_SPEC.md`를 따른다. `training-setup.json`은 기존 4개 모델의 학습 설정을 기록한다. 여드름 입력은 EXIF 방향 보정·RGB 변환 → bilinear 256×256 → bilinear 224×224 → mean [0.45815152, 0.361242, 0.29348266], std [0.2814769, 0.226306, 0.20132513] 정규화다. ROI 전용 Unsharp·대비 보정은 적용하지 않는다.

여드름 점수는 등급 head와 병변 수 head에서 만든 등급 분포의 평균을 정규화한 뒤 `1 - P(0등급)`으로 계산한다. 모델의 0~1 출력을 다시 sigmoid에 통과시키지 않는다. 0.5 미만은 양호, 이상은 주의다. 점수는 보정된 임상 확률이 아니다.

ACNE04 원본 0등급은 경증 여드름이며 정상 피부는 학습·평가에 포함되지 않았다. 여드름 비교는 측면 이미지의 fold 0에서 수행했으며 정면 셀피·실기기 검증은 하지 않았다. ACNE04의 상용·모델 재배포 권리는 확인되지 않았으므로 이 패키지는 연구용이다.

## 실행

```powershell
python predict.py --task acne --image full_face.jpg
python predict.py --task pore --image cheek_roi.jpg
```

이 번들은 Python·PyTorch 기반이다. 모바일 앱용 모델 변환·연결은 포함하지 않는다. 평가는 `V4_BASELINE_EVALUATION.md`, `reports/acne/report.md`, `EXPORT_VERIFICATION.json`을 참조한다.
