import { useQuery } from "@tanstack/react-query";
import { api } from "../api/client";
import type { OpsChatbot, OpsChatbotTrafficTotals, OpsModelUsage, OpsRecommendations, OpsSystem } from "../api/types";
import { LoadingError } from "./Commerce";

import { RefreshStatus } from "../components/RefreshStatus";

function ProbeStatus({ probe }: { probe: OpsChatbot["healthz"] }) {
  return <span className="badge" data-state={probe && !probe.ok ? "warning" : undefined}>
    {probe ? `${probe.ok ? "정상" : probe.status ? "점검 필요" : "연결 실패"}${probe.status ? ` · HTTP ${probe.status}` : ""}` : "미확인"}
  </span>;
}

function DependencyStatus({ status, positive = "연결됨", negative = "연결 실패", unknown = "미확인" }: {
  status?: boolean | null;
  positive?: string;
  negative?: string;
  unknown?: string;
}) {
  return <span className="badge" data-state={status === false ? "warning" : undefined}>
    {status == null ? unknown : status ? positive : negative}
  </span>;
}

function TrafficTotals({ title, totals }: { title: string; totals: OpsChatbotTrafficTotals }) {
  const errorRate = totals.requests ? (100 * totals.serverErrors / totals.requests).toFixed(1) : null;
  return (
    <section aria-label={title}>
      <h3>{title}</h3>
      <dl className="chatbot-metrics">
        <div><dt>요청 수</dt><dd>{totals.requests.toLocaleString("ko-KR")}건</dd></div>
        <div><dt>서버 오류 (5xx)</dt><dd>{totals.serverErrors.toLocaleString("ko-KR")}건{errorRate !== null && ` · ${errorRate}%`}</dd></div>
        <div><dt>평균 응답 시간</dt><dd>{totals.averageLatencyMs === null ? "—" : `${totals.averageLatencyMs.toLocaleString("ko-KR")} ms`}</dd></div>
      </dl>
    </section>
  );
}

export function OpsRecommendationsPage() {
  const q = useQuery({
    queryKey: ["ops-recommendations"],
    queryFn: () => api<OpsRecommendations>("/ops/recommendations"),
  });
  return (
    <>
      <h1>추천 집계</h1>
      <RefreshStatus updatedAt={q.dataUpdatedAt} fetching={q.isFetching} onRefresh={() => void q.refetch()} />
      <LoadingError pending={q.isPending} error={q.error} />
      {q.data && (
        <section className="panel" aria-labelledby="recommendation-activity-title">
          <div className="panel-heading">
            <h2 id="recommendation-activity-title">누적 이용 건수</h2>
          </div>
          <dl className="recommendation-counts">
            {([
              ["스킨케어 추천 노출", "스킨케어 추천 카드가 화면에 보인 횟수", q.data.counts.recommendationImpressions],
              ["스킨케어 추천 상품 반응", "추천 상품 상세 보기, 장바구니 담기 등 기록된 행동", q.data.counts.skincareEvents],
              ["장바구니 추천 방문", "실험 참여자가 상품이 담긴 장바구니를 연 횟수", q.data.counts.cartRecommendationVisits],
            ] as const).map(([label, description, count]) => (
              <div key={label}>
                <dt>{label}<small>{description}</small></dt>
                <dd>{count.toLocaleString("ko-KR")} <small>건</small></dd>
              </div>
            ))}
          </dl>
          <details className="recommendation-settings">
            <summary>실험 설정</summary>
            <dl className="ops-dl">
              <div><dt>AR 팔레트 모드</dt><dd>{q.data.arPaletteMode}</dd></div>
              <div><dt>AR 실험</dt><dd>{q.data.arPaletteExperiment || "미설정"}</dd></div>
              <div><dt>장바구니 실험</dt><dd>{q.data.cartRecommendationExperiment || "미설정"}</dd></div>
            </dl>
          </details>
        </section>
      )}
    </>
  );
}

