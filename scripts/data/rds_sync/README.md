# RDS Sync — 정합성 점검·변경 계획·격리 시험·운영 반영

로컬 공식 Catalog DB와 AWS 운영 RDS의 데이터 지문을 비교하고 기존 PK 기준 추가·수정 후보와 변경 컬럼을 식별하는 독립 도구다. 0046 기준 분류표는 팀 검토용 초안이다. 1~5단계는 공식 DB에 쓰지 않으며, 운영 반영은 6단계(`production.py`)의 미리보기 증빙·RDS 스냅샷·명시적 확인을 거친 경우에만 가능하다.

## 범위 및 안전장치

- `table_policy.json`: 0046의 107개 테이블을 명시적으로 분류. `candidate`는 비교 후보일 뿐 쓰기 승인 아님. `manual_review`는 혼합 소유권·이용 범위 등을 별도 확인해야 하는 데이터, `preserve`는 운영 데이터(결제 이력 `skin_subscription_checkouts`, 운영 설정 `admin_runtime_settings` 포함), `check_only`는 시스템/이관 보관본이다.
- `snapshot.py`: 공식 로컬 DB 읽기 전용 지문 캡처, AWS 읽기 전용 Job 정의 **생성만**, 기존 Job 로그에서 manifest 추출. 실제 Job 실행·권한 확인은 담당자가 결정한다.
- `db_cutover_manifest.py`: 기존 검증된 읽기 전용 수집기 재사용. 기존 지문 계산·비교 방식 유지, UTC 수집 시각(`captured_at`) 기록. PostgreSQL 내부 관계 종류(`relkind`)의 문자열 변환으로 드라이버 타입 오인 방지. 정렬한 행 SHA-256, 스키마, 시퀀스와 점검 메타데이터만 기록. 원문·개인 행 데이터·DB 비밀번호 출력/파일 저장 없음.
- `compare_manifests.py`: 데이터·운영·시스템 차이를 분리 보고. 미분류/누락 테이블, 분류표 검토 revision 불일치, 스키마·버전·확장 차이를 차단한다. 시퀀스 차이는 별도 검토로 표시한다.
- `row_plan.py`: 1단계 지문에서 다른 공통 후보 테이블만 선택하고, 양쪽 행 지문으로 기존 PK 기준 추가·수정·AWS에만 있는 행과 변경 컬럼을 보고한다. 실제 PK 값이나 테이블 정의는 변경하지 않는다.
- `row_inventory.py`: 선택된 테이블의 PK·행·컬럼 지문을 PostgreSQL 내부에서 계산한다. 1단계 지문·스키마 재검증을 통과한 경우에만 결과를 생성한다. AWS Job은 정의 생성과 로그 추출만 지원한다.
- `test_*.py`: 오프라인 단위 테스트. 운영 DB 연결 없음.
- `verify_row_plan_pg.py`: 명시적으로 생성한 비어 있는 격리 DB에서만 합성 데이터로 실제 PostgreSQL 검증. 공식 로컬 DB나 RDS에 연결하지 않는다.
- `delta_package.py`: 2단계 계획을 재검산하고 명시된 합성 소스 DB의 추가/수정 대상 값만 담은 패키지를 생성한다. 별도 합성 대상 DB에서 FK 순서를 고려한 모의 적재와 독립 rollback 감사를 수행한다. 커밋 모드·AWS 쓰기 Job은 제공하지 않는다.
- `verify_delta_preview_pg.py`: 두 개의 비어 있는 전용 합성 DB에서 계획 → 값 패키지 → 시험 적재 → rollback 검증까지 시험한다.
- `apply_fixture.py`: 동일 패키지와 일치하는 미리보기 증빙 및 명시 확인으로 고정된 대상 시험 DB에만 커밋한다. 새 baseline·FK/스키마 확인, 동일 적재 검증 및 커밋 후 독립 감사. 운영용 apply가 아니다.
- `verify_delta_apply_pg.py`: 두 합성 DB에서 전체 흐름, 기준 변경/락 충돌/증빙 불일치 차단 및 커밋 후 재실행 차단을 검증한다.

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
- v2는 내장 스칼라 타입/JSONB, 기존 PK 및 복합 PK, PK 기반 INSERT/UPDATE 지원. 생성 컬럼·일반적인 identity/sequence 기반 삽입·순환 FK·사용자 정의 트리거는 별도 검토로 차단한다. 아래의 명시적인 합성 매칭 ID 시험만 예외다. nullable JSONB의 literal null은 기존 row hash와 SQL NULL 간 표현 모호성이 있으므로 해당 값이 있는 선택 테이블도 거부한다. 이는 모든 테이블에서 NULL 의미가 검증되었다는 뜻이 아니다.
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

