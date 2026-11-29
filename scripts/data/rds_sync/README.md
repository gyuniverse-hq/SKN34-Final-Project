# RDS Sync — 읽기 전용 1단계

로컬 공식 Catalog DB와 AWS 운영 RDS의 데이터 지문을 비교하는 독립 도구다. 0044 기준 분류표는 팀 검토용 초안이며, 이 도구는 **데이터를 반영하지 않는다**.

## 범위 및 안전장치

- `table_policy.json`: 0044의 105개 테이블을 명시적으로 분류. `candidate`는 비교 후보일 뿐 쓰기 승인 아님. `manual_review`는 혼합 소유권·이용 범위 등을 별도 확인해야 하는 데이터, `preserve`는 운영 데이터, `check_only`는 시스템/이관 보관본이다.
- `snapshot.py`: 공식 로컬 DB 읽기 전용 지문 캡처, AWS 읽기 전용 Job 정의 **생성만**, 기존 Job 로그에서 manifest 추출. 실제 Job 실행·권한 확인은 담당자가 결정한다.
- `db_cutover_manifest.py`: 기존 검증된 읽기 전용 수집기 재사용. 기존 지문 SQL·비교 방식 유지, UTC 수집 시각(`captured_at`)만 추가. PostgreSQL 내부에서 정렬한 행 SHA-256, 스키마, 시퀀스와 점검 메타데이터 기록. 원문·개인 행 데이터·DB 비밀번호 출력/파일 저장 없음.
- `compare_manifests.py`: 데이터·운영·시스템 차이를 분리 보고. 미분류/누락 테이블, 분류표 검토 revision 불일치, 스키마·버전·확장 차이를 차단한다. 시퀀스 차이는 별도 검토로 표시한다.
- `test_*.py`: 오프라인 단위 테스트. 운영 DB 연결 없음.

**이번 범위에 없는 것:** PK 단위 변경 계획, 실제 데이터 export, preview/apply 쓰기 Job, 삭제 동기화, 캐시 삭제, DB 스키마 변경, 자동 배포, 기존 CI 필수 조건 변경. 이 도구는 앱/API 서버와 연결되지 않으며, 별도 `CHAT_DATABASE_URL`을 사용하는 챗봇 대화 저장 DB도 다루지 않는다.

## 실행 (Windows CMD 예시, `backend/api`에서)

작업 파일은 Git 레포 밖 경로에 저장한다. 다음 예시에서 `RLT`는 작업 폴더이며 이미 생성한 출력 파일은 덮어쓰지 않는다. 새 회차마다 새 파일명을 사용한다.

```cmd
uv run python -m unittest discover -s ../../scripts/data/rds_sync -v
```

### 로컬 지문

```cmd
uv run --group data python ../../scripts/data/rds_sync/snapshot.py local --output "%RLT%\local-snapshot.json"
```

공식 로컬 `127.0.0.1:15432/vishue_db`에 읽기 전용으로 연결한다. DB 비밀번호는 프롬프트에서 입력한다.

### AWS 지문 Job 생성

AWS가 실제로 켜져 있고 데이터 담당자가 감사 실행에 동의한 경우에만 진행한다. 운영 API의 현재 ECR 전체 이미지 digest 주소를 `API_IMAGE_DIGEST`로 설정하고 검증된 RDS 공개 CA(PEM)를 먼저 확인한다. Job은 별도 임시 리소스이며 생성 명령 자체는 AWS API를 호출하지 않는다.

```cmd
uv run python ../../scripts/data/rds_sync/snapshot.py aws-job --name vishue-sync-audit-unique --image "%API_IMAGE_DIGEST%" --rds-ca "%RLT%\rds-ca.pem" --output "%RLT%\aws-snapshot-job.json"
```

`--rds-ca` 대신 이전 검증된 Job 정의의 `rds-ca.pem`만 읽는 `--ca-template`을 사용할 수 있다. 예상 RDS host/db 확인, TLS verify-full, DB read-only, 기존 Kubernetes Secret 참조 및 ServiceAccount token 자동마운트 금지를 적용한다.

Kubernetes 실행 파일과 인증된 운영 kubeconfig를 정확하게 설정한 뒤 생성된 명령과 Job을 확인한다. `kubectl create`는 실제 운영 자원을 생성하므로 준비 단계에서는 실행하지 않는다. 기존 실행 Job 이름은 재사용하지 않는다.

운영 감사 Job은 전체 테이블을 읽어 지문을 계산하므로 DB 부하가 낮은 시간에 담당자가 실행하고, 중복 실행하지 않는다. Job 종료 후 로그를 보관하고 아래 추출·비교로 검증한다. Job TTL은 Job 자체에 적용되며 별도로 만든 ConfigMap을 삭제하지 않는다. 검증이 끝나고 Job이 더 이상 실행되지 않는 것을 확인한 후 담당자가 해당 회차의 정확한 ConfigMap 이름(`<job-name>-files`)만 정리한다. 예: `vishue-sync-audit-unique` 회차의 `vishue-sync-audit-unique-files`. 실행 중인 Job이나 서비스 설정 ConfigMap은 삭제하지 않는다.

### 기존 감사 로그 추출·비교

```cmd
uv run python ../../scripts/data/rds_sync/snapshot.py extract --log "%RLT%\aws-snapshot.log" --output "%RLT%\aws-snapshot.json"
```

```cmd
uv run python ../../scripts/data/rds_sync/compare_manifests.py --local "%RLT%\local-snapshot.json" --aws "%RLT%\aws-snapshot.json" --output "%RLT%\comparison.json"
```

결과 상태:

| 상태 | 의미 |
|---|---|
| `DATA_PARITY` | 공통 데이터·스키마 일치. 보호된 운영 기록 차이는 별도로 표시 |
| `DATA_PARITY_SEQUENCE_REVIEW` | 데이터 일치, 시퀀스 상태 차이는 별도 검토 |
| `DATA_DIFFERENCES_REVIEW_REQUIRED` | 공통/별도 검토 데이터 차이 발견 |
| `BLOCKED` | 미분류/누락 테이블, 미검토 revision, 시스템/스키마/확장 등 확인 필요 |

`DATA_PARITY`만 종료 코드 0이며 다른 정상 보고 상태는 검토 필요(2)다. 종료 코드나 비교 결과가 쓰기 승인을 의미하지 않는다. 모든 결과는 manifest를 생성한 **시점의** 상태이며 실시간 DB 상태를 보장하지 않는다. 비교 JSON과 콘솔은 양쪽의 UTC 수집 시각을 따로 표시한다. 시각 필드가 없는 기존 v1 지문도 비교할 수 있지만 수집 시각은 `null`(콘솔 `None`)로 남겨 확인 불가임을 명시한다. 현재 일치 여부를 단정하기 전에는 양쪽의 최신 읽기 전용 지문을 확보해야 한다.

## 후속 작업

- 분류표는 코드에서 확인한 저장 경로와 운영 주체의 리뷰가 필요하다. 새 Alembic revision이 추가되면 기존 테이블의 컬럼/소유권 변경도 검토한 뒤 분류표의 `reviewed_revision`을 갱신한다.
- AI-Hub 원본·발췌·임베딩은 이용/공유 범위가 확인되기 전까지 원문 추출 및 자동 반영을 하지 않는다.
- PK 단위 변경 계획 및 실제 반영 기능은 승인·격리 DB 시험 후 별도 PR로 검토한다.
