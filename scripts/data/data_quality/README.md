# Data quality — read-only catalog gate (phase 1 draft)

품질 검증과 적재를 분리한다. 이 작업본은 명시적으로 준비된 상품·색상 변경 데이터와 입력 baseline 파일을 비교하고, 기존 VISHUE API/카탈로그 import 규칙을 재사용해 예상 변경 결과를 검사한다. 검증 자체는 DB에 접속하지 않는다. 공식 로컬 DB 적재는 아래 `ingest.py`가 담당하며, AWS 반영은 `scripts/data/rds_sync/sync.py`로 한다.

- baseline: JSON 객체, format_version=1, tables.products 및 tables.shades의 완전한 평면 DB 행 목록. 로컬 read-only capture는 revision, 시각, PK/컬럼/제약 메타데이터도 포함한다. 파일의 진위 또는 현재 DB와의 동일성을 이후에도 보증하는 것은 아니다.
- batch: format_version=1, baseline_sha256, changes. 각 change는 table, operation(insert/update), key(PK 객체), values(컬럼 객체), evidence(null 또는 reference/note 객체)로 구성한다.
- INSERT는 PK 및 search_text 이외의 모든 필드 명시, UPDATE는 변경하려는 필드만 명시. 생략은 유지, 명시 null은 값 변경이다. ID/삭제/운영 테이블/search_text 직접 변경 금지.
- 상품/색상 조합의 예상 상태를 기존 Product, Shade, validate_catalog로 검증한다. search_text 예상 파생값의 전후 해시를 보고하며 값을 쓰지 않는다.
- 검색에 영향을 주는 입력이 실제로 변경된 경우에만 search_text 파생값을 생성한다. 기존 불일치는 검토로만 보고하고 무관한 가격/위치 등 수정에 섞어서 보정하지 않는다. 색상 순서가 모호하면 파생값 적재를 중단한다.
- ERROR(차단), REVIEW(실제 자료/출처의 사람 검토 필요), INFO(통계) 분리. 이미 있는 값과 완전히 같은 UPDATE는 no-op. 변경 제품 그룹에 있는 기존 오류는 검토 필요로 보고하고 현재 변경 대상이 만드는 오류는 차단한다. 기존 전체 데이터 품질 검증 통과를 의미하지 않는다.
- 보고서는 입력/기준 해시, 영향 제품/키, 변경 필드, 검토 이유, 파생값 해시로 구성한다. 원본 상품값, 비공개 데이터, 비밀번호를 별도로 출력하지 않는다.

## 개발 중 검증

프로젝트 backend/api에서 unittest를 실행한다. 순수 계약 테스트와 실제 프로젝트 모델 연계 테스트는 DB 접속 없이 실행한다.

```cmd
uv run python -B -m unittest discover -s ../../scripts/data/data_quality -v
```

기존 repo validation import가 가능한 환경을 사용한다.

### 격리된 합성 입력 확인

```cmd
uv run python -B ../../scripts/data/data_quality/verify_catalog_gate.py --output "%RLT%\catalog-quality-fixture.json"
```

### 공식 로컬 기준 수집 (읽기 전용, 별도 실행)

```cmd
uv run --group data python -B ../../scripts/data/data_quality/capture_catalog_baseline.py --output "%RLT%\catalog-quality-local-baseline.json"
```

공식 로컬의 두 카탈로그 테이블만 읽는다. 회원, 주문, AI-Hub 등의 데이터와 AWS는 접근하지 않는다. 출력에는 카탈로그 원문 필드가 포함되므로 Git이나 공용 채널에 업로드하지 않는다.

### 준비된 변경 입력 검증

수집 명령에 출력된 baseline_sha256을 변경 입력 JSON에 기록하고, 변경하려는 행과 컬럼만 명시한다. 아래는 합성 예시이며 실제 입력의 해시와 상품 ID를 사용해야 한다.

```json
{
  "format_version": 1,
  "baseline_sha256": "<captured-sha256>",
  "changes": [
    {
      "table": "products",
      "operation": "update",
      "key": {"id": "example-product"},
      "values": {"price_krw": 15000},
      "evidence": {"reference": "검토 대상 자료", "note": "가격 확인 필요"}
    }
  ]
}
```

```cmd
uv run python -B ../../scripts/data/data_quality/quality_gate.py --baseline "%RLT%\catalog-quality-local-baseline.json" --batch "%RLT%\catalog-quality-changes.json" --output "%RLT%\catalog-quality-report.json"
```

PASS는 정의된 파일 검사 범위의 합격이며 적재 승인이 아니다. REVIEW_REQUIRED/BLOCKED는 종료 코드 2로 반환한다. 기존 보고서 파일을 덮어쓰지 않는다.

## 영상·상품 매핑, 룩 및 영상 태그 품질 검증 (2단계)

