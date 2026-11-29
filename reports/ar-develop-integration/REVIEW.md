# PR #246 로컬 통합 후보 — 독립 코드 리뷰 안내

작성일: 2026-11-29 (Asia/Seoul). 공유 브랜치: `chore/ar-agent-develop-integration`.

이 문서는 G1~G8 develop과 PR #246의 기존 기능을 통합한 후보의 공유용 요약이다. G9 신규 구현, 최신 develop 추가 병합, PR 생성·변경 또는 배포를 수행한 기록이 아니다. 비공개 원문, 테스트 계정·대화 식별자, 인증 정보, 로컬 사용자 경로 및 원본 대용량 증빙은 포함하지 않는다.

**제품 통합 후보는 `70d0a255`이며, 공유 브랜치에는 그 위에 이 보고서만 담은 문서 커밋 하나가 추가된다.** 실제 서비스 최초 평가는 PASS 2 / FAIL 5 / BLOCKED 5다. 이후 기준선 비교에서 통합 신규 회귀로 확정된 항목은 없었지만, 기존 실패·미확정 원인·실기기 미검증이 남아 있다. 전체 서비스 통과 또는 배포 준비 완료로 해석하지 않는다.

## 1. 고정 기준과 커밋 범위

| 항목 | SHA / 상태 |
|---|---|
| A: 일반 LLM 비교 기준 develop | `1c2e00ab8fd43dce72fd3b782abe289802e76798` |
| B: AR 비교 기준 PR #246 | `2741544f36941958bb408c4ef036feab6eec1583` |
| 공통 조상 A/B | `991dd634dba33b99ceeb1c03de4dd8d921ce07f9` |
| C: 검증한 제품 통합 후보 | `70d0a25562920a6b3b925af7844f6aa1a316c99d` |
| C의 첫 번째 / 두 번째 부모 | B / A |
| C와 A의 이력 차이 | C Ahead 24 / Behind 0 |
| C와 B의 이력 차이 | C Ahead 42 / Behind 0 |
| 공유 문서 커밋 | C 바로 위, 이 파일 하나만 추가. 제품 코드 차이 없음 |
| push 준비 시 원격 develop | `a6657c6d89b201496f01e46e7e06f9054b2b5a86` |
| push 준비 시 원격 PR #246 | B 유지, Draft / open / 미병합 |

커밋 수에는 merge commit이 포함된다. 문서 커밋을 포함한 공유 HEAD의 Ahead 수는 위 제품 후보보다 각각 1개 많다. 새 develop의 PR #310 관리자 챗봇 운영 상태·Langfuse 변경은 이 후보에 추가 통합하지 않았다. 원격 브랜치를 검토할 때 현재 develop과의 차이를 이 고정 A/C 비교와 혼동하지 않는다.

원래 개발 checkout의 변경 상태는 초기와 동일한 Git status 옵션으로 119개(추적 변경 51 / 미추적 항목 68)이며, 정규화 항목 차이는 0이다. 원래 브랜치·HEAD를 유지했다. 폴더 단위 미추적 항목 수와 개별 파일 수는 다르다.

## 2. 통합 변경과 우선 리뷰 지점

PR HEAD에서 독립 worktree·통합 브랜치를 만들고 A를 merge했다. rebase·force push·reset --hard 없이 양쪽 부모 이력을 유지했다. 통합 시 텍스트 충돌은 [chat_service.py](../../backend/chatbot/app/services/chat_service.py)의 `route_intent()` 한 곳이었다.

- PR의 `ar_command`와 AR control 화면을 AR 전문 경로로 우선 분류한다.
- 이어서 develop의 보호 동작 판별과 G8 검색 조건 변경 예외를 유지한다.
- 일반 상담이 AR 명령을 발급하거나 AR 변경 작업이 G8 read 재시도에 들어가지 않도록 경계를 유지한다.
- 파일 전체를 ours/theirs로 선택하지 않았다. G8 부모 그래프·세션과 AR Agent·Redis 후속 문맥·비동기 ACK를 함께 연결했다.

