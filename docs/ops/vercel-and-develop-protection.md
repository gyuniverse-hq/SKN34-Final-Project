# Vercel production · develop 보호 (수동 적용)

에이전트는 운영에 직접 적용하지 않습니다. 로컬 검증 후 담당자가 아래를 실행하세요.

## Vercel production → `main`

1. Vercel 프로젝트 `vishue-web` → Settings → Git  
2. Production Branch를 `main`으로 설정  
3. Deployments에서 `main` 최신 커밋으로 Production Redeploy  
4. 확인: production alias의 commit SHA가 `origin/main`과 동일

```bash
# 참고용 (실제 배포는 대시보드 권장)
gh api repos/gyuniverse-hq/SKN34-Final-Project/commits/main --jq .sha
```

## develop 삭제 방지

`develop`이 main 승격 후 사라진 적이 있습니다. ruleset/branch protection으로 삭제를 막으세요.

예시 (권한 있는 계정에서만, **적용 전 팀 합의**):

```bash
# develop 존재 확인
git ls-remote --heads origin develop

# 없으면 main과 동일하게 재생성한 뒤(팀 합의 후) 보호 규칙을 겁니다.
# git push origin origin/main:refs/heads/develop

# GitHub ruleset 예시 초안 — 조직/저장소 UI에서 "Restrict deletions" 를 develop·main에 켭니다.
gh api repos/gyuniverse-hq/SKN34-Final-Project/rulesets --jq '.[].name'
```

확인:

```bash
git ls-remote --heads origin develop main
```

두 ref가 보이면 기본 상태입니다. 삭제 시도가 거부되는지는 GitHub UI의 ruleset 테스트로 확인합니다.