- `video_rules.py`: 연구 원본/언급, 확정 매칭, 명시 연결, 룩 공개 조건, 상품·색상 소속, AR 참조 및 현재 코드북의 태그 규칙을 검사한다.
- `capture_video_baseline.py`: 필요한 열만 14개 카탈로그·참조 테이블에서 로컬 읽기 전용으로 수집한다. 기존 호수 resolver의 근거에 필요한 색상 이력도 포함한다. 코드북 해시, PK 및 투영 컬럼 목록을 기록한다.
- `video_gate.py`: 1단계와 동일한 변경 입력 계약으로 예상 투영 상태를 구성하고 기존/신규 문제를 분리해 보고한다. 모든 의미적 변경은 REVIEW 대상이며 자동으로 매핑 또는 공개를 승인하지 않는다.
- 원본 미확인 가격/옵션, 아직 등록되지 않은 영상 및 미서빙 상품 등 기존 공백을 임의 보정하지 않는다. 기존 미해결 참조를 보고하지만 별도 작업으로 보강하지 않는다.
- 확정 원본 옵션에 대해 정확한 서빙 호수 또는 기존 코드가 사용하는 출처 기반 fallback을 확인한다. 최신 색상 값이 NULL이면 과거 값으로 대체하지 않으며, 미해결이면 오류 대신 검토로 보고한다.
- 상품·색상·올리브영 참조 테이블은 이 단계에서 읽기 전용이다. 여러 도메인에 걸친 신규 상품+매핑은 향후 통합 계획에서 검증한다. 여기서 입력하는 행은 검사에 필요한 투영 필드이며 실제 적재에 필요한 전체 행이 아니다.

### 로컬 영상 검증 기준 수집

```cmd
uv run --group data python -B ../../scripts/data/data_quality/capture_video_baseline.py --codebook seed\look_tag_codebook_v3.json --output "%RLT%\video-quality-local-baseline.json"
```

### 준비된 변경 계획 검사

```cmd
uv run python -B ../../scripts/data/data_quality/video_gate.py --baseline "%RLT%\video-quality-local-baseline.json" --codebook seed\look_tag_codebook_v3.json --batch "%RLT%\video-quality-changes.json" --output "%RLT%\video-quality-report.json"
```

검증 대상 및 기존 오류 수는 별도 보고된다. 실제 의미적 타당성 확인, 전체 원본 필드 검증, API resolver 결과의 사후 비교 및 로컬/운영 실제 적용은 후속 작업이다.

## 화장 문제 해결 품질 검증 (3단계)

- 0037의 6개 테이블 구조/참조, 출처 역할, 승인 필수 정보 및 실제 일반 상담 serving view의 조건을 검증한다.
- 검수되지 않은 안전 관련 초안은 보존하며 자동 승인하지 않는다. 승인 상태, 출처·근거 조건에 따른 조회 가능 키의 예상 변화를 보고한다.
- 영상 및 해결책 검증에서 공통 변경 투영·기준 지문·기존/신규 문제 비교·읽기 전용 수집 함수를 재사용한다.

```cmd
uv run --group data python -B ../../scripts/data/data_quality/capture_troubleshooting_baseline.py --output "%RLT%\troubleshooting-quality-local-baseline.json"
```

```cmd
uv run python -B ../../scripts/data/data_quality/troubleshooting_gate.py --baseline "%RLT%\troubleshooting-quality-local-baseline.json" --batch "%RLT%\troubleshooting-quality-changes.json" --output "%RLT%\troubleshooting-quality-report.json"
```

실제 일반 상담 조회 뷰의 키 목록과 예측한 키가 일치하는지 확인한다. 값 내용의 전문가 검증이나 사용 승인, 실제 운영·로컬 적재는 제공하지 않는다.

## 품질 검증 → 로컬 합성 적재 → RDS Sync 통합 시험

```cmd
uv run --group data python -B ../../scripts/data/data_quality/verify_catalog_ingest_pipeline_pg.py --output "%RLT%\quality-ingest-sync-fixture-proof.json"
```

- 실제 카탈로그 상품·색상 컬럼을 갖춘 전용 합성 PostgreSQL DB 두 개를 사용한다. 반드시 비어 있어야 한다.
- 품질 보고서와 모든 검토 항목에 대한 명시적인 **합성 시험용** 판단 기록을 연결한다. 실제 출처의 사람 검수나 운영 승인을 대신하지 않는다.
- 승인된 변경 패키지로 로컬 fixture 시험 반영·rollback, 명시된 증빙을 통한 fixture commit, 독립 감사 및 재실행 방지를 시험한다. 상품 검색 파생값도 함께 확인한다.
- 합성 DB에만 추가한 제약조건을 위반하는 별도 시험으로 앞서 성공한 일부 변경까지 완전히 rollback되는지 검증한다.
- 같은 로컬 fixture의 검증된 결과를 기존 RDS Sync 도구로 다른 전용 대상 fixture에 반영하고 보호 runtime/시퀀스 및 최종 데이터 일치를 검증한다.
- 공식 로컬 DB·AWS 쓰기 기능은 활성화하지 않는다. 영상/룩/해결책 투영은 전체 적재 행이 아니므로 이 쓰기 경로에 바로 넣지 않는다.