관련 공통 파일은 [config.py](../../backend/chatbot/app/core/config.py), [chat.py](../../backend/chatbot/app/schemas/chat.py), [supervisor.py](../../backend/chatbot/app/schemas/supervisor.py), [types/index.ts](../../types/index.ts), `lib/i18n/{en,ko,ja,zh,flows}.ts`다. 양쪽 번역 키 누락 0을 확인했다. Feature Flag 기본값을 바꾸지 않았다.

직접 추가한 [test_ar_g8_integration.py](../../backend/chatbot/tests/test_ar_g8_integration.py)의 8개 회귀 테스트는 G8 ON/OFF의 일반 상담·AR 분리, ACK 전 awaiting_app_ack, 중복 계획 방지, AR 실패에 대한 G8 read 재시도 미적용을 확인한다. 기존 기대값을 완화하거나 테스트를 삭제하지 않았다.

독립 리뷰에서는 다음 연결을 함께 확인한다.

| 기능 | 코드·확인 경계 |
|---|---|
| 일반 상담·G8 | `ChatService._answer` → consultation intent → parent graph → 기존 전문 서비스. 작업 ID·의존 관계·선택 결과·조건 변경 보존 |
| G7 | ConversationService·Repository·Checkpoint, memory owner/consent fence, 회원 탈퇴 계약. 단순 저장과 실제 기억 조회·전문 입력 반영을 구분 |
| AR | `route_intent` → Supervisor → `ArControlAgent.plan` → `ar_control`, 실제 Catalog 검증 및 stateVersion 계약 |
| ACK | `acknowledge_ar`의 async 호출·owner/session/command 검증, 중복·실패 처리. proposed를 실제 렌더 성공으로 취급하지 않음 |
| 앱 AR | `hooks/useArCommand.ts`, `lib/arControl.ts`, `lib/arCommandAck.ts`, 제품/영상 룩의 별도 store·렌더 경계 |
| 상품 식별 | productId·shadeId·판매 optionId를 구분. 카드·상세·장바구니·AR 연결 시 서로 대체하지 않음 |
| 음성 | 전사 client/service/router와 `hooks/useArVoice.ts`. 취소·화면 이탈·TTS 중단 및 기기 권한 |

## 3. 자동 검증 이력

아래는 동일 C 제품 소스에 대해 이전 단계에서 실제 실행한 결과다. 반복 실행 결과를 합산하지 않으며, 앱/서버 단위 시험을 실제 얼굴·모델 품질 통과로 계산하지 않는다.

| 검사 | 상태 | 기록된 결과 |
|---|---|---|
| 앱 TypeScript·Lint | PASS | 기존 전체 검사 및 보완 검사 exit 0 |
| 앱 전체 Jest | PASS / SKIP | 117 suites, 1,498 PASS / 60 SKIP / 0 FAIL |
| 앱 보완 집중 Jest | PASS | 20 suites, 516 PASS, 41.44초. 상담·복원·기억·AR 명령/ACK·음성 hook·영상 룩 포함 |
| API 전체 pytest | PASS / SKIP | Linux 727 PASS / 15 SKIP / 0 FAIL / 0 ERROR |
| 챗봇 전체 pytest | PASS / SKIP | Linux 2,013 PASS / 36 SKIP / 0 FAIL / 0 ERROR |
| 챗봇 보완 집중 pytest | PASS / SKIP | 11개 모듈, 488 PASS / 8 SKIP / 0 FAIL, 12.91초 |
| 보완 pytest skip | SKIP | AR 실제 모델 opt-in 7개, G2 실제 모델/Catalog opt-in 1개. 표식·기대값을 변경하지 않음 |
| API/챗봇 Ruff·format·계층 | PASS | 양쪽 서비스 및 Linux 재검증 |
| DB migration·Checkpoint·삭제 | PASS | API head 0044, chatbot 0005_g7_memory_settings, checkpoint migration 10개. 전용 DB의 G7·소유권 삭제 HTTP 연동 포함 |
| API·챗봇 Docker build | PASS | 검증 이미지 빌드. 배포 실행 아님 |
| Compose·Helm·인프라 정적 검사 | PASS / SKIP | Compose config, Helm local/prod, Terraform fmt/init/validate. 일부 외부 schema는 기존 조건부 skip |
| Expo 의존성 검사 | FAIL(기존) | 권장 버전 불일치 21개. package/lock은 B와 동일하며 일괄 업데이트하지 않음 |
| 실제 계정 삭제·실제 기기 음성/얼굴 종단 | NOT_RUN / BLOCKED | 자동 HTTP 삭제 회귀와 실제 사용자 계정 삭제를 구분 |

