# PR #246 통합 후보 — 최신 develop 추가 반영 검토 보고서

검증 완료일: 2026-11-30 (Asia/Seoul). 공유 브랜치: `chore/ar-agent-develop-integration`.

**PR #310이 포함된 develop을 기존 AR/G1~G8 후보에 추가 통합했다.** 제품 통합 commit은 `15fb868c531ac943683c527bc0f23264a45fe488`이다. 공유 보고서는 그 위에 문서 commit 하나로 반영한다. 양쪽 이력을 보존했으며 G9 신규 기능이나 기존 T02~T05 품질 개선은 구현하지 않았다.

자동 검사에서 남은 실패는 실행 환경·시험 구성 문제를 해결해 재검증했다. 최초 실패 기록은 보존했으며, 이미 통과한 사례를 불필요하게 반복하지 않았다. **최초 실제 서비스 평가 PASS 2 / FAIL 5 / BLOCKED 5는 변경하지 않는다. T11 원인은 UNCONFIRMED이며 실제 얼굴·음성 종단 검증은 남아 있다.** 자동 회귀 완료를 실제 서비스 전체 통과나 배포 준비 완료로 해석하지 않는다.

## 1. 기준·이력·보존

| 항목 | 값 |
|---|---|
| 추가 통합 전 공유 HEAD | `448313365a770f1c337ac0c0d90fb8ea4b72991b` |
| 추가 반영 develop | `a6657c6d89b201496f01e46e7e06f9054b2b5a86` — PR #310 관리자 운영 상태·Langfuse |
| 원격 PR #246 기준 | `2741544f36941958bb408c4ef036feab6eec1583` |
| 제품 통합 commit | `15fb868c531ac943683c527bc0f23264a45fe488` |
| 통합 commit의 두 부모 | `44831336` / `a6657c6d` |
| 제품 통합 commit의 develop 대비 | Ahead 26 / Behind 0 |
| 보고서 공유 commit | 위 제품 commit 바로 다음의 문서 변경 하나. 제품 코드 차이 없음 |
| 최초 제품 검증 기준 | develop `1c2e00ab`, AR `2741544f`, 통합 `70d0a255` |
| 원래 checkout | 기존 브랜치·HEAD와 미커밋 상태 119개 보존. 추적 변경 51 / 미추적 항목 68, 정규화 항목 차이 0 |

현재 독립 통합 브랜치에서 일반 merge했다. rebase, force push, reset --hard를 사용하지 않았다. PR #246 원격 브랜치·develop 변경, 신규 PR 생성 및 배포는 하지 않는다. 최초 평가 보고서와 원본 로그는 해시를 대조해 그대로 보존했다.

공유 commit에는 이 요약만 추가한다. 계정·대화 식별자, 인증값, 로컬 사용자 경로, 비공개 원문, 원본 이벤트·화면·모델 payload, 도구 바이너리·대용량 로그는 새로 커밋하지 않는다. 로컬 검증 결과와 실패 원본을 삭제하거나 기대값을 바꾸지 않았다.

## 2. 충돌 해결과 자동 병합 계약

6개 파일의 텍스트 충돌을 역할별로 해결했다. 파일 전체를 ours/theirs로 선택하지 않았다.

| 파일 | 해결 내용 |
|---|---|
| [llm_client.py](../../backend/chatbot/app/clients/llm_client.py) | choose_ar_control, ar_feedback 옵션, 공유 AR client 유지. 일반 complete/tools의 model·토큰 사용량 관측 결합. private observation은 provider payload에 포함하지 않음 |
| [main.py](../../backend/chatbot/app/main.py) | voice·chat_ops 라우터, 운영 middleware, Langfuse 종료 및 기존 graph/Redis/DB 정리 모두 유지 |
| [chat router](../../backend/chatbot/app/routers/chat.py) | trace_chat_request와 AR reply·비동기 ACK await, G7 인증·삭제·소유권 경계 모두 유지 |
| [uv.lock](../../backend/chatbot/uv.lock) | av·websockets와 Langfuse·OpenTelemetry 잠금을 함께 보존. offline lock check PASS, 95개 패키지. 무관한 버전 업그레이드 없음 |
| [Compose](../../infra/compose/compose.yaml) | STT/TTS와 Langfuse·운영 token 환경 설정 모두 유지 |
| [Helm values](../../infra/helm/vishue/values.yaml) | STT/TTS와 Langfuse base URL 설정 모두 유지 |

