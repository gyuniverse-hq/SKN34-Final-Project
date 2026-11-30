# RDS Sync — 읽기 전용 1·2단계 및 격리 모의 적재 3단계

로컬 공식 Catalog DB와 AWS 운영 RDS의 데이터 지문을 비교하고 기존 PK 기준 추가·수정 후보와 변경 컬럼을 식별하는 독립 도구다. 0045 기준 분류표는 팀 검토용 초안이며, 이 도구는 **공식 DB에 데이터를 반영하지 않는다**.

## 범위 및 안전장치

- `table_policy.json`: 0045의 106개 테이블을 명시적으로 분류. `candidate`는 비교 후보일 뿐 쓰기 승인 아님. `manual_review`는 혼합 소유권·이용 범위 등을 별도 확인해야 하는 데이터, `preserve`는 운영 데이터(결제 이력 `skin_subscription_checkouts` 포함), `check_only`는 시스템/이관 보관본이다.
- `snapshot.py`: 공식 로컬 DB 읽기 전용 지문 캡처, AWS 읽기 전용 Job 정의 **생성만**, 기존 Job 로그에서 manifest 추출. 실제 Job 실행·권한 확인은 담당자가 결정한다.
- `db_cutover_manifest.py`: 기존 검증된 읽기 전용 수집기 재사용. 기존 지문 계산·비교 방식 유지, UTC 수집 시각(`captured_at`) 기록. PostgreSQL 내부 관계 종류(`relkind`)의 문자열 변환으로 드라이버 타입 오인 방지. 정렬한 행 SHA-256, 스키마, 시퀀스와 점검 메타데이터만 기록. 원문·개인 행 데이터·DB 비밀번호 출력/파일 저장 없음.
- `compare_manifests.py`: 데이터·운영·시스템 차이를 분리 보고. 미분류/누락 테이블, 분류표 검토 revision 불일치, 스키마·버전·확장 차이를 차단한다. 시퀀스 차이는 별도 검토로 표시한다.
- `row_plan.py`: 1단계 지문에서 다른 공통 후보 테이블만 선택하고, 양쪽 행 지문으로 기존 PK 기준 추가·수정·AWS에만 있는 행과 변경 컬럼을 보고한다. 실제 PK 값이나 테이블 정의는 변경하지 않는다.
- `row_inventory.py`: 선택된 테이블의 PK·행·컬럼 지문을 PostgreSQL 내부에서 계산한다. 1단계 지문·스키마 재검증을 통과한 경우에만 결과를 생성한다. AWS Job은 정의 생성과 로그 추출만 지원한다.
- `test_*.py`: 오프라인 단위 테스트. 운영 DB 연결 없음.
- `verify_row_plan_pg.py`: 명시적으로 생성한 비어 있는 격리 DB에서만 합성 데이터로 실제 PostgreSQL 검증. 공식 로컬 DB나 RDS에 연결하지 않는다.
- `delta_package.py`: 2단계 계획을 재검산하고 명시된 합성 소스 DB의 추가/수정 대상 값만 담은 패키지를 생성한다. 별도 합성 대상 DB에서 FK 순서를 고려한 모의 적재와 독립 rollback 감사를 수행한다. 커밋 모드·AWS 쓰기 Job은 제공하지 않는다.
- `verify_delta_preview_pg.py`: 두 개의 비어 있는 전용 합성 DB에서 계획 → 값 패키지 → 시험 적재 → rollback 검증까지 시험한다.

**이번 범위에 없는 것:** 공식 DB의 실제 값 export 및 운영 쓰기용 패키지, AWS preview/apply Job, 기존 PK 값 변경, 삭제 동기화, 캐시 삭제, 공식 DB 스키마 변경, 자동 배포, 기존 CI 필수 조건 변경. 이 도구는 앱/API 서버와 연결되지 않으며, 별도 `CHAT_DATABASE_URL`을 사용하는 챗봇 대화 저장 DB도 다루지 않는다.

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

## 2단계: 변경 계획 생성 (읽기 전용)

### 1. 비교 대상 확정

```cmd
uv run python ../../scripts/data/rds_sync/row_plan.py scope --local "%RLT%\local-snapshot.json" --aws "%RLT%\aws-snapshot.json" --output "%RLT%\row-scope.json"
```