push 직전 재검사 결과는 이 문서의 최종 검사 절을 따른다. 위 과거 전체 pytest·Docker 검사를 이번 공유 준비에서 다시 실행했다고 표기하지 않는다.

## 4. 최초 실제 서비스 평가 — 상태 유지

실제 웹·API·DB·대표 모델로 실행한 최초 결과다. 카메라 영역은 로딩/검은 화면으로 실제 얼굴 추적·렌더 완료를 확인하지 못했다. 색상칩 상태·snapshot/ACK 대역과 실제 얼굴 결과를 구분했다.

| ID | 최초 상태 | 입력·관찰 요약 |
|---|---|---|
| T01 | PASS | 2만원 이하 매트 립 추천 → 상품·호수 선택 → 3만원 이하로 변경. 매트 조건 유지, 카드·후속 응답 확인 |
| T02 | FAIL | 선택 상품의 향료·근거 질문이 부모 계획 검증에서 명확화 응답으로 거부됨. 별도 일반 지식 상담은 근거 4개 표시 성공 |
| T03 | FAIL | celebrity 룩 검색은 빈 결과. 일반 데일리 룩 3개 검색 성공 후 선택 룩 단계별 안내는 재검색 빈 결과, 등록 제품 후속은 상품 조건 재질문 |
| T04 | FAIL | 실제 로그인·동의·대화 저장·재접속 복원·기억 승인 저장 성공. 저장된 피부 기억을 이용한 후속 상품 추천에서는 실제 기억 활용 증거 없음 |
| T05 | FAIL | 건조/들뜸 설명과 2만원 이하 크림 복합 요청에 근거·옵션은 반환했으나 세럼/로션/토너 포함. 예산 변경과 원인 설명 철회를 함께 요청하자 계획 거부 |
| T06 | BLOCKED | 일반 카드의 상품·셰이드가 AR 진입까지 유지됨. 실제 얼굴 도포 미확인 |
| T07 | PASS | AR 자연어가 Supervisor→AR Agent→ar_control을 호출. proposed / awaiting_app_ack이며 실행 전 성공을 확정하지 않음 |
| T08 | BLOCKED | 색상칩에서 상대 강도와 “조금 더”, APPLIED ACK·Redis 후속 문맥 확인. 실제 얼굴 강도는 미확인 |
| T09 | BLOCKED | 영상 룩 AR에서 상품 AR로 전환 시 모드·강도 UI 분리. 실제 얼굴 레이어 격리는 미확인 |
| T10 | BLOCKED | 실제 HTTP 중복·상충 요청·ACK·guest/invalid auth 등 보조 계약 10개 PASS. 실제 기기 렌더 실패·상태 충돌·Outbox 네트워크 유실은 미검증 |
| T11 | FAIL | AR 뒤로가 홈으로 이동. AI/최근 상담에서 원래 방과 후속 상담은 복원 가능. 기존 방 context/version은 AR 전후 동일 |
| T12 | BLOCKED | 웹은 음성 미지원 안내·마이크 비활성. native STT→AR→TTS→중단 실제 종단 미실행 |

최초 합계 **PASS 2 / FAIL 5 / BLOCKED 5**를 유지한다. 보완 시험의 분기 PASS를 전체 사례 PASS로 소급 반영하지 않았다.

실제 환경은 분리된 API/chatbot/PostgreSQL/Redis/frontend였다. API 0044, chatbot 0005, 상품 9,035·셰이드 11,231, RAG 임베딩 36,040·chunk 36,167개, style 룩 73·celebrity 34개를 사용했다. G1/G5/G7 persistence·memory·structured-memory·owner-deletion-guard/G8 ON, ENV local이었다. G5 local sources ON, skincare refresh OFF였다. 원본 데이터·RAG 문장·계정 데이터는 이 공유 문서에 첨부하지 않는다.

