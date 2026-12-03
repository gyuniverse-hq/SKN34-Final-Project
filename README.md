# VISHUE

### 피부 분석부터 AR 메이크업, 제품 추천까지 한 번에 해 주는 K-뷰티 플랫폼

**Vision + Hue** — SNS에서 발견한 K-뷰티를 *내 피부*에서 이해하고, *내 얼굴*에서 확인한 뒤, *실제 제품*으로 고르게 합니다.

![Expo SDK 58.0.20](https://img.shields.io/badge/Expo_SDK-58.0.20-000020?style=flat&logo=expo&logoColor=white)
![React Native 0.88.0](https://img.shields.io/badge/React_Native-0.88.0-20232A?style=flat&logo=react&logoColor=white)
![TypeScript 6.0.3](https://img.shields.io/badge/TypeScript-6.0.3-3178C6?style=flat&logo=typescript&logoColor=white)
![FastAPI 0.161.1](https://img.shields.io/badge/FastAPI-0.161.1-007A70?style=flat&logo=fastapi&logoColor=white)
![PostgreSQL 17](https://img.shields.io/badge/PostgreSQL-17-416589?style=flat&logo=postgresql&logoColor=white)
![Amazon EKS Kubernetes 1.34](https://img.shields.io/badge/Amazon_EKS-Kubernetes_1.34-28476C?style=flat&logo=kubernetes&logoColor=white)

**SK Networks Family AI Camp 34기 · 최종 프로젝트**

---

## 목차

1. [팀 소개](#1-팀-소개)
2. [프로젝트 소개](#2-프로젝트-소개)
3. [핵심 기능](#3-핵심-기능)
4. [구현 화면](#4-구현-화면)
5. [기술 스택](#5-기술-스택)
6. [디렉터리 구조](#6-디렉터리-구조)
7. [아키텍처](#7-아키텍처)
8. [데이터와 지표](#8-데이터와-지표)
9. [로컬 실행](#9-로컬-실행)
10. [문서](#10-문서)

---

## 1. 팀 소개

| 이름      | 역할                    | 주요 담당                              | GitHub                                           |
| ------- | --------------------- | ---------------------------------- | ------------------------------------------------ |
| **김대호** | PM · System Architect | 서비스 구조, 백엔드·인프라, AR 품질, 통합·리뷰      | [@jjhok6389](https://github.com/jjhok6389)       |
| **이홍규** | LLM Engineer          | 기획·여정, 챗봇 Supervisor, 성분 상담 | [@4hglee-ops](https://github.com/4hglee-ops)     |
| **황호순** | APM · ML Engineer     | 피부 분석 서비스, 추천 시스템과 MLOps 구축, <br>음성 AR제어 툴 제작, UI/UX     | [@Amber8800](https://github.com/Amber8800)       |
| **김현지** | Data Engineer         | DB스키마 설계, 올리브영·식약처·AI-Hub 적재, <br>성분 매칭, 카탈로그 | [@HJK013](https://github.com/HJK013)             |
| **전진영** | AR Engineer           | AR 렌더러, 제형·조명·가림, 오프라인 평가          | [@msi67811-jpg](https://github.com/msi67811-jpg) |

저장소: [gyuniverse-hq/SKN34-Final-Project](https://github.com/gyuniverse-hq/SKN34-Final-Project) · 협업 규칙 [`CONTRIBUTING.md`](CONTRIBUTING.md)

---

## 2. 프로젝트 소개

K-뷰티는 SNS로 **쉽게 발견**되지만, “내 피부에 맞는지 / 무엇을 살지 / 사면 만족할지”는 알기 어렵습니다. VISHUE는 이 **발견 이후의 불확실성**을 줄이기 위해, 피부 이해 → 제품·성분 확인 → AR 체험 → 선택·구매를 **한 경험**으로 이었습니다.

> **설계 원칙**
>
> 1. **얼굴 영상·사진은 기기 밖으로 나가지 않습니다.** AR·피부 분석은 온디바이스, 서버에는 ITA°·MST·언더톤 등 파생 수치만 보냅니다.
> 2. **보정하지 않습니다.** 미화 필터 없이, 카메라에 찍힌 주름·명암 위에 제품 색만 올립니다.
> 3. **색과 상품 사실은 AI가 지어내지 않습니다.** LLM은 의도 해석에만 쓰고, 색(CIEDE2000)·카탈로그는 결정적 로직과 DB에서 가져옵니다.

| 소비자 장벽 | VISHUE의 접근 |
|---|---|
| 유행 제품이 **내 피부**에도 맞을까? | 기기 내 피부 분석 + 설문 보정 + 기초 추천 |
| **어떤 제품**을 골라야 할까? | 카탈로그·성분 매핑 + 상담 챗봇(근거·미확인 구분) |
| **사기 전에** 만족할지 알 수 있나? | 물리 기반 AR 시착 + 유사 셰이드 + 장바구니·결제 |

---

## 3. 핵심 기능

| 축 | 기능 | 주요 위치 |
|---|---|---|
| **Skin** | 온디바이스 피부 분석, 리포트, 기초화장품 추천 | [분석 화면](app/skin-analysis.tsx) · [분석 모듈](modules/skin-analysis/) · [스킨케어 추천](backend/api/app/services/skincare_service.py) |
| **AR** | 9부위 실시간 가상 메이크업, 조명·가림, 음성·자연어 조정 | [시착 화면](app/%28tabs%29/ar.tsx) · [렌더러](components/ar/faceTrackerHtml.ts) · [음성 조정](hooks/useArVoice.ts) |
| **K-Style** | K-연예인·스타일 영상 큐레이션, 룩 원클릭 시착 | [연예인별 영상](app/celebrities/%5Bid%5D.tsx) · [스타일 룩 상세](app/style-look/%5Bid%5D.tsx) |
| **AI 상담** | 상품·성분 상담, AR 명령 제안과 렌더 ACK | [상담 화면](app/chat.tsx) · [대화 처리](backend/chatbot/app/services/chat_service.py) |
| **Commerce** | 검색·장바구니·유사 셰이드·Toss 테스트 결제·회원 | [상품 검색](app/search.tsx) · [장바구니](app/cart.tsx) · [결제 처리](backend/api/app/services/payment_service.py) |
| **B2B** | 파트너 AR 위젯 문의(소비자 웹) | [파트너 문의 화면](web/src/ArWidgetInquiry.tsx) |

---

## 4. 구현 화면

대표 흐름은 아래와 같습니다. (캡처를 `docs/screenshots/`에 두면 이 절에 바로 붙일 수 있습니다.)

| 화면 | 경로 / 진입 | 하는 일 |
|---|---|---|
| 홈 · 발견 | `(tabs)` 홈 | K-연예인·스타일·룩 탐색 |
| 피부 분석 | 마이페이지 → 피부 정보 | 전면 카메라 → 온디바이스 추론 → 리포트 |
| 검색 · 상품 | 검색 / 상품 상세 | 카탈로그·성분·유사 셰이드 |
| AR 시착 | AR 탭 · 룩/제품에서 진입 | 실시간 메이크업, 전후 비교, 음성 조정 |
| 챗봇 | 상담 화면 | 성분·상품 질문, AR 명령 제안 |
| 장바구니 · 결제 | 장바구니 | 세트 담기, Toss 테스트 결제 |
| 파트너 문의 | 웹 `/partners` | B2B AR 위젯 문의 |

파트너 데모 이미지 예시:

![Partner AR widget demo](web/public/images/partner-widget-demo.png)

---

## 5. 기술 스택

| 영역 | 사용 기술 |
| --- | --- |
| **모바일 앱** | ![Expo SDK 58.0.20](https://img.shields.io/badge/Expo_SDK-58.0.20-000020?style=flat&logo=expo&logoColor=white) ![React Native 0.88.0](https://img.shields.io/badge/React_Native-0.88.0-20232A?style=flat&logo=react&logoColor=white) ![TypeScript 6.0.3](https://img.shields.io/badge/TypeScript-6.0.3-3178C6?style=flat&logo=typescript&logoColor=white) ![Expo Router 58.0.27](https://img.shields.io/badge/Expo_Router-58.0.27-4630EB?style=flat&logo=expo&logoColor=white) |
| **앱 상태 · 다국어** | ![TanStack Query 5.104.3](https://img.shields.io/badge/TanStack_Query-5.104.3-A22D45?style=flat&logo=reactquery&logoColor=white) ![Zustand 5.0.15](https://img.shields.io/badge/Zustand-5.0.15-694A39?style=flat) ![AsyncStorage 2.2.0](https://img.shields.io/badge/AsyncStorage-2.2.0-435568?style=flat) ![i18n EN · KO · JA · ZH](https://img.shields.io/badge/i18n-EN_%C2%B7_KO_%C2%B7_JA_%C2%B7_ZH-475569?style=flat) |
| **웹 · 관리자** | ![Vite 8.3.8](https://img.shields.io/badge/Vite-8.3.8-6546B7?style=flat&logo=vite&logoColor=white) ![React 19.3.1](https://img.shields.io/badge/React-19.3.1-20232A?style=flat&logo=react&logoColor=white) |
| **AR · 색상** | ![MediaPipe Tasks Vision 1.1.1](https://img.shields.io/badge/MediaPipe_Tasks_Vision-1.1.1-007D80?style=flat&logo=mediapipe&logoColor=white) ![WebGL 2 · 1](https://img.shields.io/badge/WebGL-2_%C2%B7_1-990000?style=flat&logo=webgl&logoColor=white) ![CIEDE2000](https://img.shields.io/badge/CIEDE2000-704058?style=flat) |
| **피부 모델 학습 · 추론** | ![PyTorch 2.13.0](https://img.shields.io/badge/PyTorch-2.13.0-AF3624?style=flat&logo=pytorch&logoColor=white) ![ONNX Runtime Web 1.30.0](https://img.shields.io/badge/ONNX_Runtime_Web-1.30.0-454750?style=flat&logo=onnx&logoColor=white) |
| **MLOps · 실험 추적** | [![MLflow Tracking 3.17.2](https://img.shields.io/badge/MLflow_Tracking-3.17.2-165A9E?style=flat&logo=mlflow&logoColor=white)](docs/ar-recommendation-mlops-v1.0.md#mlflow-실행-기록) |
| **백엔드** | ![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?style=flat&logo=python&logoColor=white) ![FastAPI 0.161.1](https://img.shields.io/badge/FastAPI-0.161.1-007A70?style=flat&logo=fastapi&logoColor=white) ![SQLAlchemy API 2.1.6 · Chatbot 2.1.9](https://img.shields.io/badge/SQLAlchemy-API_2.1.6_%C2%B7_Chatbot_2.1.9-8F2D2D?style=flat&logo=sqlalchemy&logoColor=white) ![Alembic 1.20.1](https://img.shields.io/badge/Alembic-1.20.1-465866?style=flat) |
| **백엔드 개발 도구** | ![uv 0.13](https://img.shields.io/badge/uv-0.13-50358A?style=flat&logo=uv&logoColor=white) ![Ruff 0.17.2](https://img.shields.io/badge/Ruff-0.17.2-473D66?style=flat&logo=ruff&logoColor=white) ![import-linter 2.15](https://img.shields.io/badge/import--linter-2.15-48536B?style=flat) |
| **데이터** | ![PostgreSQL 17](https://img.shields.io/badge/PostgreSQL-17-416589?style=flat&logo=postgresql&logoColor=white) ![pgvector 0.8.2](https://img.shields.io/badge/pgvector-0.8.2-416589?style=flat) ![Redis 7.1](https://img.shields.io/badge/Redis-7.1-A52C24?style=flat&logo=redis&logoColor=white) |
| **인증 · 결제** | ![Supabase Auth JS App 2.118.0 · Web 2.119.0](https://img.shields.io/badge/Supabase_Auth_JS-App_2.118.0_%C2%B7_Web_2.119.0-196247?style=flat&logo=supabase&logoColor=white) ![Toss Payments API v1 · test](https://img.shields.io/badge/Toss_Payments_API-v1_%C2%B7_test-155AB0?style=flat) |
| **외부 API** | ![NAVER Shopping API v1](https://img.shields.io/badge/NAVER_Shopping_API-v1-087C41?style=flat&logo=naver&logoColor=white) ![YouTube Data API v3](https://img.shields.io/badge/YouTube_Data_API-v3-AA1111?style=flat&logo=youtube&logoColor=white) ![OpenAI compatible Chat Completions v1](https://img.shields.io/badge/OpenAI_compatible-Chat_Completions_v1-42476A?style=flat) ![Gemini VLM v1beta · batch](https://img.shields.io/badge/Gemini_VLM-v1beta_%C2%B7_batch-475AAC?style=flat&logo=googlegemini&logoColor=white) |
| **컨테이너 · 배포** | ![Docker Compose](https://img.shields.io/badge/Docker_Compose-1268A5?style=flat&logo=docker&logoColor=white) ![Amazon EKS Kubernetes 1.34](https://img.shields.io/badge/Amazon_EKS-Kubernetes_1.34-28476C?style=flat&logo=kubernetes&logoColor=white) ![Helm](https://img.shields.io/badge/Helm-131766?style=flat&logo=helm&logoColor=white) ![Argo CD](https://img.shields.io/badge/Argo_CD-9C4732?style=flat&logo=argo&logoColor=white) |
| **인프라 · CI** | ![Terraform 1.10+](https://img.shields.io/badge/Terraform-1.10%2B-6245A4?style=flat&logo=terraform&logoColor=white) ![GitHub Actions GHCR · ECR](https://img.shields.io/badge/GitHub_Actions-GHCR_%C2%B7_ECR-2059A4?style=flat&logo=githubactions&logoColor=white) |

라이브러리 버전은 각 프로젝트의 잠금 파일 기준입니다. pgvector는 로컬·CI 이미지, Redis와 EKS는 운영 Terraform 설정, Terraform 자체는 최소 요구 버전을 표시했습니다.

---

## 6. 디렉터리 구조

모바일 앱은 저장소 루트에서, 쇼핑·관리자 웹은 `web/`에서 실행합니다.

```text
SKN34-Final-Project/
├── app/                    # Expo Router 화면과 라우트
│   ├── (tabs)/             # 홈 · 룩 탐색 · AR · 쇼핑 · 마이페이지
│   └── api/dev/nia/        # 피부 분석 연구용 API 라우트
├── components/             # 모바일 UI 컴포넌트
│   └── ar/                 # 얼굴 추적과 메이크업 렌더링
├── hooks/                  # 화면별 데이터 조회와 동작
├── lib/                    # API 클라이언트 · 인증 · 다국어 처리
├── store/                  # 장바구니 · 피부 프로필 등 앱 상태
├── types/                  # API 응답과 앱에서 쓰는 공통 타입
├── modules/skin-analysis/  # 기기 내 피부 분석
├── web/                    # 소비자 쇼핑 웹 · 파트너 문의
├── admin/                  # 웹에 포함되는 직원용 관리 화면
├── backend/                # FastAPI 서비스
│   ├── api/                # 카탈로그 · 추천 · 회원 · 결제
│   └── chatbot/            # 제품·성분 상담과 AR 대화 제어
├── scripts/data/           # 제품·성분·영상 데이터 수집과 정제
├── ml/                     # 피부 분석 모델 학습과 평가
├── research/               # AR 렌더링 실험과 품질 평가
├── infra/                  # 로컬 실행과 배포 구성 (Compose · Helm · Argo CD · Terraform)
└── docs/                   # 아키텍처 · 설계 결정 · 배포 가이드
```

레이어 규칙: 위 → 아래만 import. 클라이언트는 ESLint, 백엔드는 import-linter로 CI에서 강제합니다. 자세한 규칙은 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

---

## 7. 아키텍처

![VISHUE System Architecture](docs/architecture/vishue-architecture.png)

```mermaid
flowchart LR
  subgraph Device["기기 · Expo 앱"]
    UI["화면"]
    AR["AR · 피부 분석<br/>온디바이스"]
    API["lib/api.ts"]
    UI --> AR
    UI --> API
  end

  SUPA["Supabase Auth"]

  subgraph K8s["EKS · vishue"]
    GW["Gateway"]
    SVC_API["api"]
    SVC_BOT["chatbot"]
    GW --> SVC_API & SVC_BOT
  end

  PG[("PostgreSQL · pgvector")]
  RD[("Redis")]
  LLM["LLM"]

  API --> GW
  API -.-> SUPA
  SVC_API --> PG & RD
  SVC_BOT -->|카탈로그 HTTP API| SVC_API
  SVC_BOT --> RD & LLM
```

- **단일 진입점:** 앱은 Gateway 주소만 압니다.
- **카탈로그와 지식 검색** — 챗봇은 카탈로그 API로 상품을 조회합니다. 지식 검색을 활성화하면 API가 PostgreSQL의 pgvector로 상담 근거를 찾습니다. 기존 Neo4j 조회·동기화 코드는 로컬 Compose 구성에 남아 있습니다. [지식 저장소 전환 결정](docs/adr/0012-pgvector-instead-of-neo4j.md)
- **장애 격리:** LLM·상담 부하는 챗봇에만. 쇼핑 API와 분리.
- **배포:** `develop` → 검사 → `main` → 이미지(GHCR·ECR) → values 태그 PR → Argo CD.

전체 설명·레이어·ADR은 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md), 배포는 [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md).

---

## 8. 데이터와 지표

### 데이터 규모

| 항목 | 규모 |
|---|---:|
| 앱 서빙 상품 | **7,688** (메이크업 1,983 · 스킨케어 4,919 · 선케어 786) |
| 셰이드 / AR 시착 가능 | 10,160 / **1,308** |
| 성분 매핑 커버리지(상품-성분) | **97.95%** |
| 큐레이션 영상 / 제품 후보 | 107 / 1,617 |

### AR · 피부 (요약)

| 지표 | 결과 |
|---|---|
| 입술 발색 ΔE2000 중앙값 (화장 전후 20쌍) | 7.21 → **3.86** (−46.5%) |
| 고개 2Hz 흔들림 최대 추적 오차 | 20.8px → **2.2px** |
| 블라인드 설문 자연스러움 (5점, 파일럿) | **4.07** |
| 피부 분석 백본 | MobileNetV3-Large × 4 (온디바이스 ONNX) |

> 측정은 PC Headless WebGL 등 통제 조건이며, 스마트폰 카메라 경로와는 다를 수 있습니다. 상세 실험·한계는 [`docs/AR_SPEC.md`](docs/AR_SPEC.md), [`reports/skin-analysis/`](reports/skin-analysis/README.md).

---

## 9. 로컬 실행

```bash
# 앱 (팀 공용 Render API 사용 시 Docker 불필요)
npm install
cp .env.example .env          # EXPO_PUBLIC_API_BASE_URL 등
npx expo start -c             # Expo Go QR · 웹은 w

# 백엔드 전체 (Docker Desktop)
docker compose -f infra/compose/compose.yaml --env-file .env up -d --build
# → http://localhost:8080  ·  API 문서 /api/docs

# 검사
npm run check
cd backend/api && uv run ruff check . && uv run lint-imports && uv run pytest
cd backend/chatbot && uv run ruff check . && uv run lint-imports && uv run pytest
```

| 변수 | 위치 | 용도 |
|---|---|---|
| `EXPO_PUBLIC_API_BASE_URL` | 앱 | 백엔드 주소 |
| `EXPO_PUBLIC_SUPABASE_URL` / `EXPO_PUBLIC_SUPABASE_PUBLISHABLE_KEY` | 앱 | 로그인(공개용) |
| `YOUTUBE_API_KEY` · `NAVER_CLIENT_*` | api | 영상·판매처 |
| `TOSS_*` · `PAYMENT_WEB_BASE_URL` | api | 테스트 결제 |
| `SUPABASE_SECRET_KEY` | api만 | 회원 탈퇴 |
| `LLM_API_KEY` · `LLM_MODEL` | chatbot | 상담 |
| `EXPO_PUBLIC_ENABLE_SKIN_ANALYSIS` · `SKIN_ANALYSIS_MODEL` | 앱 | 피부 분석 |

서버 키에 `EXPO_PUBLIC_`를 붙이지 마세요. `.env`는 커밋하지 않습니다.

---

## 10. 문서

| 문서 | 내용 |
|---|---|
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | 시스템·레이어·개인정보 |
| [`docs/adr/`](docs/adr/README.md) | 아키텍처 결정 기록 |
| [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) | Compose · kind · Render · EKS |
| [`docs/AR_SPEC.md`](docs/AR_SPEC.md) · [`docs/AR_PROGRESS.md`](docs/AR_PROGRESS.md) | AR 명세·진행 |
| [`docs/DATA.md`](docs/DATA.md) | 데이터·카탈로그 |
| [`docs/LAUNCH_CHECKLIST.md`](docs/LAUNCH_CHECKLIST.md) | 출시 점검 |
| [`AGENTS.md`](AGENTS.md) | AI/에이전트용 저장소 규칙 |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | Git · PR 규칙 |

---

**VISHUE** · *See your hue, before you choose.*

본 서비스의 가상 메이크업은 독립 체험이며, 실제 발색은 피부색·조명·화면에 따라 다를 수 있습니다. 브랜드 공식 체험 결과가 아닙니다.