자동 병합된 공통 파일은 `.env.example`, chatbot config·pyproject, 배포 문서, 웹 인증 등을 검토했다. 기존 AR 강도·상태·ACK 계약과 G7/G8 Feature Flag 기본값을 유지했다. 기존 AR/G8 통합 시험 8개도 변경하지 않았다.

웹 약관에서는 **새 통합 누락**을 확인해 수정했다. 기존 웹은 공용 약관을 사용했지만 PR #310이 만든 웹 전용 사본에는 AR 음성의 OpenAI 전송 안내가 없었다. [web signupAgreement](../../web/src/signupAgreement.ts)에 기존 문장만 복원했다. 정책을 추가하거나 약관 버전을 변경하지 않았으며, 앱·웹·API의 버전 `2026-11-27`을 유지했다. 앱·웹 사본 비교는 복원 전 불일치/복원 후 일치이고, 차이 키는 consent.termsText 하나다. [새 Jest 검사](../../__tests__/signupAgreement.test.ts)가 공유 한국어 약관의 일치를 검증한다.

추가 반영의 단독 변경 파일 144개는 해당 부모의 Git blob과 모두 일치한다. 공통 수동 해결·약관 복원·공유 보고서는 이 비교에서 별도로 취급했다. 이는 앞선 독립 리뷰의 225개 비교와 다른 기준 범위이며, 그 리뷰 결과를 재측정한 숫자가 아니다.

## 3. AR ACK·LLM·관측 보존 근거

[새 통합 회귀 시험](../../backend/chatbot/tests/test_ar_observability_integration.py)은 9개 사례다. 기존 AR/G8 8개 및 PR #310 Langfuse 3개와 함께 20 PASS를 확인했다.

- 실제 FastAPI HTTP 경로에서 AR proposal·동일 요청 중복 방지·ACK coroutine의 await를 검사했다. proposed/awaiting_app_ack를 실제 렌더 성공으로 바꾸지 않는다.
- `/chat/ar-control/reply`, `/chat/acks`, 음성 API를 보존했다. ACK와 reply 함수 AST는 이전 공유 후보와 동일하다.
- 일반 complete/tools는 model·숫자 사용량을 관측한다. 실제 Langfuse SDK의 in-memory exporter에서 원문·응답·인증값·예외 원문이 속성이나 이벤트로 나가지 않음을 검사했다.
- OFF, ON, SDK 시작 실패, SDK update/end 실패에서도 상담·AR proposal 및 ACK가 유지됨을 확인했다. 실제 Langfuse Cloud에 테스트 데이터를 보내지 않았다.
- AR chooser에는 generation span을 새로 추가하지 않았다. feedback endpoint의 관측 범위도 확장하지 않았다. 이 경로의 미관측을 임의로 기능 확대하여 채우지 않았다.
- AR 공유 client 및 ar_feedback reasoning 옵션, 일반 Tool 호출의 store/parallel-tool 계약을 보존했다. 관련 잠금은 av 19.0.2, websockets 17.3, Langfuse 5.2.0, OpenTelemetry SDK 1.45.1이다.

G7 보호는 기존 자동 회귀와 실제 전용 DB의 migration·소유권 삭제·Redis 복구로 확인했다. G8·AR의 기존 테스트 통과 기록을 유지했고, 관측 추가를 이유로 AR 변경 작업에 G8 읽기 재시도를 적용하지 않았다.

## 4. 자동 검증 최종 결과