최초 모델 호출은 gpt-6-luna 35회, gpt-6.1-terra 6회, text-embedding-3-large 2회로 총 43회, 추정 $0.14813043였다. 청구서와 대조한 금액은 아니다. 대표 응답 시간은 상품 12.217초, 예산 변경 7.666초, 지식 상담 46.082초, 복합 상담 44.563초다. 이후 보완 비교 및 공유 준비의 신규 유료 호출은 0회다.

## 5. A/B/C 보완 비교와 원인 판정

일반 기능은 A/C, AR은 B/C를 비교했다. 실제 Git SHA별 Python 모듈을 별도 프로세스에서 불러오고, 기록된 입력·초기 상태·Tool 출력을 고정했다. Catalog는 기록된 응답, 미기록 일반 모델 내레이션은 명시적인 대역을 사용했다. HTTP provider 호출은 차단했다. 의미 있는 입력은 바꾸지 않고 신규 서버 UUID만 정규화했다.

이는 전체 A/B/C 서비스를 각각 기동한 실제 모델 시험이 아니다. 공통 고정 Python 의존성으로 실행했으며, 일부 일반 모델 응답 본문은 원본에 없어 최종 자연어 전체를 재현하지 않았다. 한 번의 모델 생성 결과로 실패 빈도까지 비교하지 않는다.

서버 12쌍(24개 분기 실행), 프런트 분류 함수 1쌍이 모두 동일했다. 관련 A/C 파일 12개, B/C 파일 9개와 AR 전용 서비스/저장소 3개는 동일했다. 전체 파일이 다른 ChatService는 관련 함수 AST와 실행 분기를 따로 비교했다.

| 사례 | 분류 | 최초 발생 지점과 비교 근거 |
|---|---|---|
| T02 선택 성분 | PRE_EXISTING_DEVELOP | 선택 상품·호수는 남아 있음. knowledge addition에 explanationQuote를 붙인 모델 계획을 기존 validator가 ungrounded_followup로 거부. A/C 동일. G2 진입 전 실패 |
| T02 최초 성분 | PRE_EXISTING_DEVELOP | 기존 product/compare 소유 작업 없이 product_input 명확화를 제안해 invalid_question_target. A/C 동일 |
| T03 선택 룩 안내 | PRE_EXISTING_DEVELOP | select_look 후 룩 참조는 유지되지만 parent style 작업이 search_style로 진입. 기록된 select_looks 빈 결과에 양쪽 동일 실패. 일반 검색의 후보 3개는 양쪽 동일 |
| T03 등록 제품 | PRE_EXISTING_DEVELOP | 부모가 의존 관계 없는 독립 product/detail 작업을 생성. child의 선택 룩은 유지. 직접 interpret_beauty로 진입하는 경계가 A/C 동일. 미기록 모델 본문 때문에 최종 응답 전체 재현은 아님 |
| T03 celebrity 검색 | PRE_EXISTING_DEVELOP / FEATURE_GAP | 검색이 style 및 catalog 룩만 합치며 celebrity 목록을 포함하지 않음. 분류 데이터 적재 이후에도 남은 기존 범위 제한 |
| T04 기억 활용 | PRE_EXISTING_DEVELOP | “기초화장품 추천”이 기존 wantsStyleSearch에서 화장+추천으로 인식됨. A/C 함수 모두 true → style_consultation/styleSearch 요청 → G7 structured 조회 대상 제외. 같은 owner·동의·v2 기억은 실제 DB에서 정상. 기본 v1 조회는 빈 결과 |
| T05 크림 조건 | PRE_EXISTING_DEVELOP / FEATURE_GAP | CompoundGoal에 제품 종류 제약 필드가 없음. 실제 typed child·goal 비교가 동일. 전체 상품 랭킹 재실행은 아님 |
| T05 변경·철회 | PRE_EXISTING_DEVELOP | 같은 skin task에 update+withdraw가 중복된 모델 계획을 conflicting_task_changes로 거부. A/C 동일. 잘못된 계획을 강제 실행하지 않음 |
| T11 홈 복귀 | UNCONFIRMED | B/C AR 화면·뒤로 처리·레이아웃·의존성 동일. 당시 navigation stack이 없어 최초 홈 복귀 원인을 확정하지 못함. B/C 브라우저 동일 경로 재실행은 미실행 |
| T06/08/09/10 | DEVICE_REQUIRED | 실제 얼굴 적용·강도·레이어·렌더 실패·기기 ACK 유실 필요. 최초 웹 로딩의 세부 원인은 미확정. web AR 자체가 없다고 단정하지 않음 |
| T12 | DEVICE_REQUIRED / FEATURE_GAP | 웹 음성은 기존 플랫폼 제한. native 종단은 실제 기기 필요 |

