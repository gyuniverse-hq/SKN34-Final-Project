# skin-analysis-v4.1 학습 기록과 재실행

v4.1은 모공·주름·색소침착 이진 모델, 피부타입 ROI 모델, 여드름 LDL fold 0으로 구성된다. 각각의 원래 설정은 `training-setup.json`과 `MODEL_SPEC.md`를 참조한다. 데이터, 전처리 캐시, 학습 체크포인트와 가중치는 이 저장소에 포함하지 않는다.

## 환경과 데이터

`ml/pyproject.toml`에 정의한 Python 3.12 및 의존성을 사용한다. 원래 실험은 Windows, CUDA와 RTX 4070 Ti SUPER에서 수행했다. 일부 기존 실행기는 GPU UUID와 GPU 모델을 고정하므로 다른 장비에서는 해당 제한을 조정해야 한다. 전체 학습은 시간이 오래 걸리며 재학습 결과가 원래 가중치와 바이트 단위로 같다고 보장하지 않는다.

스마트폰 피부 이미지·라벨과 ACNE04 이미지·목록 파일은 별도로 준비한다. 중간 manifest는 절대 경로와 지문을 포함하므로 새 환경의 데이터에 맞게 준비하고, 기존 캐시를 사용할 때는 기록된 지문을 확인한다. 학습과 평가를 위해 원본 데이터 접근 권한이 필요하다.

## 모공·색소침착·주름

1. `ml/experiments/pore-preprocessing-ablation-20261101/prepare_split.py`는 기존 모공 원본 manifest와 픽셀 캐시를 읽어 0427번의 모공 ROI를 제외하고 인물 단위 분할을 만든다. 분할 기준과 입력 경로는 해당 디렉터리의 `PLAN.md`를 확인한다.
2. 같은 디렉터리의 `train_pair.py`는 고정 전처리 적용·미적용을 모두 학습한다. v4.1은 `fixed-texture` 결과를 사용한다. `setup`, `preflight`, `train`, `report` 명령이 있다.
3. `ml/experiments/skin-binary-bundle-20261101/experiment.py`의 `setup`, `train --task all`, `evaluate --task all`은 기존 공통 분할을 사용해 색소침착과 주름을 학습·평가한다. 상세 설정과 필요한 중간 산출물은 그 디렉터리의 `PLAN.md`를 참조한다.

## 피부타입과 여드름

피부타입 ROI 학습 코드는 `ml/experiments/selected-models-20261030/skin-type-roi-mobilenet-20261030/`에 있다. 이 모델의 원래 인물 분할은 세 이진 모델과 다르다.

여드름은 `ml/src/skin_analysis/acne04/audit.py`로 기존 5-fold 감사 데이터와 256px 캐시를 준비한다. `ml/experiments/acne-mobilenet-ldl-20261030/train_experiments.py --stage severity`는 MobileNetV3-Large의 LDL 두 head를 학습한다. 원래 실험처럼 5개 fold를 실행하며 v4.1은 사전 선택한 fold 0을 사용한다. 학습 결과는 `ml/runs/acne-mobilenet-comparison-20261030/severity/fold-0/inference.pt`에 저장된다. GPU 모델이 고정되어 있고 기존 결과가 있으면 덮어쓰지 않는다.

학습된 fold 0을 점수 모델로 변환하려면 저장소 루트에서 다음을 실행한다.

```powershell
ml/.venv/Scripts/python.exe ml/experiments/acne-mobilenet-ldl-20261030/export_binary.py ml/runs/acne-mobilenet-comparison-20261030/severity/fold-0/inference.pt ml/runs/acne-v3-ldl-binary-v4-20261117/binary_model.pt
```

여드름 점수는 두 head를 합친 분포의 `1 - P(0)`이다. ACNE04의 0등급은 경증 여드름이며 정상 피부를 뜻하지 않는다.

## 번들 생성의 제한

`build.py`는 2026-11-17에 선정된 **기존** 체크포인트와 비교 기록의 SHA-256을 검증해 원래 번들을 조립한다. 새로 학습한 가중치는 해시가 달라 이 검증을 통과하지 않는다. 원래 번들 재조립에는 당시 4개 모델 번들, 여드름 TorchScript, 비교 결과, 원본 체크포인트와 감사 캐시가 필요하다. 새 가중치를 적용한 번들의 조립·검증 절차는 별도 구현과 검증이 필요하다.

원본 데이터에서 모든 중간 manifest와 캐시를 깨끗한 환경에 다시 만드는 전체 절차 및 재학습된 다섯 모델의 번들 조립은 아직 종단 간 검증하지 않았다. 이 기록은 원래 실행 경로와 설정을 보존한 것이며, 동일 결과 재현을 검증했다는 의미는 아니다.