## 통합 품질 검증 (다중 데이터군 변경)

```cmd
uv run --group data python -B ../../scripts/data/data_quality/capture_combined_baseline.py --codebook seed\look_tag_codebook_v3.json --output "%RLT%\combined-quality-local-baseline.json"
```

```cmd
uv run python -B ../../scripts/data/data_quality/combined_quality_gate.py --baseline "%RLT%\combined-quality-local-baseline.json" --batch "%RLT%\combined-quality-changes.json" --codebook seed\look_tag_codebook_v3.json --output "%RLT%\combined-quality-report.json"
```

세 도메인의 기준 데이터를 하나의 로컬 읽기 전용 트랜잭션으로 수집하고 공통 상품·호수 참조를 대조한다. 기존 변경 입력 형식으로 여러 도메인 변경을 제출하며, 상품·호수 예상 변경 결과를 영상 참조 검증에 연결한다. 예: 신규 서빙 상품과 원본/언급/매핑을 같은 회차에 검증. 불량 카탈로그가 포함되면 참조 검증을 승인하지 않는다. 이 경로는 품질 보고서이며 영상/해결책의 전체 행 적재 기능은 아니다.

## 로컬 공식 DB 적재 (`ingest.py`)

`backend/api`에서 실행한다. `RLT`는 레포 밖 작업 폴더이고, 회차별 파일과 단계별 시간은 `%RLT%\ingest-runs\<회차>\`에 남는다.

```cmd
set PYTHONPATH=.
uv run --group data python -B ../../scripts/data/data_quality/ingest.py check --batch "%RLT%\changes.json"
uv run --group data python -B ../../scripts/data/data_quality/ingest.py preview
uv run --group data python -B ../../scripts/data/data_quality/ingest.py apply
```

- 입력: `format_version`과 `changes`만 쓴다. `baseline_sha256`은 `check`가 같은 읽기 전용 트랜잭션에서 수집한 기준으로 채운다.
- 범위: `products`/`shades`는 INSERT·UPDATE(파생 `search_text` 포함). 영상 매핑·룩·태그·문제 해결 표는 품질 투영 컬럼의 UPDATE와 `NOTE_COLUMNS`(현재 `yt_oy_product_match.match_reason`·`rule_version`)만 허용한다. 이 표들의 INSERT, 원본(`raw_*`)·운영·시스템 표, 삭제, PK 변경은 막는다.
- `check`: 통합 품질 게이트 실행. ERROR, `legacy_issue`, `search_projection_order_ambiguous`가 있으면 중단. REVIEW 항목과 메모 변경마다 근거를 적는 `review.json`을 만든다.
- `preview`: 검토표·보고서·입력 해시를 확인한 뒤 한 트랜잭션에서 앱 카탈로그 잠금(advisory lock 7284732, 시드 재적재·관리자 재고 변경과 공유)과 대상 표 잠금, 트리거·rule·연쇄 FK 차단, 수집 이후 변경 여부 확인, 쓰기, 쓴 값 대조, 상품·호수 투영 결과 대조, 대상 외 표·시퀀스·스키마 불변 확인 후 롤백하고 독립 확인한다.
- `apply`: 같은 내용의 미리보기 증빙과 확인 문자열이 필요하다. 바뀌기 전 행을 `before-rows.json`에 저장한 뒤 커밋하고 독립 감사한다. 건드린 상품·호수와 `seed/catalog.json`의 차이를 보고만 하며 seed는 PR로 맞춘다.
- `table_policy.json`의 `preserve` 표(회원·주문 등)는 비교에서 제외하므로 로컬 백엔드가 켜져 있어도 된다. 새 표가 생기면 분류를 추가해야 진행된다.
- 적재 후 AWS 반영은 `scripts/data/rds_sync/sync.py plan → preview → apply`.

```cmd
uv run --group data python -B ../../scripts/data/data_quality/verify_ingest_pg.py --output "%RLT%\ingest-fixture-proof.json"
```

빈 전용 fixture DB에서 같은 쓰기 코드로 미리보기 롤백, 변경 감지 차단, 동시 실행 차단, 중간 실패 전체 롤백, 운영 데이터 변화 중 적재·이전 값 저장·독립 감사, 재실행 차단을 확인한다.