T02~T05의 계획 생성 단계에는 MODEL_VARIABILITY가 있을 수 있다. 확인한 것은 같은 기록 출력을 기존 코드에서도 같은 방식으로 거부/처리한다는 점이다. A의 실제 모델이 항상 동일한 출력을 낸다는 주장은 하지 않는다.

주요 소스 근거:

- [consultation_intent_service.py](../../backend/chatbot/app/services/consultation_intent_service.py): validate_intent의 설명 인용·명확화 대상·중복 task 변경 검증.
- [chat_service.py](../../backend/chatbot/app/services/chat_service.py): _answer와 _dispatch_parent_read의 기존 전문 진입, _interpret_beauty 경계.
- [conversation_context.py](../../backend/chatbot/app/services/conversation_context.py): 선택 룩 갱신 및 parent 상태 복원.
- [style_search_service.py](../../backend/chatbot/app/services/style_search_service.py): 검색 데이터 범위.
- [styleCoaching.ts](../../lib/styleCoaching.ts), [useChat.ts](../../hooks/useChat.ts): 룩 검색 분류와 requestType.
- [conversation_service.py](../../backend/chatbot/app/services/conversation_service.py), [memory_repository.py](../../backend/chatbot/app/repositories/memory_repository.py): structured eligibility와 기본 schema_version 1 조회.
- [compound_consultation.py](../../backend/chatbot/app/schemas/compound_consultation.py): CompoundGoal의 조건 표현 범위.
- [app/chat.tsx](../../app/chat.tsx), [AR 화면](../../app/(tabs)/ar.tsx), [routes.ts](../../lib/routes.ts): AR push, canGoBack/back 또는 tabs 대체 경로.

T11은 **기존 navigation back의 복귀 문제**와 **AR 결과를 원래 상담에 전달하는 신규 handoff**를 분리한다. 첫 문제를 자동으로 G9 신규 기능에 넘기지 않는다. 원본 이전 보고서가 둘을 함께 G9c로 묶었던 설명은 보완 분석에서 정정했다. 기존 방 상태 손실은 관찰되지 않았지만 화면 복귀 문제는 남는다.

초기 환경 차단 중 분류 데이터 미적재는 기존 공식 적재기로 전용 DB만 보완했고, 300초 빈 목록 cache 만료 후 화면을 확인했다. 소스/의존성 경로 문제도 실행 alias로 해결했다. 제품·프롬프트·테스트 기대값을 바꿔 통과시키지 않았다.

## 6. 남은 제한과 후속 담당 범위

확정된 INTEGRATION_REGRESSION이 없어 보완 단계 제품 수정은 없었다. 심각한 신규 소유권 침해·데이터 손실 근거는 발견하지 못했지만 실제 다른 사용자 간 전체 공격 시험이나 계정 삭제를 새로 수행한 것은 아니다.

- G2/G8: 성분 후속 계획과 전문 진입 계약.
- G6/G8: 선택 룩의 가이드·등록 제품 경로, 검색 범위·의존 관계.
- 프런트 상담/G7: 기초화장품의 룩 오분류와 구조화 기억 조회·전문 입력 반영.
- G8 피부 복합: 제품 종류 제약, 설명 일부 철회와 예산 갱신, 다른 결과 보존.
- AR/내비게이션: 같은 B/C 진입 경로의 실제 stack 캡처 및 기존 상담 복귀 원인 확인.
- 모바일 QA/AR: 실제 카메라·상태 버전·실패·네트워크 ACK 유실, STT→AR→TTS·중단 검증.