## 4단계: 격리 DB 실제 적용 및 최종 감사

기존 두 전용 합성 DB가 비어 있는 경우 다음 명령만 수행한다. 실제 운영 DB는 사용하지 않는다.

```cmd
uv run --group data python -B ../../scripts/data/rds_sync/verify_delta_apply_pg.py --output "%RLT%\fixture-apply-proof.json"
```

- 동일 패키지와 성공한 rollback preview 증빙을 다시 검증한다. 누락·불일치·명시 확인 없음이면 커밋 전에 중단한다.
- 대상 fixture의 테이블에만 쓰기 충돌 방지 락을 즉시 시도하고, 전체 사전 지문과 schema/sequence를 검사한다. concurrent lock, stale 대상은 중단한다. 운영 DB에서 이 락 방식을 그대로 사용하는 것은 승인하지 않는다.
- preview와 **동일한** 검증 함수로 변경 행만 적용한다. 기대 결과가 맞을 때만 fixture에서 commit하고 별도의 읽기 전용 트랜잭션에서 사후 지문을 비교한다. 재실행하면 기준 지문 불일치로 중단된다.
- 실패 시 commit 전에는 rollback하고, commit 결과 불명 또는 commit 후 감사 실패는 데이터 재실행 금지 상태로 보고한다.
- 직접 시험 입력을 준비한 경우 `apply_fixture.py --package ... --preview-proof ... --scope ... --policy ... --local-inventory ... --aws-inventory ... --confirm commit-dedicated-fixture-only --output ...`을 지원한다. 이름이 고정된 대상 fixture만 사용할 수 있다. 증빙 해시는 승인 서명이 아니다.
- 결과에는 합성 작업 단계별 실행 시간도 기록하며, 기존 운영 반영 48행/약 1시간 사례와 단순 비교하지 않는다. 두 fixture의 합성 테이블만 정리한다.

## 5단계: 반복 실행 및 효과 측정 (격리 DB 전용)

기존 48행 운영 사례와 동일한 변경 건수, 카탈로그와 유사한 행 규모의 **새로 만든 합성 데이터**로 전체 경로를 한 번에 시험할 수 있다. 실제 제품 컬럼 구성, AWS 네트워크 및 운영 승인 대기 시간은 재현하지 않는다.

```cmd
uv run --group data python -B ../../scripts/data/rds_sync/verify_delta_apply_pg.py --benchmark-48 --output "%RLT%\fixture-benchmark-proof.json"
```

새로운 작업별 스크립트를 만들지 않고 기존 모듈을 재사용한다. 합성 상품/색상 각각 약 9천/1.1만 행에 대해 24 INSERT/24 UPDATE 및 보호 운영 데이터/시퀀스를 확인하고, 단계별 정상 경로 실행 시간·setup 시간·오류 케이스 포함 시험 시간을 하나의 JSON 증빙에 기록한다. 시간·파일 수는 **이 격리 실행 환경에 대한 측정**이며 전체 AWS 운영 작업 공수와 직접 비교하지 않는다.

### 과거 48행 INSERT 업무 형태의 별도 합성 시험

```cmd
uv run --group data python -B ../../scripts/data/rds_sync/verify_match_identity_pg.py --output "%RLT%\fixture-match-identity-proof.json"
```

- 기존 매칭 업무 형태를 합성 데이터로 재현한다: raw 상품 14, 언급 20, 매칭 11, 서빙 상품 3개 신규 행. 실제 상품 데이터나 운영 스키마 복제가 아니다.
- 허용되는 자동 증가 PK는 지정된 fixture의 `yt_oy_product_match.match_id`(bigint, 단일 identity PK)와 소유 관계가 확인된 정확한 이름의 시퀀스 하나뿐이다. 증가량 1, 캐시 1, cycle 금지 및 bigint 범위의 시퀀스만 허용한다.
- 명시 ID INSERT를 사용하고, 양쪽 시퀀스의 다음 값 및 신규 ID를 바탕으로 목표 다음 값을 산출한다. 기존 시퀀스보다 낮추지 않고, 반영 후 최대 ID보다 크지 않으면 중단한다. 필요한 경우 트랜잭션 내 `ALTER SEQUENCE ... RESTART WITH`만 사용하며 미리보기·실반영에서 nextval/setval은 호출하지 않는다.
- 시험 DB는 다른 사용자/직접 시퀀스 소비자가 없는 격리 환경이어야 한다. 롤백 후 기존 상태, 실반영 후 목표 다음 값과 다른 모든 시퀀스 보존을 확인한다. 운영 시퀀스 락·권한·캐시 및 실제 타입 계약 검증은 별도이며 이 실험을 운영에 사용하지 않는다.

