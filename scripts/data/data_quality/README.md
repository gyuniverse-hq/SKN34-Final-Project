# Data quality — read-only catalog gate (phase 1 draft)

품질 검증과 적재를 분리한다. 이 작업본은 명시적으로 준비된 상품·색상 변경 데이터와 입력 baseline 파일을 비교하고, 기존 VISHUE API/카탈로그 import 규칙을 재사용해 예상 변경 결과를 검사한다. 검증 자체는 DB에 접속하지 않는다. 별도 로컬 읽기 전용 기준 수집만 지원하며 AWS 접속, DB 수정, 승인 및 실제 적재 기능은 없다.

- baseline: JSON 객체, format_version=1, tables.products 및 tables.shades의 완전한 평면 DB 행 목록. 로컬 read-only capture는 revision, 시각, PK/컬럼/제약 메타데이터도 포함한다. 파일의 진위 또는 현재 DB와의 동일성을 이후에도 보증하는 것은 아니다.
- batch: format_version=1, baseline_sha256, changes. 각 change는 table, operation(insert/update), key(PK 객체), values(컬럼 객체), evidence(null 또는 reference/note 객체)로 구성한다.
- INSERT는 PK 및 search_text 이외의 모든 필드 명시, UPDATE는 변경하려는 필드만 명시. 생략은 유지, 명시 null은 값 변경이다. ID/삭제/운영 테이블/search_text 직접 변경 금지.
- 상품/색상 조합의 예상 상태를 기존 Product, Shade, validate_catalog로 검증한다. search_text 예상 파생값의 전후 해시를 보고하며 값을 쓰지 않는다.
- ERROR(차단), REVIEW(실제 자료/출처의 사람 검토 필요), INFO(통계) 분리. 이미 있는 값과 완전히 같은 UPDATE는 no-op. 변경 제품 그룹에 있는 기존 오류는 검토 필요로 보고하고 현재 변경 대상이 만드는 오류는 차단한다. 기존 전체 데이터 품질 검증 통과를 의미하지 않는다.
- 보고서는 입력/기준 해시, 영향 제품/키, 변경 필드, 검토 이유, 파생값 해시로 구성한다. 원본 상품값, 비공개 데이터, 비밀번호를 별도로 출력하지 않는다.

## 개발 중 검증

프로젝트 backend/api에서 unittest를 실행한다. 순수 계약 테스트와 실제 프로젝트 모델 연계 테스트는 DB 접속 없이 실행한다.

```cmd
uv run python -B -m unittest discover -s ../../scripts/data/data_quality -v
```

기존 repo validation import가 가능한 환경을 사용한다. 실제 입력 파일 생성과 승인·로컬 적재, 타 데이터군 지원은 다음 단계이다.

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