재개 후 이미 통과한 앱·관리자·웹·정적 검사를 반복하지 않았다. 최초 전체 실행과 필요한 사례별 재실행을 합산한 **커버리지 판정**이다. 같은 시험의 반복 PASS를 더하지 않으며, 새 단일 전수 실행 결과라고 표기하지 않는다.

| 검사 | 최종 상태 | 실제 결과·범위 |
|---|---|---|
| 앱 TypeScript·Lint | PASS | 추가 통합 앱 소스로 exit 0 |
| 앱 전체 Jest | PASS / SKIP | 118 suites, 1,499 PASS / 60 SKIP / 0 FAIL |
| 관리자 lint·typecheck·test·build | PASS | 6 test files / 23 tests |
| 웹 build | PASS | 관리자 의존성 설치 완료 후 같은 코드로 재실행 |
| API/챗봇 Ruff·format·계층 | PASS | 최초 통합 실행에서 모두 통과, 제품 변경 없어 재개 시 반복 안 함 |
| uv frozen sync·lock 정합성 | PASS | 양쪽 frozen 설치, chatbot offline lock check |
| API migration·모델 | PASS | head 0044, 모델 차이 없음. 전용 G7 삭제 DB migration도 완료 |
| chatbot migration·Checkpoint·모델 | PASS | head 0005_g7_memory_settings, checkpoint migration 10개, 모델 차이 없음 |
| G7 DB·Redis·음성 잔여 재검증 | PASS | localhost/ENV 차이로 남았던 migration 3·소유권 삭제 32·Redis 복구 1·음성 offer 2, 총 38 PASS |
| 챗봇 전체 회귀 커버리지 | PASS / SKIP | 최종 2,032 PASS / 36 SKIP. 최초 1,988 PASS·36 SKIP·9 FAIL·35 ERROR를 보존하고, 필요한 재검증으로 44개 실패/오류를 해소 |
| API 전체 회귀 커버리지 | PASS / SKIP | 최종 736 PASS / 15 SKIP. 완료된 전수 실행 734 PASS·15 SKIP·2 FAIL + 환경 오류 2개 동일 바이트 재실행 PASS |
| ACK·관측 집중 회귀 | PASS | 20 PASS. 기존 통합 8 + 신규 9 + Langfuse 3 |
| 관리자 평가 publish 계약 | PASS | 2 PASS |
| 실제 API payload → G8 recipe 계약 | PASS | API JUnit의 실제 시험 payload를 연결해 1 PASS. 모델·Catalog 데이터는 시험 대역 |
| API Docker build | PASS(기존 실행) | 추가 통합 소스로 완료한 기존 build 로그 보존. 복구 후 반복하지 않음 |
| chatbot·관리자 Docker build | PASS | 복구 후 남은 두 build 완료. 레지스트리 push·배포 아님 |
| Compose·Helm local/prod | PASS | 배포 없이 정적 검증 |
| Gitleaks | PASS | 두 부모 이력 724 commits, stage diff, 실제 제품 merge의 first-parent diff 모두 발견 0. 공유 보고서는 별도 검사 |
| Expo 권장 버전 | 기존 FAIL 유지 / 이번 NOT_RUN | 기존 불일치 21개. 일괄 의존성 업데이트 안 함 |
| 실모델·실제 카메라·native 음성 종단 | NOT_RUN / BLOCKED | 신규 유료 호출 0회 / 비용 $0. 기존 실기기 미검증 유지 |

SKIP은 기존 opt-in 모델/Catalog·추가 DB 설정·로컬 검수 자료 등 조건에 따른 것이다. 유료 평가 opt-in을 켜거나 기존 skip 표식을 바꾸지 않았다. 위 focused/bridge/평가 숫자는 전체 suite 합계에 중복 가산하지 않는다.

실행 중 확인한 환경·시험 구성 문제와 조치:

1. 최초 전용 DB/Redis의 Docker DNS 이름은 G7 파괴적 시험의 localhost 보호 조건을 충족하지 않았다. 새 runner와 Redis가 전용 PostgreSQL의 네트워크 namespace만 공유하도록 구성했다. guard·테스트 기대값을 완화하지 않았다. ENV도 CI 기본인 local로 맞춰 기존 음성 제한을 유지했다.
2. 신규 시험의 초기 내부 진단 노출 가정·SDK fixture 재사용·lazy route 조회·sessionId 누락은 실제 schema/client 계약에 맞게 수정하고 같은 보존 조건을 재검증했다. 기존 제품 시험은 바꾸지 않았다.
3. API lip 평가 시험 2개는 source 옆에 임시 폴더를 생성해 읽기 전용 mount에서 실패했다. 원본 파일을 컨테이너의 쓰기 가능한 임시 경로에 바이트 동일 복사해 두 사례만 재실행했다. 원본 테스트·기대값 변경 없음.
4. 웹은 관리자 source를 참조한다. 최초 병렬 설치 중 관리자 의존성이 준비되기 전 build가 실패했고, 준비 후 같은 코드로 통과했다. 실행기 출력 인코딩 오류도 기록을 보존했다.

## 5. 최초 실제 서비스 평가와 T11

최초 평가 기록은 수정하지 않았다. 아래 결과는 실제 웹·API·DB·대표 모델 검증 당시의 결과이며 추가 자동 시험 PASS로 소급 변경하지 않는다.

| 사례 | 최초 상태 | 남은 내용 |
|---|---|---|
| T01 상품 추천·선택·조건 변경 | PASS | 기존 보존 |
| T02 성분 후속·근거 | FAIL | 기존 develop의 부모 계획 거부를 기록 출력 고정 A/C 비교로 재현. 별도 지식 상담 성공과 분리 |
| T03 룩 후속·등록 제품 | FAIL | 기존 전문 진입·검색 범위 문제. 선택 참조는 유지되나 기대한 전문 결과 미완료 |
| T04 저장·기억 활용 | FAIL | 저장·복원·동의는 성공. 기존 프런트 룩 오분류로 구조화 기억 조회에서 제외된 요청은 미수정 |
| T05 복합 조건·철회 | FAIL | 기존 제품 종류 조건 범위와 충돌 계획 거부. 이번에 품질 개선 안 함 |
| T06 상품 카드 → AR 실제 적용 | BLOCKED | ID 전달은 확인, 얼굴 도포 미확인 |
| T07 AR 전문 실행 | PASS | Supervisor→AR Agent→ar_control 보존 |
| T08 상대 강도·후속 | BLOCKED | 색상칩·Redis 증거와 실제 얼굴 강도를 구분 |
| T09 영상/제품 AR 격리 | BLOCKED | 모드·UI와 실제 얼굴 레이어를 구분 |
| T10 실패·중복·ACK | BLOCKED | 프로토콜 보조 시험과 실제 기기·네트워크 유실 복구를 구분 |
| T11 일반 상담 복귀 | FAIL / 원인 UNCONFIRMED | 최초 홈 복귀 관찰, 기존 방 상태 손실은 관찰 안 됨 |
| T12 STT→AR→TTS·중단 | BLOCKED | 웹 음성 제한 및 native 실기기 종단 미실행 |

T11 추가 시도는 B/통합본의 실제 프런트엔드를 별도 포트에서 실행하고, 유료 호출을 피하도록 Catalog/chat HTTP만 기록 재생했다. 빈 화면·Metro context 오류와 재시도 navigation timeout으로 앱 진입 자체가 막혔다. 유효한 navigation stack·진입/종료 route·conversationId 비교를 새로 확보하지 못해 **UNCONFIRMED를 유지한다.** 실제 renderer 성공·인증·전체 서비스 A/B 재현으로 주장하지 않는다.