## 한 번에 실행: `sync.py` (권장)

아래 1~6단계를 명령 3개로 실행한다. 작업 폴더(`RLT`, 레포 밖)의 `rds-sync-runs/<회차 ID>/`에 회차의 모든 파일과 단계별 시간(`run.json`)을 남긴다. 로컬 DB 비밀번호는 명령마다 한 번만 묻고 프로세스 안에서만 사용한다.

```cmd
uv run --group data python ../../scripts/data/rds_sync/sync.py plan
uv run --group data python ../../scripts/data/rds_sync/sync.py preview
uv run --group data python ../../scripts/data/rds_sync/sync.py apply
```

| 명령 | 자동으로 하는 일 | 사람이 하는 일 |
|---|---|---|
| `plan` | 운영 API 이미지 digest 확인, 로컬 지문, AWS 지문 Job, 비교·scope, 로컬·AWS 행 지문, 변경 계획 | 계획(테이블별 추가·수정 건수, 바뀐 컬럼) 확인 |
| `preview` | 공식 로컬 DB에서 패키지 생성, AWS 미리보기 Job(롤백), 증빙 검증 | 결과 확인 |
| `apply` | RDS 스냅샷 생성·완료 대기, 적용 Job(커밋·독립 감사·캐시 삭제), 최종 로컬·AWS 재비교 | 확인 문자열 입력 |

Job은 생성 → 성공/실패까지 대기 → 로그 저장 → 해당 회차 ConfigMap 삭제 순으로 처리한다(Job은 24시간 TTL). `apply`가 만드는 RDS 스냅샷(`vishue-before-sync-<회차>`, 태그 `created-by=vishue-rds-sync`)은 72시간이 지나면 다음 `plan` 실행 때 자동 삭제된다. 바로 정리하려면 `sync.py cleanup`을 실행한다. 이 도구가 만든 이름의 수동 스냅샷만 대상이며, RDS 자동 백업(7일)은 건드리지 않는다. 공통 데이터 차이가 없으면 `plan`이 `NO_DATA_CHANGES`로 끝나고, 운영 API 이미지가 계획 이후 바뀌면 `preview`/`apply`가 중단된다. kubectl·kubeconfig 기본 경로는 `%USERPROFILE%\Downloads\kubectl-vishue.exe`, `%USERPROFILE%\.kube\vishue-shared-config`이며 옵션으로 바꿀 수 있다.

## 6단계: 운영 반영 (`production.py`)

1~5단계의 계획·패키지·적용 로직을 공식 로컬 DB와 AWS RDS에 연결한다. AWS 자원은 이 도구가 만들지 않으며 담당자가 생성된 Job을 확인하고 `kubectl`로 실행한다.

| 순서 | 명령 | 쓰기 |
|---|---|---|
| 1 | `snapshot.py local` / `aws-job` → `compare_manifests.py` | 없음 |
| 2 | `row_plan.py scope` → `row_inventory.py local` / `aws-job` → `row_plan.py compare` | 없음 |
| 3 | `production.py export-local` (공식 로컬 DB 읽기 전용, 계획된 행만 추출) | 없음 |
| 4 | `production.py job --mode preview` → Job 실행 → `production.py extract` | 항상 롤백 |
| 5 | RDS 수동 스냅샷 (`aws rds create-db-snapshot`, 상태 `available` 확인) | 백업 |
| 6 | `production.py job --mode apply --preview-proof ... --rds-snapshot ... --confirm ...` → Job 실행 → `extract` | 커밋 |
| 7 | 1번 재실행 → `DATA_PARITY` 확인 | 없음 |

운영 전용 안전장치:

