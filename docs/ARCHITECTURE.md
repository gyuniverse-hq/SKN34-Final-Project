# 아키텍처

## 전체 구성

전체는 앱(기기), 단일 진입점(Gateway), 백엔드 두 서비스, 데이터 저장소, 외부 서비스로 나뉩니다. AR 영상은 기기에서 처리하며 셰이드 추천 요청에는 피부톤 추정 수치(ITA°, MST 단계, 언더톤)만 전달합니다. 룩 커뮤니티 게시용 사진은 사용자가 별도로 선택하고 공개를 확인합니다.

```mermaid
flowchart LR
  subgraph Device["사용자 기기 · Expo 앱"]
    direction TB
    UI["화면 app/"]
    Data["서버 데이터<br/>hooks · lib/queries"]
    Local["기기 저장 store<br/>장바구니·리스트·설정"]
    AR["AR 렌더러 · 피부톤 추정<br/>MediaPipe · ITA° · MST"]
    Http["lib/api<br/>Supabase 토큰 첨부"]
    UI --> Data --> Http
    UI --> Local
    UI --> AR
  end

  Supa["Supabase Auth<br/>로그인·토큰 발급"]

  subgraph Cluster["Kubernetes · namespace vishue"]
    direction TB
    GW["Gateway · Envoy<br/>/api/chat → chatbot<br/>/api/* → api"]
    API["api · FastAPI<br/>카탈로그·판매처·튜토리얼<br/>셰이드 추천·회원"]
    BOT["chatbot · FastAPI<br/>GraphRAG 챗봇"]
    SYNC["sync-graph · CronJob<br/>+ 배포 후 1회"]
    GW --> API
    GW --> BOT
    SYNC -- "GET /api/products·looks" --> API
  end

  PG[("PostgreSQL · 원본<br/>제품·셰이드·룩·매장")]
  RD[("Redis<br/>캐시·레이트 리밋")]
  NEO[("Neo4j · 챗봇 전용 사본<br/>제품·성분·태그·룩 관계")]
  LLM["LLM API<br/>OpenAI 호환"]
  EXT["네이버 쇼핑 · YouTube"]

  Http -- "HTTPS · JSON · Bearer<br/>얼굴 영상 없음" --> GW
  Http -. 로그인 .-> Supa
  API --> PG
  API --> RD
  API --> EXT
  BOT --> NEO
  BOT --> RD
  BOT --> LLM
  SYNC -- "한 방향 복사" --> NEO
```

- 앱은 진입점 하나(`https://api.<도메인>`)만 압니다. 서비스가 늘거나 나뉘어도 앱 코드는 바뀌지 않습니다.
- 데이터 소유권은 서비스별로 나뉩니다. 카탈로그 PostgreSQL은 `api`가 소유하고 챗봇은 Catalog HTTP 계약으로 읽습니다. G7은 같은 PostgreSQL 인스턴스의 **챗봇 전용 대화 DB**를 별도 역할로 관리합니다. 영속 기능은 아직 꺼져 있습니다. 기존 Neo4j 경로는 남아 있으나 [ADR-0012](adr/0012-pgvector-instead-of-neo4j.md)에 따라 교체 대상입니다.
- 같은 Dockerfile이 로컬(Docker Compose), 로컬 쿠버네티스(kind), 팀 공용 dev 서버(Render), 운영(AWS EKS)에서 그대로 돌아갑니다. 위 그림은 운영 기준이고, dev 서버는 Gateway 없이 서버마다 주소가 따로 있습니다. 실행 방법과 배포 흐름은 [`DEPLOYMENT.md`](DEPLOYMENT.md), 결정 이유는 [`adr/`](adr/README.md)에 있습니다.

앱은 `lib/api.ts`를 통해 백엔드만 호출합니다. 저장소 안의 Expo 서버(`app/api/dev/`, `server/`)에는 피부 분석 연구용 개발 도구만 남아 있고, 운영 환경에서는 차단됩니다.

## 저장소 구성

관리자 웹은 `admin/`의 독립 Vite·React 앱이다. `src/App.tsx`·`pages/` → `src/api/client.ts`·`types.ts` 계층으로 `/api/admin/*`를 호출한다. 모바일 코드·backend·research를 import하지 않는다. 루트 tsconfig·ESLint에서 제외하며 루트 Jest의 기존 `__tests__/` roots로 격리한다. 자체 TypeScript·ESLint·Vitest 설정을 쓴다. [ADR-0013](adr/0013-admin-web.md)을 따른다.