- `NO_DATA_CHANGES`: 제공된 지문 기준 공통 데이터 차이 없음. 운영/시퀀스 차이는 별도로 보존·검토하며 행별 수집을 생략한다.
- `READY_FOR_ROW_INVENTORY`: 달라진 공통 후보 테이블만 읽을 수 있다. 기존 분류표가 승인된 쓰기 정책이라는 뜻이 아니다.
- `BLOCKED`: 수동 검토 데이터 차이, 스키마/revision/정책 불일치, 수집 시각 미기록 또는 크기 한도 등으로 중단.

후보가 여러 테이블이라면 `--table public.products`처럼 필요한 변경 테이블을 명시해 나누어 계획할 수 있다. 다른 변경 테이블은 `unplanned_candidates`에 남으며 부분 계획을 전체 일치로 해석하지 않는다. 변경 테이블마다 두 최신 1단계 지문의 해시를 다시 확인한다. 선택하지 않은 테이블은 이 단계에서 새로 읽지 않으며 실제 쓰기 전에 별도 최신 사전 검증이 필요하다.

### 2. 선택된 테이블의 행 지문 수집

`READY_FOR_ROW_INVENTORY`일 때만 다음 명령을 실행한다. AWS가 꺼져 있는 경우 운영 재개를 기다린다. 실제 PK/컬럼 값 대신 SHA-256을 수집한다. 해시도 익명화 데이터로 간주하지 않고 작업자 내부 증빙으로 관리하며 GitHub에 올리지 않는다.

```cmd
uv run --group data python ../../scripts/data/rds_sync/row_inventory.py local --scope "%RLT%\row-scope.json" --output "%RLT%\local-rows.json"
```

```cmd
uv run python ../../scripts/data/rds_sync/row_inventory.py aws-job --scope "%RLT%\row-scope.json" --name vishue-row-audit-unique --image "%API_IMAGE_DIGEST%" --rds-ca "%RLT%\rds-ca.pem" --output "%RLT%\aws-row-job.json"
```

AWS Job은 1단계와 같은 대상 검증, TLS, digest 고정 및 읽기 전용 트랜잭션을 사용한다. 담당자가 생성된 임시 Job을 검토하고 운영 실행에 동의한 상태에서만 실행한다. Job 로그를 파일로 저장한 후:

```cmd
uv run python ../../scripts/data/rds_sync/row_inventory.py extract --scope "%RLT%\row-scope.json" --log "%RLT%\aws-row-job.log" --output "%RLT%\aws-rows.json"
```

로그는 압축·SHA-256으로 묶어서 전달하고 잘리거나 변조된 로그는 거부한다. 기존 Job 정리 기준과 동일하게 종료/로그 보관 후 해당 회차 ConfigMap만 정리한다. 한 회차 최대 25,000행 및 225,000 해시 셀(양쪽 각 기준), 압축 인코딩 로그 8MB 제한을 둔다. 이 한도보다 큰 단일 테이블은 현재 미지원이며 별도 분할 수집 설계가 필요하다. 무리하게 전체 덤프를 복원하지 않는다.

### 3. 변경 계획 생성

```cmd
uv run python ../../scripts/data/rds_sync/row_plan.py compare --scope "%RLT%\row-scope.json" --local-inventory "%RLT%\local-rows.json" --aws-inventory "%RLT%\aws-rows.json" --output "%RLT%\row-plan.json"
```

`NO_DATA_CHANGES` 또는 `BLOCKED` scope는 두 inventory 인자를 생략해 보고서를 생성한다. `REVIEW_REQUIRED`/`PARTIAL_REVIEW_REQUIRED`는 추가·수정 후보만 존재한다는 뜻이다. AWS에만 있는 PK는 `BLOCKED_TARGET_ONLY`로 전체 선택 회차를 중단한다. PK 교체, 삭제, 시퀀스 수정, SQL 출력 또는 쓰기 승인은 하지 않는다. 반영 계획은 실제 행 값 없이 PK 해시·전후 행 해시·변경 컬럼 이름만 기록한다.

### 4. 실제 PostgreSQL 격리 시험 (선택)

공식 DB의 복사본이 아닌 빈 전용 시험 DB만 생성한다. 기존 같은 이름의 DB가 있으면 내용을 먼저 확인한다. 시험 스크립트는 이름과 빈 상태를 확인한 뒤 합성 fixture 테이블을 만들고, 읽기 전용 지문을 비교한 뒤 자신이 생성한 테이블만 정리한다.

```cmd
docker exec vishue-postgres-1 createdb -U vishue -T template0 vishue_rds_sync_fixture
```