- **운영 데이터 제외 비교**: 회원·주문 등 `preserve` 테이블과 그 소유 시퀀스는 운영 중 계속 바뀌므로 반영 전후 비교에서 제외한다. 대신 같은 트랜잭션 안에서 반영 전후 지문이 같음(이번 반영이 건드리지 않음)을 확인한다. 그 외 공통·시스템 데이터, 스키마, 마이그레이션, 확장, 시퀀스는 계획 시점과 정확히 같아야 한다.
- **검사 범위**: 쓰기 전에는 전체 지문(공통·시스템 데이터, 스키마, 확장, 시퀀스)을 한 번 확인한다. 쓰기 후와 롤백·커밋 후 감사는 반영 대상 테이블과 운영 테이블, 스키마·버전·확장·시퀀스만 다시 계산한다. 대상 테이블의 트리거·rewrite rule·수정 컬럼을 참조하는 연쇄(ON UPDATE CASCADE/SET) FK가 있으면 시작 전에 중단하므로 다른 테이블은 이 트랜잭션으로 바뀔 수 없고, `sync.py apply` 마지막의 전체 로컬·AWS 비교가 한 번 더 확인한다.
- **관리자 화면이 고치는 값 보호**: 운영 관리자 화면(#331)은 AWS에서 `makeup_looks.is_catalog_published`·`catalog_position`(룩 공개 여부·순서)을 직접 수정한다. 이 두 컬럼이 로컬과 다르면 `plan`·패키지·Job 모두 중단하고, 관리자 값을 로컬에 먼저 맞추도록 안내한다(로컬 값으로 덮어쓰지 않음). 같은 행의 다른 컬럼 수정과 새 룩 추가는 그대로 반영된다.
- **잠금**: advisory lock으로 동시 실행을 막고, 반영 대상 테이블만 `SHARE ROW EXCLUSIVE NOWAIT`(쓰기만 차단, 앱 조회는 유지, `lock_timeout` 5초)로 잠근다. 대상 테이블의 사용자 트리거는 차단한다.
- **패키지 고정**: Job은 패키지 SHA-256을 환경변수로 고정하고, 패키지·scope·분류표를 다시 검증한다. 전체 계획 재계산(행 지문 포함)은 패키지 생성과 Job 생성 시 수행한다.
- **적용 조건**: 같은 패키지의 성공한 미리보기 증빙, RDS 스냅샷 ID, 명시적 확인 문자열이 모두 있어야 apply Job을 만들 수 있다. 커밋 결과가 불확실하거나 사후 감사가 실패하면 재실행하지 않고 확인하도록 보고한다.
- **캐시**: 커밋·독립 감사 후 API와 같은 방식으로 Redis의 `products:`, `looks`, `idol-looks` 캐시를 지운다. 실패하면 데이터는 유지하고 결과에 표시한다(최대 TTL 후 자연 갱신).
- **비밀값**: `vishue-api` Secret의 `DATABASE_URL`·`REDIS_URL`만 참조하고 출력하지 않는다. RDS 호스트·DB 이름 검증, RDS CA `verify-full`, ServiceAccount 토큰 미마운트.

운영 로직 격리 시험(공식 DB·AWS 미접속):

```cmd
uv run --group data python -B ../../scripts/data/rds_sync/verify_production_pg.py --output "%RLT%\fixture-production-proof.json"
```

AWS Job과 같은 `run_target`/`export_rows` 코드를 두 전용 시험 DB에서 실행해 미리보기 롤백, 공통 데이터 drift 차단, advisory lock 차단, 스냅샷 ID 없는 적용 거부, 운영 데이터 추가 중 적용 성공, 독립 감사, 캐시 삭제, 재실행 차단을 확인한다.

## 후속 작업

- 분류표는 코드에서 확인한 저장 경로와 운영 주체의 리뷰가 필요하다. 새 Alembic revision이 추가되면 기존 테이블의 컬럼/소유권 변경도 검토한 뒤 분류표의 `reviewed_revision`을 갱신한다.
- AI-Hub 원본·발췌·임베딩은 이용/공유 범위가 확인되기 전까지 원문 추출 및 자동 반영을 하지 않는다.
- 운영 반영(6단계)은 반영 대상이 `candidate` 공통 데이터이고 삭제·PK 변경·지원하지 않는 타입·트리거가 없는 변경에 한한다. 그 외는 계속 중단된다. 시퀀스 보정은 검토된 `yt_oy_product_match` 하나만 허용한다.