기존 navigation back으로 원래 화면에 돌아오는지 확인하는 작업과, AR 체험 결과를 원래 상담에 전달하는 G9c 신규 계약은 별개다. 기존 복귀 문제를 자동으로 신규 G9 범위에 넘기지 않았다.

## 6. 데이터·환경 보존과 다른 프로젝트 상태

원래 checkout의 HEAD와 119개 상태 항목을 대조했고 변경하지 않았다. 최초 통합·5단계·보완 보고서와 이벤트 로그의 해시도 동일하다. 기존 Redis를 삭제하지 않고 이름만 변경해 첫 검증 데이터를 보존했다. 사용한 새 DB·Redis·runner는 ar-latest 전용이며 원본 사용자 DB나 다른 프로젝트 데이터에 파괴적 시험을 실행하지 않았다. 검증 후 전용 runner·Redis·PostgreSQL을 중지했고 컨테이너·데이터·첫 Redis는 삭제하지 않았다.

이전 실행의 디스크 부족 뒤 재개 시 Docker는 이미 정상 응답했고 디스크 여유가 확보돼 있었다. 추가 Desktop 재시작을 반복하지 않았다. 이번에 생성한 관리자·웹 의존성은 전용 드라이브 경로와 junction으로 유지했다. 컨테이너·이미지·볼륨을 일괄 삭제하거나 prune하지 않았다.

다른 프로젝트 복구 상태는 읽기 전용으로 확인했다. 기존 VISHUE API/chatbot/PostgreSQL/Redis/Neo4j는 healthy, gateway는 running이었다. **이전에 관찰했던 bid-change-validator API·DB·poller는 desktop-linux/default 두 로컬 context 모두에서 조회되지 않아 복구 완료를 확인할 수 없다.** 이 조회만으로 데이터 손실을 판단할 수 없으며, 이 작업에서 해당 자원을 재생성·삭제하지 않았다.

## 7. 반영 판단과 후속 범위

최신 develop과 AR의 코드 통합 후보로 독립 리뷰에 반영할 수 있다. 근거는 이력 보존, 계약 검토, 새 회귀 시험 및 실패 없는 최종 자동 커버리지다. **PR #246 자체의 갱신·병합·배포 승인은 이 작업의 결론에 포함하지 않는다.** 기존 기능 품질 실패, T11, 실기기 미검증을 확인한 뒤 별도로 판단해야 한다.

Production AR 요청/ACK 503, 메모리 명령 저장소, JS Map ACK outbox, G7 local/test 제한은 유지했다. 다중 worker·앱/프로세스 재시작 후 영속 복구를 보장하지 않는다. Langfuse를 연결하기 위해 얼굴·음성·원문·인증 데이터 전송 허용 목록을 확대하지 않았다.

후속 담당 범위는 G2/G8 성분 진입, G6/G8 선택 룩, 프런트/G7 분류·기억 활용, G8 복합 조건·철회, AR/내비게이션의 T11 원인 확인, 모바일 QA의 얼굴·상태 충돌·ACK 유실·STT/TTS 중단이다. G9c는 원래 상담/owner/버전과 실제 AR 결과를 연결하는 새 handoff 후보이며 이번에는 구현하지 않았다.

## 8. 독립 리뷰 명령

```sh
git fetch origin chore/ar-agent-develop-integration
git show --no-patch --format=fuller 15fb868c531ac943683c527bc0f23264a45fe488
git rev-list --left-right --count a6657c6d...15fb868c
git diff 44831336..15fb868c -- backend/chatbot/app/clients/llm_client.py backend/chatbot/app/routers/chat.py
git show 15fb868c:backend/chatbot/tests/test_ar_observability_integration.py
git diff --stat 15fb868c..origin/chore/ar-agent-develop-integration
```

마지막 diff는 공유 보고서 한 파일만 보여야 한다. 공유 보고서에 원본 로그·비공개 본문을 포함하지 않았으므로 이 문서만으로 실제 서비스 원문/화면 전체를 독립 재현할 수 있는 것은 아니다.
