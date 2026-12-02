# Vercel production · develop 보호

## Vercel production → `main` (자동 배포)

`vishue-web`은 **루트 `vercel.json`** 기준으로 빌드합니다 (`installCommand`/`buildCommand`가 `web/`을 prefix).
Root Directory를 `web`으로 두면 `package-lock.json`을 못 찾아 `missing_lock_file`로 실패합니다.

### 현재 막힌 원인 (2026-12-02)

- GitHub 저장소 webhooks가 비어 있고, Vercel 팀의 linked Git 프로젝트에 `vishue-web`이 없습니다.
- MCP `create_git_project`도 **GitHub integration 미설치**로 400을 반환했습니다.
- 그래서 `main` 병합(#347) 후 자동 Production 배포가 돌지 않았고, 수동 Redeploy로만 올렸습니다.

### 담당자가 한 번 할 일

1. Vercel 대시보드 → 팀 → **Integrations → GitHub** 설치(또는 재연결). 조직 `gyuniverse-hq`와 저장소 `SKN34-Final-Project`에 권한을 줍니다.
2. 프로젝트 `vishue-web` → Settings → Git  
   - Connect `gyuniverse-hq/SKN34-Final-Project`  
   - Production Branch = `main`  
   - Root Directory = **비움**(저장소 루트). `web`으로 두지 말 것.
3. (선택) Ignored Build Step: `web/`·루트 `vercel.json`이 안 바뀌면 스킵해도 됨. 기본은 매 `main` 푸시마다 배포.
4. Deployments에서 `main` 최신 커밋으로 Production Redeploy 한 뒤, production alias commit SHA가 `origin/main`과 같은지 확인.

```bash
gh api repos/gyuniverse-hq/SKN34-Final-Project/commits/main --jq .sha
gh api repos/gyuniverse-hq/SKN34-Final-Project/hooks --jq 'length'   # Git 연결 후 0이 아니어야 함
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