export function OpsChatbotPage() {
  const q = useQuery({
    queryKey: ["ops-chatbot"],
    queryFn: () => api<OpsChatbot>("/ops/chatbot"),
    refetchInterval: 30_000,
  });
  const model = useQuery({
    queryKey: ["ops-chatbot-model-usage"],
    queryFn: () => api<OpsModelUsage>("/ops/chatbot/model-usage"),
    staleTime: 60_000,
    refetchInterval: 120_000,
  });
  const usage = model.data?.usage;
  const dependencies = q.data?.dependencies;
  const runtime = q.data?.runtime;
  return (
    <>
      <h1>챗봇 운영</h1>
      <RefreshStatus updatedAt={q.dataUpdatedAt} fetching={q.isFetching || model.isFetching} onRefresh={() => { void q.refetch(); void model.refetch(); }} />
      <LoadingError pending={q.isPending} error={q.error} />
      {q.data && (
        <div className="panel">
          {!q.data.configured && (
            <p className="form-error">챗봇 주소가 설정되지 않았습니다. API의 CHATBOT_BASE_URL을 확인하세요.</p>
          )}
          <dl className="ops-dl">
            <div>
              <dt>챗봇 API 주소</dt>
              <dd>{q.data.baseUrl || "—"}</dd>
            </div>
            <div>
              <dt>서버 응답</dt>
              <dd><ProbeStatus probe={q.data.healthz} /></dd>
            </div>
            <div>
              <dt>요청 처리 준비</dt>
              <dd><ProbeStatus probe={q.data.readyz} /></dd>
            </div>
            <div>
              <dt>Redis</dt>
              <dd><DependencyStatus status={dependencies?.redis} unknown={dependencies?.redis === null ? "미설정" : undefined} /></dd>
            </div>
            <div>
              <dt>카탈로그 API</dt>
              <dd><DependencyStatus status={dependencies?.catalog} /></dd>
            </div>
            <div>
              <dt>LLM 설정</dt>
              <dd><DependencyStatus status={dependencies?.llmConfigured} positive="설정됨" negative="미설정" /></dd>
            </div>
            <div>
              <dt>LLM 모델</dt>
              <dd>{runtime?.llmModel || "미확인"}</dd>
            </div>
            <div>
              <dt>G1 프롬프트 버전</dt>
              <dd>{runtime?.promptVersions.g1 || "미확인"}</dd>
            </div>
            <div>
              <dt>지식 상담 프롬프트 버전</dt>
              <dd>{runtime?.promptVersions.knowledge || "미확인"}</dd>
            </div>
          </dl>
          {q.data.langfuseProjectUrl && (
            <p><a href={q.data.langfuseProjectUrl} target="_blank" rel="noopener noreferrer">Langfuse 프로젝트 열기 ↗</a></p>
          )}
          <p>G1 오프라인 평가는 <a href="https://github.com/gyuniverse-hq/SKN34-Final-Project/tree/develop/docs/ai-alignment/04_llm_stage4_evaluation">평가 가이드</a>를 참고하세요.</p>
        </div>
      )}
      <section className="panel chatbot-stats" aria-label="모델 사용량">
        <h2>최근 24시간 모델 사용량</h2>
        <p className="chatbot-stats-note">Langfuse에 기록된 일반·검증 요청의 모델 호출을 합산합니다.</p>
        <LoadingError pending={model.isPending} error={model.error} onRetry={() => void model.refetch()} />
        {model.data?.status === "unconfigured" && <p>모델 사용량 집계 설정이 필요합니다.</p>}
        {model.data?.status === "unavailable" && <p role="status">Langfuse 집계를 불러오지 못했습니다. 새로고침으로 다시 조회하세요.</p>}
        {usage && <dl className="chatbot-metrics">
          <div><dt>모델 호출</dt><dd>{usage.calls.toLocaleString("ko-KR")}회</dd></div>
          <div><dt>사용 토큰</dt><dd>{usage.tokens?.toLocaleString("ko-KR") ?? "미집계"}</dd></div>
          <div>
            <dt>추정 비용 (USD)</dt>
            <dd>{usage.costUsd == null ? "미집계" : usage.costUsd > 0 && usage.costUsd < .0001
              ? "0.0001 미만"
              : usage.costUsd.toLocaleString("ko-KR", { minimumFractionDigits: 2, maximumFractionDigits: 4 })}</dd>
          </div>
        </dl>}
      </section>
      {q.data && (
        <div className="panel chatbot-stats">
          <h2>최근 24시간 챗봇 요청</h2>
          {q.data.traffic ? <>
            <TrafficTotals title="일반 요청" totals={q.data.traffic.regular} />
            <TrafficTotals title="검증 요청" totals={q.data.traffic.smoke} />
          </> : <p>{q.data.trafficStatus === "unavailable" ? "집계를 불러오지 못했습니다." : "집계 설정이 필요합니다."}</p>}
        </div>
      )}
    </>
  );
}

export function OpsSystemPage() {
  const q = useQuery({
    queryKey: ["ops-system"],
    queryFn: () => api<OpsSystem>("/ops/system"),
  });
  return (
    <>
      <h1>시스템</h1>
      <RefreshStatus updatedAt={q.dataUpdatedAt} fetching={q.isFetching} onRefresh={() => void q.refetch()} />
      <LoadingError pending={q.isPending} error={q.error} />
      {q.data && (
        <div className="panel">
          <dl className="ops-dl">
            <div>
              <dt>실행 환경</dt>
              <dd>{q.data.env}</dd>
            </div>
            <div>
              <dt>관리자 API</dt>
              <dd>{q.data.adminEnabled ? "활성" : "비활성"}</dd>
            </div>
            <div>
              <dt>DB 마이그레이션</dt>
              <dd>{q.data.alembicHead || "마이그레이션 버전 확인 필요"}</dd>
            </div>
            <div>
              <dt>립 평가 저장소</dt>
              <dd>
                {q.data.lipEvalDir}{" "}
                <span className="badge">
                  {q.data.lipEvalDirExists ? "경로 확인됨" : "경로 없음"}
                </span>
              </dd>
            </div>
            <div>
              <dt>자연스러움 채점 모델</dt>
              <dd>{q.data.llmConfigured ? "설정됨" : "API의 LLM 키와 모델 설정 필요"}</dd>
            </div>
            <div>
              <dt>웹 허용 주소</dt>
              <dd>{q.data.corsOriginCount}개</dd>
            </div>
          </dl>
        </div>
      )}
    </>
  );
}