관리자 백엔드는 `routers/admin.py` → `services/admin_service.py`, `admin_auth_service.py`, `inventory_service.py` → `repositories/admin_repository.py`, `inventory_repository.py` 및 `clients/toss_client.py` → 모델·스키마·core 순서다. `core/auth.py`의 토큰 검증을 재사용하되 직원 DB 조회는 서비스에 둔다. `ADMIN_ENABLED=false`는 관리자 API를 끈다. 새 서버 배포 전 확장 migration 적용은 필요하다.

| 영역 | 위치 | 역할 |
| --- | --- | --- |
| 앱 | `app/`, `components/`, `hooks/`, `lib/`, `store/`, `constants/`, `types/` | Expo Go·웹에서 도는 클라이언트 |
| 백엔드 | `backend/api`, `backend/chatbot` | 운영 API ([백엔드](#백엔드) 절) |
| 인프라 | `infra/` | Compose, Helm, Argo CD ([`DEPLOYMENT.md`](DEPLOYMENT.md)) |
| 피부 분석 연구 | `ml/`, `reports/skin-analysis/`, `server/nia/`, `server/acne/` | 모델 학습·평가 ([개발 전용 도구](#개발-전용-도구-피부-분석-연구) 절) |

앱과 백엔드는 HTTP(`/api/*`)로만 통신합니다. 주고받는 데이터 형태는 앱의 `types/`에 정의하고, 백엔드는 같은 형태의 Pydantic 스키마로 응답합니다. 각 쪽은 레이어로 나뉘며 **위 레이어는 아래 레이어만 import합니다.**

## 피부 분석 개인정보 처리

앱의 피부 분석은 기기 내에서 실행하며 서버 모드 설정과 GPU 서버 인증을 사용하지 않습니다.
사진·영상·ROI·텐서는 기기 밖으로 보내지 않습니다. 기존 서버 분석 기록은 읽을 수 있지만
새 분석은 기기 내 결과만 받습니다. 연구용 서버 코드는 앱 분석 흐름과 별도로 남아 있습니다.

## 클라이언트 레이어

### 기기 내 피부 분석

피부 정보 등록은 마이페이지 → `app/skin-analysis.tsx` → 전용 훅 →
`lib/skinAnalysis.ts`의 실행 환경 선택 → `modules/skin-analysis/` 순서로 호출합니다.
모듈은 상위 앱 레이어를 import하지 않으며 TypeScript 레이어 경계를 린트로 검사합니다.
기기 내 분석은 `EXPO_PUBLIC_ENABLE_SKIN_ANALYSIS=1`에서 활성화합니다. 이전 서버 모드 환경 변수는 무시합니다.
모델은 루트 환경 설정의 `SKIN_ANALYSIS_MODEL`로 선택합니다(`skin-analysis-v4` / `skin-analysis-v4.1`, 기본 v4). `npm run skin:prepare`는 선택한 모델만 준비하며, 다른 버전을 처음 선택할 때는 해당 가중치로 다시 준비해야 합니다. 이미 준비한 버전은 Expo Go에서 개발 서버 재시작과 앱 새로고침으로 전환됩니다. v4.1은 Web과 Android 네이티브(`SkinEngine`) 모두에서 전체 이미지의 여드름 점수(`ldl_score`, 224×224)를 추가합니다.
모바일 Expo Go에서는 `components/skin/SkinCamera.tsx`의 WebView를 통해
`modules/skin-analysis/web/`의 카메라·자동 촬영·ONNX Runtime Web CPU 추론을 실행합니다.
브라우저 런타임은 상위 앱 코드를 import하지 않습니다. 촬영 사진·얼굴 윤곽·입력 영역은 결과 화면 표시를 위해 제한된 청크로 앱 메모리에만 전달합니다.
`scripts/skin-web-middleware.cjs`는 Metro 개발 서버에서 검증 자산과 웹 실행 코드의
명시된 파일만 GET/HEAD로 제공합니다. 사진 업로드나 서버 추론을 수행하지 않습니다.
웹 JPEG 코덱은 원본과 픽셀 단위로 일치하지 않아 별도 실험 전처리 버전으로 기록합니다.
WebView에서는 PSS를 측정할 수 없어 null을 저장하며 모델 전송 시간과 추론 시간을 구분합니다.
앱의 다른 화면과 기존 AR 렌더러는 기존 구조를 유지합니다.

기본 모델은 skin-analysis-v4의 모공·색소침착·주름 이진 분류와 피부타입 분류, 총 4개이며 여드름 분석 단계는 실행하지 않습니다. ROI 전처리(Unsharp 75%·Contrast 1.4)는 ONNX에 한 번 포함하고, 이진 sigmoid 점수 0.5 이상을 유의로 판정합니다. v4는 등급을 생성하지 않으며 원본 학습 등급 0~2가 양호, 3 이상이 유의인 모델입니다. 피부타입은 이마·양 볼 softmax 평균과 저장 프로필 버전별 설문 보정 정책을 보고서·추천에 동일하게 반영합니다. 이전 저장 결과는 기존 해석으로 유지합니다.
Android 전용 빌드에서는 네이티브 CameraX·ML Kit로 자동 촬영하고 ONNX Runtime CPU로 4개 모델을 순차 실행합니다.
촬영 JPEG는 네이티브 메모리에서 처리하며, 결과 화면의 임시 미리보기만 앱 메모리로 전달합니다.
Expo Go에서는 사진을 분석 후 결과 화면까지 기기 메모리에서만 임시로 보관하고, 화면 이탈·취소 시 참조를 지웁니다. 사진·ROI·텐서는 서버에 전송하거나 영구 저장하지 않습니다. Android 네이티브 실험 빌드도 같은 조건으로 임시 사진과 ML Kit 얼굴 윤곽을 앱 메모리에 전달합니다.
숫자 결과와 설문은 `skinProfileStore`를 통해 저장하며, AsyncStorage 쓰기의 성공을
확인한 뒤 완료를 표시합니다. 측정 기록도 기기에만 저장하고 숫자 메타데이터만 공유합니다.
네이티브 모듈은 Expo 자동 연결로 포함되며 루트 `android/`·`ios/`를 직접 수정하지 않습니다.
실행·측정 절차와 제한은 [모바일 피부 분석](../reports/skin-analysis/mobile-analysis.md)을 참고합니다.

피부 모델 연구 환경은 운영 흐름과 별도로 관리합니다. `ml/src/`에는 학습·평가 코드,
`ml/configs/`에는 설정, `ml/tests/`에는 자동 테스트를 두고, 실행 방법과 결과 요약은
[`reports/skin-analysis/`](../reports/skin-analysis/README.md)에 모읍니다. 가중치·원본 데이터·
개별 표본 결과는 Git에서 제외합니다. 향후 LLM 외부 호출과 서비스 조합은 기존
`server/clients/`·`server/services/` 레이어를 따릅니다.

피부 결과 화면은 `/api/recommendations/skincare/v4`에서 `recommend-v3`의 규칙 기반 종합 추천을 받습니다.
피부 타입·고민·설문에서 도출한 자극 신호와 사용 가능한 분석 점수를 보내면, 서버는 발행된
CosIng 성분 매핑으로 제품 후보를 찾습니다. 순위에는 경험적 베이즈 보정 별점과 응답 적합도를
사용합니다. 계산과 입력 계약은 [기초 화장품 추천](skincare-recommendations.md)을 따릅니다.
수집에 동의한 회원의 TOP 10 노출과 장바구니·결제 전환은 [피부 추천 이력](recommendation-v2-feedback-erd.md#현재-v3-피부-추천의-전환-측정)에 연결합니다.
AR과 피부 분석 추천을 한 릴리스로 묶은 결정과 V1·V2에서 이어진 변경은 [recommend-v3 개발 이력](recommend-v3.md)을 참고합니다.

로컬 NIA 연구 도구의 화면은 `app/dev/nia.tsx`, 사진 분석·결과 요청 훅은 `hooks/useNia*.ts`,
표현 컴포넌트는 `components/nia/`에 둡니다. 컴포넌트는 화면에서 결과와 동작을 props로
받으며 `lib/nia`를 직접 호출하지 않습니다. 이 경계를 린트로 검사합니다. 개발 API는
`server/services/niaEvaluationService.ts`를 통해 로컬 Python 평가 프로세스에 연결하며,
production/test/미지정 환경에서는 차단합니다. Python 코드는 `server/nia/`·`server/acne/`에
있습니다. 이 도구는 운영 앱의 얼굴 영상 비전송 정책을 변경하지 않습니다.

```
app/ (화면, app/api 제외)     화면 조립, 네비게이션, 훅 호출
  ↓
hooks/                        여러 데이터 소스를 화면용으로 조합하는 훅 (예: 장바구니 + 제품 조회)
components/                   UI 컴포넌트
  ↓
lib/ · store/                 서버 상태(lib/queries), HTTP(lib/api), i18n, 포맷, 기기 저장, 클라이언트 상태(Zustand)
  ↓
constants/ · types/           테마, 정적 상수, 공용 타입
```

| 폴더 | import 가능 | 금지 |
| --- | --- | --- |
| `app/` 화면 | `hooks`, `components`, `lib`, `store`, `constants`, `types` | `server` |
| `hooks/` | `lib`, `store`, `types` | `app`, `components` |
| `components/` | `components/ui`, 같은 폴더 내부, `lib`, `store`, `constants`, `types` | `app`, `hooks`, `lib/queries`, `lib/nia`, `server` |
| `components/ui/` | 같은 폴더 내부, `lib/i18n`, `lib/format`, `lib/api`(에러 타입), `constants`, `types` | 위 금지 항목 + `store`, 다른 `components/` 폴더 |
| `lib/`, `store/` | 서로, `types` | `app`, `hooks`, `components`, `server` |
| `constants/`, `types/` | 외부 패키지만 | 프로젝트 내부 전부 |

- **데이터 조회는 화면이나 `hooks/`에서만** 합니다. 컴포넌트는 props로 데이터를 받습니다.
- 서버에서 오는 데이터는 react-query(`lib/queries.ts`), 기기에만 있는 상태는 Zustand(`store/`)가 맡습니다. 같은 데이터를 두 곳에 두지 않습니다.
- `components/ui/`는 어느 화면에서나 쓸 수 있는 범용 컴포넌트입니다. 특정 기능의 상태를 읽어야 하면 `components/<기능>/`에 둡니다.

### 백엔드 주소와 로그인

- `lib/api.ts`가 모든 요청의 기준 주소를 정합니다. `EXPO_PUBLIC_API_BASE_URL`(공개 값)이 있으면 그 주소를 쓰고, 없으면 개발 중에는 Metro를 띄운 PC의 게이트웨이(`http://<PC IP>:8080`)로 보냅니다. 그래서 휴대폰의 Expo Go도 따로 설정하지 않고 로컬 백엔드에 붙습니다. 앱을 빌드할 때는 EAS 환경 변수로 운영 주소를 넣습니다.
- 로그인은 Supabase Auth를 씁니다. 앱은 `lib/auth`에서 로그인하고 세션을 기기에 저장하며, `lib/api.ts`가 요청마다 액세스 토큰(JWT)을 붙입니다. 백엔드는 `app/core/auth.py`에서 토큰을 검증합니다([ADR-0005](adr/0005-supabase-auth-jwks.md)). Supabase Project URL과 publishable 키는 공개용이라 `EXPO_PUBLIC_`로 앱에 넣지만, secret 키는 넣지 않습니다. secret 키는 회원 탈퇴(`DELETE /api/me`)를 위해 `backend/api`의 `clients/supabase_admin_client.py`만 읽습니다([ADR-0010](adr/0010-account-deletion-secret-key.md)).
- 가입할 때 약관 동의를 받고 `POST /api/me/terms`로 `members` 표에 버전과 시각을 남깁니다. Google 첫 로그인처럼 동의 기록이 없거나 약관 버전이 바뀌면 `hooks/useTermsConsent.ts`가 `app/terms-consent.tsx`로 보냅니다. 약관 버전은 `constants/legal.ts`와 `backend/api`의 `member_service.py`에서 같이 올립니다.
- API 키(네이버, YouTube, LLM)는 백엔드의 `clients/`에서만 읽습니다. 앱 번들에는 들어가지 않습니다.

## 개발 전용 도구 (피부 분석 연구)

피부 추천의 과거 비교 실험과 그 결과는 [V1·V2 비교 기록](recommendation-v2-comparison.md)에 남겼습니다.
백엔드 `recommendation` 의존성 그룹의 CatBoost와 Optuna는 [AR 팔레트 모델](ar-recommendation-mlops-v1.0.md)에 사용합니다.

피부 모델 연구 환경은 운영 흐름과 별도로 관리합니다. `ml/src/`에는 학습·평가 코드,
`ml/configs/`에는 설정, `ml/tests/`에는 자동 테스트를 두고, 실행 방법과 결과 요약은
[`reports/skin-analysis/`](../reports/skin-analysis/README.md)에 모읍니다. 가중치·원본 데이터·
개별 표본 결과는 Git에서 제외합니다. 운영 기능으로 만들 때는 [백엔드](#백엔드) 레이어를 따릅니다.

로컬 NIA 연구 도구의 화면은 `app/dev/nia.tsx`, 사진 분석·결과 요청 훅은 `hooks/useNia*.ts`,
표현 컴포넌트는 `components/nia/`에 둡니다. 컴포넌트는 화면에서 결과와 동작을 props로
받으며 `lib/nia`를 직접 호출하지 않습니다. 이 경계를 린트로 검사합니다. 개발 API
(`app/api/dev/nia/`)는 `server/services/niaEvaluationService.ts`를 통해 로컬 Python 평가
프로세스에 연결하며, production/test/미지정 환경에서는 차단합니다. Python 코드는
`server/nia/`·`server/acne/`에 있습니다. 이 도구는 운영 앱의 얼굴 영상 비전송 정책을 변경하지 않습니다.

| 폴더 | import 가능 | 금지 |
| --- | --- | --- |
| `app/api/dev/` | `server/services`, `server/lib`, `types` | 클라이언트 코드 |
| `server/services/` | `server/lib`, `types` | 클라이언트 코드 |
| `server/lib/` | `types` | `server` 내 다른 레이어, 클라이언트 코드 |

## 린트로 강제하기

위 규칙은 `eslint.config.js`의 `no-restricted-imports`로 검사하므로, 위반하면 `npm run lint`가 실패합니다.

- 다른 폴더를 import할 때는 `@/` 별칭을 씁니다 (`@/server/lib/http`). `../`로 시작하는 상대 경로는 금지입니다. 상대 경로를 쓰면 린트 패턴이 어느 레이어인지 알 수 없기 때문입니다.
- 같은 폴더 안에서는 `./`를 써도 됩니다.
- 규칙을 바꿀 때는 이 문서와 `eslint.config.js`를 함께 고칩니다.
- 백엔드는 같은 규칙을 import-linter로 검사합니다(`backend/*/pyproject.toml`의 `[tool.importlinter]`, `uv run lint-imports`). CI에서 위반하면 실패합니다.

## 새 기능을 넣을 때

예를 들어 로그인을 구현한다면 다음 순서로 위치를 정합니다.

1. 주고받는 형태를 `types/index.ts`에 정의합니다. 백엔드가 생기면 백엔드의 OpenAPI 스펙에서 생성합니다.
2. 서버: 새 기능은 백엔드에 만듭니다. `backend/api`(또는 챗봇 기능이면 `backend/chatbot`)의 `schemas/` → `routers/` → `services/` → `repositories/` 또는 `clients/` 순서입니다. 백엔드 응답 형태는 `types/index.ts`와 같은 camelCase JSON입니다.
3. 클라이언트: HTTP 호출과 훅은 `lib/`, 로그인 상태처럼 기기에 남길 값은 `store/`, 화면은 `app/login.tsx`
4. UI 문구는 `lib/i18n`의 네 사전(`en`, `ko`, `ja`, `zh`)에 모두 추가합니다.

## 백엔드

`backend/`에는 서비스 두 개가 있습니다. 각각 독립된 uv 프로젝트이고, Docker 이미지와 배포 단위도 따로입니다.

| 서비스 | 맡는 것 | 데이터 | 외부 호출 |
| --- | --- | --- | --- |
| `backend/api` | 카탈로그(제품·셰이드·룩·매장), 온라인 판매처·제품 이미지, 튜토리얼 검색, 셰이드 추천(CIEDE2000 ΔE), 피부 고민 기반 케어 추천(`/api/recommendations/skin`), 회원(`/api/me`: 약관 동의, 탈퇴) | PostgreSQL(원본), Redis(캐시·레이트 리밋) | 네이버 검색 API, YouTube Data API, Supabase Auth(토큰 검증, 계정 삭제) |
| `backend/chatbot` | 챗봇(`/api/chat`), 기존 카탈로그 동기화 잡, G7 대화 저장 기반 | G7 전용 PostgreSQL DB(비활성), Neo4j(기존 사본), Redis(레이트 리밋) | LLM API, `api` 서비스 |

서비스를 둘로 나눈 이유는 [ADR-0001](adr/0001-two-backend-services.md)에 있습니다. LLM 호출은 느리고 비용이 들어서 따로 확장하고 따로 제한해야 합니다. 챗봇 장애가 쇼핑 기능으로 번지지 않아야 하고, LLM 키는 챗봇 Pod에만 있어야 합니다.

### 기술 스택

| 영역 | 선택 |
| --- | --- |
| 언어 | Python 3.12 (`.python-version`으로 고정) |
| 패키지·환경 관리 | uv (`pyproject.toml` + `uv.lock`, 둘 다 커밋) |
| 프레임워크 | FastAPI + Pydantic |
| 원본 DB | PostgreSQL 17, 접근은 SQLAlchemy 2(async, asyncpg), 스키마 변경은 Alembic |
| 검색 | PostgreSQL `pg_trgm` GIN 인덱스 (`products.search_text`) |
| 캐시·레이트 리밋 | Redis (없으면 캐시 없이 동작, 레이트 리밋은 프로세스 메모리) |
| 챗봇 기존 그래프 DB | Neo4j 5, 공식 `neo4j` Python 드라이버 (ADR-0012에 따라 교체 대상) |
| 인증 | Supabase Auth 토큰을 JWKS로 로컬 검증 ([ADR-0005](adr/0005-supabase-auth-jwks.md)) |
| 테스트 | pytest (단위 테스트는 가짜 저장소, PostgreSQL 통합 테스트는 CI) |
| 린트·레이어 강제 | ruff, import-linter |
| 배포 | Docker 이미지(비루트, 읽기 전용 파일시스템) → Helm → Argo CD |

- 패키지는 `uv add <패키지>`로만 추가합니다. `pip install`로 따로 설치하면 `uv.lock`과 실제 환경이 어긋납니다.
- 실행은 `uv run`을 붙입니다 (`uv run uvicorn app.main:app --reload`, `uv run alembic upgrade head`, `uv run pytest`).

### 레이어

두 서비스 모두 같은 구조이고, import-linter 계약으로 강제합니다.

```text
backend/<service>/
  pyproject.toml · uv.lock · .python-version · Dockerfile · .env.example
  alembic/                 서비스별 독립 마이그레이션
  seed/catalog.json        카탈로그 시드, types/index.ts의 Product·CelebLook·Store 형태 (api만)
  app/
    main.py                앱 조립: 미들웨어, 에러 핸들러, 라우터
    jobs/                  일회성 실행 진입점 (seed_catalog, sync_graph)
    routers/               요청 검증·상태 코드·응답
    services/              비즈니스 로직
    repositories/          DB 접근
    clients/               외부 API 호출, 키는 여기서만 (naver, youtube, llm, catalog)
    models/                각 서비스가 소유한 PostgreSQL 테이블
    schemas/               Pydantic 요청·응답 형태
    core/                  설정, DB·Redis 연결, 인증, 에러, 로깅, 레이트 리밋
  tests/
```

| 레이어 | import 가능 | 금지 |
| --- | --- | --- |
| `main`, `jobs/` | `routers`, `services`, `schemas`, `core` | `repositories`, `clients`, `models` |
| `routers/` | `services`, `schemas`, `core` | `repositories`, `clients`, `models` |
| `services/` | `repositories`, `clients`, `schemas`, `core` | 위 레이어 |
| `repositories/`, `clients/` | `models`, `schemas`, `core` | 서로, 위 레이어 |
| `models/` | `core` | 위 레이어 |
| `schemas/` | `core` | 위 레이어 |
| `core/` | 외부 패키지만 | 프로젝트 내부 전부 |

- 서비스는 FastAPI 의존성 함수(`get_catalog_service` 등)로 만들어집니다. 테스트는 이 함수를 가짜 저장소를 쓰는 서비스로 바꿔 끼웁니다.
- 리포지토리는 ORM 객체가 아니라 `schemas`의 Pydantic 모델을 돌려줍니다. 비동기 세션의 지연 로딩 문제가 서비스까지 번지지 않게 하기 위해서입니다.
- `clients/` 모듈끼리는 서로 import할 수 없습니다(independence 계약).
- 시드 데이터는 DB에 넣기 전에 `validate_catalog`가 검사합니다. id 중복, 빈 한국어 이름, 0원 가격, 셰이드 없는 체험 제품, 룩이 참조하는 제품·셰이드, 매장 좌표가 대상이고, 이후 크롤링 데이터도 같은 검사를 거칩니다.

### API 계약

응답 형태는 앱의 `types/index.ts`와 같습니다. 예전 Expo API 라우트와 경로·JSON이 같아서, 앱은 기준 주소만 바꿔 백엔드로 옮겨 왔습니다.

| 경로 | 서비스 | 비고 |
| --- | --- | --- |
| `GET /api/products?q=&category=&ids=&concerns=` | api | `{ products }`, 5분 캐시, 네이버 이미지로 보강. `concerns`는 피부 고민 코드 → 케어 태그(`catalog_service.CONCERN_TAGS`) |
| `GET /api/discovery/product-order?preview=true` | api | `{ hot, makeup, skincare, newArrivals }`, 올리브영 등록일과 최신 리뷰로 정렬한 상품 ID. `preview=true`는 각 목록의 앞 8개 |
| `GET /api/products/{id}` | api | `{ product }` |
| `GET /api/products/{id}/offers` | api | `{ configured, offers }`, 네이버 쇼핑 판매처·최저가 (6시간 캐시) |
| `GET /api/youtube/search?q=&max=` | api | `{ configured, videos }`, IP당 분당 20회, 12시간 캐시 |
| `GET /api/looks`, `GET /api/looks/{id}` | api | `{ looks }`, `{ look, products }` |
| `GET /api/stores` | api | 픽업 가능 매장만 |
| `GET /api/me` | api | 로그인 필요, `{ user, terms: { version, agreedVersion, agreedAt } }` |
| `POST /api/me/terms` | api | 로그인 필요, `{ version }`이 현재 약관과 다르면 `409 terms_outdated` |
| `DELETE /api/me` | api | 로그인 필요, Supabase 계정과 동의 기록 삭제 후 204. 주문은 보관. secret 키가 없으면 `503 account_deletion_unavailable` |
| `POST /api/shades/recommend` | api | `{ skin: { ita?, mst, undertone }, limit }` → ΔE 순위 |
| `GET /api/shades/similar?productId=&shadeId=&limit=` | api | 같은 부위 셰이드를 공식 색상 ΔE 순으로 `{ source, matches[{ reasons }], products }`. AR 화면 영상·강도는 쓰지 않음 |
| `POST /api/chat` | chatbot | 로그인 필요, 사용자당 분당 10회 |
| `GET /api/health` | api | `{ ok, integrations: { youtube, naverShopping } }`, 배포 후 외부 API 키 확인용 |
| `GET /healthz`, `GET /readyz` | 둘 다 | Gateway로 노출하지 않음 (쿠버네티스 프로브용) |

- 네이버·YouTube 키가 없으면 해당 기능만 꺼집니다(`configured: false`, 이미지는 원래 값). 외부 API 장애는 `502 upstream_error`입니다.

- JSON 키는 camelCase이고(`priceKRW`, `nameKo`), TS의 선택 필드(`shadeId?`, `phone?`)는 값이 없으면 키를 빼고 보냅니다.
- 에러는 항상 `{ error, code }`(`ApiErrorBody`) 형태입니다. 잘못된 요청은 `400 invalid_request`입니다.
- 개발 환경에서는 `/api/docs`에서 OpenAPI 문서를 볼 수 있습니다. 운영에서는 꺼져 있습니다.

### PostgreSQL과 Neo4j

| DB | 담는 것 | 접근 |
| --- | --- | --- |
| PostgreSQL (원본) | 제품, 셰이드, 룩, 룩 구성, 매장 | `api`의 `catalog_repository`만 |
| PostgreSQL (G7 전용 DB) | 챗봇 대화·메시지·요청·동의 기억·Checkpoint | 챗봇 전용 역할·저장소; 운영 비활성 |
| Neo4j (사본) | `(:Product)-[:HAS_SHADE\|CONTAINS\|TAGGED]->`, `(:Look)-[:USES]->(:Product)` | `chatbot`의 `graph_repository`만 |

1. 데이터 추가와 수정은 **PostgreSQL에서만** 합니다(`seed_catalog` 잡 또는 이후 관리 API). Neo4j에 직접 쓰지 않습니다.
2. Neo4j는 `sync_graph` 잡이 `api`의 `GET /api/products`, `GET /api/looks`를 읽어 **한 방향으로만** 채웁니다. 쓰기는 트랜잭션 하나로 이뤄져서, 읽는 쪽은 이전 그래프나 새 그래프 중 하나만 봅니다.
3. 기존 잡은 30분마다(CronJob) 돌고, 배포 직후에도 한 번 돕니다. 이 Neo4j 전제는 [ADR-0012](adr/0012-pgvector-instead-of-neo4j.md)로 대체됐지만 기존 코드·인프라 전환은 별도 작업입니다. G7의 개인 대화 DB는 Catalog DB와 분리하며 Catalog 직접 조회에 쓰지 않습니다.

### 운영 원칙

- **마이그레이션**: `api` Pod의 initContainer가 `alembic upgrade head`를 실행하고, PostgreSQL advisory lock으로 한 번에 한 Pod만 적용합니다. 롤링 배포 중에는 이전 버전 Pod도 함께 돌기 때문에, 스키마 변경은 확장 → 코드 배포 → 정리 순서로 나눕니다(컬럼 삭제와 이름 변경은 별도 PR). CI는 `alembic check`로 모델과 마이그레이션이 어긋나지 않았는지 확인합니다.
- **헬스 체크**: `/healthz`(liveness)는 의존성을 보지 않습니다. DB 장애로 Pod가 재시작되는 연쇄 장애를 막기 위해서입니다. `/readyz`(readiness)는 DB와 Redis에 연결되는지 보고, 실패하면 Gateway가 그 Pod로 트래픽을 보내지 않습니다.
- **로그**: 한 줄에 JSON 하나이고, 요청마다 `X-Request-ID`를 받거나 만들어 응답과 로그에 남깁니다. 챗봇은 질문 내용을 로그에 남기지 않습니다.
- **장애 격리**: Redis 장애는 캐시 미스로 처리하고(api), 레이트 리밋은 통과시킵니다(chatbot). LLM 장애는 `502 upstream_error`, 키나 모델이 설정되지 않았으면 `503 chatbot_unavailable`입니다.
- **개인정보**: AR 영상과 분석용 얼굴 이미지는 기기 내에서만 처리합니다. 셰이드 추천과 챗봇은 기기에서 추정한 수치만 받습니다. 룩 커뮤니티는 사용자가 작성 화면에서 갤러리 사진을 직접 고르고 공개에 동의한 경우에만 그 사진을 받습니다.

룩 커뮤니티는 `/api/look-community`에서 게시와 추천·신고를 처리합니다. 사진 메타데이터를 제거하고 JPEG로 다시 인코딩한 뒤 게시물과 같은 PostgreSQL 트랜잭션에 저장합니다. 관리자 숨김은 공개 피드·상세·사진 요청에 적용되며, 게시물이나 회원 레코드를 삭제하면 연결된 사진·추천·신고도 삭제됩니다. 스키마는 Alembic `0041`로 관리합니다.

### 옮기는 순서

1. **1단계 (완료)**: 백엔드 두 서비스, PostgreSQL 스키마, 셰이드 추천, Compose·Helm·CI를 갖췄습니다.
2. **2단계 (완료)**: 네이버·YouTube 연동을 `backend/api`로 옮기고, 앱의 `lib/api.ts`가 백엔드를 호출하게 바꿨습니다. 예전 Expo API 라우트와 `server/`의 운영 코드, `data/catalog`를 삭제했습니다. 카탈로그 데이터는 이제 `backend/api/seed/catalog.json` → PostgreSQL로 들어갑니다(크롤링 데이터 연동은 담당 팀원과 형식을 정한 뒤 진행). 챗봇과 셰이드 추천 화면 연결은 기능 개발에서 합니다.
3. **3단계**: 앱 타입을 백엔드 OpenAPI 스펙에서 생성하고(`openapi-typescript` → `types/`), Langfuse로 LLM 호출을 추적하고 평가합니다 ([ADR-0007](adr/0007-observability.md)).

### 남은 결정

| 항목 | 현재 결정 | 바꿀 조건 |
| --- | --- | --- |
| 개발 서버 | Render + Supabase는 보조. 용량 한계 이후에는 덤프·로컬 DB로 개발 ([ADR-0009](adr/0009-render-dev-environment.md), [ADR-0011](adr/0011-production-cutover.md)) | 운영 Gateway가 안정되면 팀 공용은 운영 API로 모은다 |
| 운영 배포처 | AWS EKS (서울 리전, Terraform) + Argo CD + GHCR + Envoy Gateway ([ADR-0008](adr/0008-aws-environments.md), [ADR-0011](adr/0011-production-cutover.md)) | 확정 |
| 운영 데이터 저장소 | RDS PostgreSQL(공용 원본), ElastiCache, Neo4j AuraDB, S3(백업·에셋) | 초기 적재는 덤프 복원 후 시드 보정 ([ADR-0011](adr/0011-production-cutover.md)) |
| 카탈로그 데이터 | Git `seed/catalog.json`이 배포 기준. 운영 컷오버 시 덤프와 맞춘 뒤 시드로 보정 ([`DATA.md`](DATA.md)) | 크롤링 데이터가 파일 하나로 감당하기 어려워지면 가져오기 방식을 바꿉니다 |
| 운영 1차 부가 | pause/resume 런북, gitleaks CI, 배포 경로 검증 ([ADR-0011](adr/0011-production-cutover.md)) | 관측(Prometheus·Grafana)·Langfuse는 2차 ([ADR-0007](adr/0007-observability.md)) |
| 챗봇 LLM | OpenAI 호환 API, 모델은 `LLM_MODEL`로 지정 | 모델 선정은 평가 세트를 만든 뒤에 합니다 |
| 챗봇 대화 기록 | 저장하지 않음 | 저장하려면 보관 기간과 동의 절차를 먼저 정합니다 |
| GPU 추론 서버 | 운영 경로에 두지 않음(AR·피부분석은 기기 내) | 배치·연구 전용으로 범위가 정해질 때만 별도 검토 |


새 기초 추천의 파생 입력·검수 데이터 발행·추적 계약은 [기초 추천 v1](skincare-recommendations.md)을 따른다.