```cmd
uv run --group data python ../../scripts/data/rds_sync/verify_row_plan_pg.py
```

테스트가 끝나면 전용 DB는 비어 있는 상태로 남는다. 실제 로컬 공식 DB와 AWS에는 접근하지 않는다.

## 3단계: 변경 패키지와 모의 적재 (격리 DB 전용)

3단계는 승인 전 기존 policy와 실제 운영 Job을 직접 연결하지 않는다. `delta_package.py`는 고정된 두 전용 DB **`vishue_rds_sync_fixture` 및 `vishue_rds_sync_target_fixture`**만 접속할 수 있다. 임의 DB 주소 입력, commit/apply, 데이터 삭제 기능이 없다. 기존 2단계 계획의 실제 변경 값 패키지화와 시험 적재 원리를 검증한다.

- 부분 계획, AWS 전용 행, stale 지문, PK 변경, 미검토 대상, 지원하지 않는 타입은 차단한다.
- 추가하는 행은 명시된 모든 값, 수정하는 행은 기존 PK와 실제 변경 컬럼만 담는다. 데이터 값은 SQL NULL과 PostgreSQL 텍스트 표현을 구분한다. SQL 값 바인딩만 사용하고 패키지 값으로 SQL 코드를 구성하지 않는다.
- v1은 내장 스칼라 타입/JSONB, 기존 PK 및 복합 PK, PK 기반 INSERT/UPDATE 지원. 생성 컬럼·시퀀스/identity 기반 삽입·순환 FK·사용자 정의 트리거는 별도 검토로 차단한다. nullable JSONB의 literal null은 기존 row hash와 SQL NULL 간 표현 모호성이 있으므로 해당 값이 있는 선택 테이블도 거부한다. 이는 모든 테이블에서 NULL 의미가 검증되었다는 뜻이 아니다.
- FK 부모 우선 순서, 같은 패키지 해시, 정확한 원본·대상 사전 지문·예상 사후 지문 검증. 대상의 모든 보호 fixture, schema, sequences, extensions를 검증하고 **항상 rollback**. 실패 후에도 독립 감사로 기존 상태를 확인한다.
- SHA-256은 동일한 작업 파일·우발 변경을 식별하는 증빙이지 서명이나 운영 적용 승인이 아니다. 실제 값이 잘못되면 사후 row/hash 검증에서 실패한다.
- 패키지에는 최대 10,000개 변경 작업과 직렬화된 512,000바이트 한도를 두어 초과 시 안전하게 중단한다. 현재 대용량 분할 패키지는 미지원이다.

### 전체 격리 시험

기존 `vishue_rds_sync_fixture`는 앞의 2단계 시험 후 비어 있어야 한다. 아직 만들지 않았다면 위 2단계 생성 명령을 실행한다. 별도의 빈 대상 fixture DB만 생성한다.

```cmd
docker exec vishue-postgres-1 createdb -U vishue -T template0 vishue_rds_sync_target_fixture
```

```cmd
uv run --group data python -B ../../scripts/data/rds_sync/verify_delta_preview_pg.py --output "%RLT%\fixture-delta-proof.json"
```

두 DB의 이름 및 빈 상태를 확인하고 가상의 상품·색상·운영 참조로 검증한다. 실제 `products`/`shades` 구조나 기존 데이터의 사본이 아니다. 합성 데이터 패키지와 rollback 증빙이 저장되며 시험용 테이블만 정리한다. 독립 입력이 있는 경우 `delta_package.py export-fixture` 및 `preview-fixture` CLI로 scope·policy·inventory·package를 재사용할 수도 있다. 이 CLI는 운영용이 아니다.

## 후속 작업

- 분류표는 코드에서 확인한 저장 경로와 운영 주체의 리뷰가 필요하다. 새 Alembic revision이 추가되면 기존 테이블의 컬럼/소유권 변경도 검토한 뒤 분류표의 `reviewed_revision`을 갱신한다.
- AI-Hub 원본·발췌·임베딩은 이용/공유 범위가 확인되기 전까지 원문 추출 및 자동 반영을 하지 않는다.
- 3단계는 합성 DB용 패키지·rollback 경로이다. 실제 운영 테이블/컬럼의 export 승인, 작은 실제 변경분의 안전한 preview/apply, FK·생성 컬럼·identity/sequence 및 운영 참조 검토는 후속 단계의 필수 선행 작업이다. 시퀀스 값은 일반 롤백에 포함되지 않으므로 preview에서 보정하지 않는다.
