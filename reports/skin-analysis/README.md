# 피부 모델 재선정 실험 결과

2026-10-24에 수행한 축소 비교 실험의 조건과 결과를 모은다. 문서는 결과 공유용이며, 실행 코드와 로컬 학습 산출물은 포함하지 않는다.

| 문서 | 내용 |
|---|---|
| [종합 보고서](05-final-model-report.md) | 모델별 후보와 선정 근거, 한계 |
| [진행 요약](00-experiment-summary.md) | 실행 범위와 완료 상태 |
| [실험 계획](01-experiment-plan-today.md) | 고정 조건과 사전 비교 규칙 |
| [전체 비교 결과](03-today-results.md) | 후보 평균과 seed별 결과 |
| [모공 상한 비교](04-pore-sam-cap-ablation.md) | WCE 상한4와 무상한의 직접 비교 |
| [데이터 사전 감사](02-preflight-data-audit.md) | 분포·가중치 계산 근거 |

모델 파일, 원시 로그, 실행별 상세 Markdown과 기계 생성 JSON은 이 결과 보고서 묶음에서 제외했다. 모델 후보 번들은 별도 산출물 `ml/runs/skin-analysis-v2/`에 있다.

## MLflow에서 모델별 평가 결과 조회

`archived-evaluations.json`은 v3와 v4의 번들 보고서에서 확인한 ROI 단위 Test 집계다. 버전별로 모공·색소침착·주름·피부 타입의 체크포인트 SHA-256, 평가 대상, 표본 수, 정확도, Macro F1을 담는다. v3의 세 등급 모델과 v4의 세 이진 분류 모델은 정답 정의와 Test 분할이 다르다. 피부 타입은 두 번들이 같은 가중치와 평가를 사용한다.

기존 MLflow 포트 포워딩을 열고 `backend/api` 디렉터리에서 아래 명령을 실행한다. 포트가 다르면 주소를 실제 로컬 주소로 바꾼다.

```powershell
uv run --locked --group tracking python -m app.jobs.import_skin_evaluations --tracking-uri http://127.0.0.1:5000 ../../reports/skin-analysis/archived-evaluations.json
```

출력되는 두 실행 ID를 MLflow의 `skin-analysis` 실험에서 확인할 수 있다. 같은 보고서를 다시 가져오면 완료된 실행 ID를 재사용한다. 관리자 페이지의 **품질 관리 → 피부 분석 모델 평가**에서 버전을 선택하면 API가 같은 실험에서 해당 버전의 최근 완료 기록을 읽는다. 관리자 API 연결에는 기존 `ADMIN_MLFLOW_INTERNAL_URL`을 사용한다.
