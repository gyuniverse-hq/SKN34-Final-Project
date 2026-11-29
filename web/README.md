# VISHUE 웹 (쇼핑 + 관리자)

앱과 분리된 웹입니다. **포트 5174 하나**로 쇼핑과 관리자를 같이 씁니다.

- 로그인 전: 공통 로그인 화면
- 일반 회원: 쇼핑 홈·장바구니
- 직원(`staff_roles`): `/admin` 운영 화면 (admin 패키지 UI 임베드)
- AR 가상 메이크업은 구현하지 않고 앱으로 유도합니다

## 로컬

```bash
cd web
cp .env.example .env   # Supabase 공개값 + VITE_API_BASE_URL=http://127.0.0.1:8000
npm ci
npm run dev            # http://127.0.0.1:5174
```

API는 `ADMIN_ENABLED=true`와 CORS에 `http://127.0.0.1:5174`가 필요합니다.  
직원 권한은 약관 동의 회원에 `grant_staff_role`로 부여합니다.

별도 `admin` Vite(5173)는 쓰지 않습니다. admin 소스는 `@admin` 별칭으로 이 앱에 포함됩니다.  
`admin` 패키지의 `?demo=1` 미리보기만 예외적으로 `cd admin && npm run dev`로 볼 수 있습니다.

## 스크립트

- `npm run typecheck`
- `npm run build`

## 배포 메모

Render static 또는 별도 Helm 서비스로 배포할 수 있습니다. 운영 API와 같은 카탈로그·결제 계약을 씁니다.
자세한 롤아웃은 `docs/design/admin-ops-web-rollout.md`를 보세요.

### Vercel 팀 미리보기

EKS·Render 운영 경로를 대체하지 않고, 링크로 공유할 때만 씁니다.

모노레포 배포 설정은 저장소 루트 [`vercel.json`](../vercel.json)에 둡니다 (`web` + `admin/src` + `constants/signupAgreement.ts` 필요). `web/vercel.json`은 SPA rewrite 참고용이며, 루트 설정이 `/api`·`/pay`를 공용 EKS gateway로 프록시합니다 (Vercel HTTPS → HTTP API mixed content 회피).

| 항목 | 값 |
| --- | --- |
| 프로젝트 | `vishue-web` |
| Production URL | https://vishue-web.vercel.app |
| Install | `npm ci --prefix web && ln -sfn web/node_modules node_modules` |
| Build | `npm run build --prefix web` |
| Output | `web/dist` |

Environment Variables (Production·Preview, 공개값만):

- `VITE_SUPABASE_URL`
- `VITE_SUPABASE_PUBLISHABLE_KEY`
- `VITE_API_BASE_URL` — 생략 (같은 origin + rewrite 프록시)
- 필요 시 `VITE_IOS_APP_STORE_URL`, `VITE_PLAY_STORE_URL` (앱 안내 모달의 스토어 버튼)

배포 후:

1. Supabase Auth → Redirect URLs에 `https://vishue-web.vercel.app/**` (및 Preview `*.vercel.app`) 추가.
2. 팀 공유 시 Vercel Deployment Protection(Vercel 로그인 요구)을 끄거나 Bypass 링크를 쓴다.
3. 스모크: 로그인 → 쇼핑 → 직원 계정이면 `/admin`.
4. Gateway ELB 주소가 바뀌면 루트 `vercel.json` rewrite destination을 갱신한다.

같은 origin 프록시를 쓰면 브라우저 CORS는 필요 없다. secret 키·DB URL·토스 키는 Vercel에 넣지 않습니다.
로컬 루트의 `.pytest_cache` 권한 오류가 있으면 `web`+`admin/src`+`constants`만 스테이징해 `--cwd`로 배포한다.