Production AR 요청·ACK 503 차단, 프로세스 메모리 명령 저장소, JS Map ACK outbox, G7 local/test gate는 유지했다. 다중 worker·프로세스/앱 재시작 후 영속 복구를 보장하지 않는다. 통합 시험 통과로 production 제한이 해제되는 것은 아니다.

G9c 후보는 원래 상담/owner/버전과 AR session/command를 연결하고 실제 APPLIED/FAILED/UNKNOWN 결과를 후속 상담에 전달하는 새 계약이다. 기존 back 복귀 확인과 G2/G6/G7/G8 결함을 모두 G9로 이동하지 않는다. 기존 제한을 임의로 제거하거나 G9 기능을 구현하지 않았다.

## 7. 공유 범위와 최종 검사

이번 공유 준비에서 새로 커밋하는 파일은 이 `REVIEW.md` 하나다. 기존 부모에 이미 포함된 소스·문서는 이력 보존을 위해 유지한다.

다음 로컬 증빙은 push 대상에 추가하지 않는다: 원본 API/chatbot 이벤트·모델 payload·RAG 발췌, 계정/대화/owner 식별자가 포함될 수 있는 상태 파일, DOM/PNG, 환경 실행기·로컬 경로, 임시 테스트 디렉터리, 바이너리 도구·압축 파일·전체 JUnit/대용량 로그. 원본은 삭제하거나 덮어쓰지 않는다. 원본 증거를 첨부하지 않으므로 공유 문서만으로 실제 서비스 원문/화면 전체를 독립 재현할 수 있는 것은 아니다.

공유 문서는 이메일·인증값·계정/대화 UUID·로컬 사용자 경로·비공개 본문을 포함하지 않도록 검토했다. 원본 증빙을 일괄 stage하지 않고 이 파일만 명시적으로 추가한다.

push 직전 실제 재검사 결과:

| 검사 | 결과 |
|---|---|
| `npm run check -- -- --runInBand` | PASS: TypeScript·Lint, Jest 117 suites / 1,498 PASS / 60 SKIP / 0 FAIL, Jest 133.476초 |
| C 전체 Git 이력 Gitleaks 8.30.1 | PASS: 720 commits, 발견 0. `--log-opts='--no-textconv 70d0a255'` |
| C merge 자체 diff Gitleaks | PASS: `-m --first-parent -1 70d0a255`, 발견 0 |
| 공유 보고서 Gitleaks stdin 검사 | PASS: 발견 0 |
| 공유 보고서 식별/인증 패턴 | 이메일·JWT·Bearer·UUID·로컬 사용자 경로 모두 0. 비공개 본문은 내용 검토로 제외 |
| 보고서 상대 링크 | 18개 파일 경로 존재 확인 |

초기 전체 이력 검사에서 Windows textconv helper가 중단됐고 도구가 exit 0을 반환했지만 이를 통과로 쓰지 않았다. 외부 변환기를 실행하지 않는 `--no-textconv`로 전체 720개 커밋 검사를 다시 완료했다. 비밀값 검사 규칙이나 allowlist를 완화하지 않았다. 기존 제품 소스 검사 이후 변경은 이 Markdown 한 파일뿐이므로 백엔드 전체 pytest·Docker build를 공유 준비에서 반복하지 않았다.

## 8. 독립 리뷰 명령

이미 저장소를 보유한 리뷰어는 원격 공유 브랜치를 fetch한 뒤 읽기 전용으로 확인할 수 있다.

```sh
git fetch origin chore/ar-agent-develop-integration
git show --no-patch --format=fuller 70d0a255
git rev-list --left-right --count 1c2e00ab...70d0a255
git rev-list --left-right --count 2741544f...70d0a255
git diff --stat 1c2e00ab..70d0a255
git diff 2741544f..70d0a255 -- backend/chatbot/app/services/chat_service.py
git show 70d0a255:backend/chatbot/tests/test_ar_g8_integration.py
git diff --stat 70d0a255..origin/chore/ar-agent-develop-integration
```

마지막 diff는 공유 보고서 한 파일만 보여야 한다. 일반 기능의 원인 판정은 A/C, AR은 B/C로 비교하며 현재 develop을 고정 A 대신 사용하지 않는다. 배포·원격 AR 브랜치 변경·신규 PR 생성 없이 코드 리뷰용 브랜치만 공유한다.
