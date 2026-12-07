import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { api, apiText } from "../api/client";
import type {
  AccountDeletionSummary,
  ChatbotSmokeResult,
  MembersSummary,
  OpsChatbot,
  OpsChatbotTrafficTotals,
  OpsExperiments,
  OpsMlflow,
  OpsMlflowHistory,
  OpsMlflowTraining,
  OpsModelUsage,
  OpsRecommendations,
  OpsSystem,
  SkincareServingSummary,
} from "../api/types";
import { LoadingError } from "./Commerce";
import { RecommendationValidation } from "./RecommendationValidation";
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

const trainingLabels: Record<string, string> = {
  candidate_created: "후보 생성",
  skipped: "학습 건너뜀",
};
const skipLabels: Record<string, string> = {
  insufficient_collection_days: "관찰 기간 부족",
  insufficient_split_classes_or_comparable_requests: "평가에 필요한 표본 부족",
};
const offlineLabels: Record<string, string> = {
  passed: "통과",
  failed: "기준 미충족",
  unconfigured: "판정 기준 미설정",
};
const abLabels: Record<string, string> = {
  pending: "판정 대기",
  passed: "통과",
  retain_baseline: "기준 추천 유지",
};

function displayRate(rate: number | null, unit = "%") {
  return rate === null ? "미집계" : `${(rate * 100).toFixed(2)}${unit}`;
}

function MlflowTrainingSummary({ training, synthetic = false }: {
  training: OpsMlflowTraining | null;
  synthetic?: boolean;
}) {
  const source = synthetic ? "합성 데이터" : "실사용 데이터";
  return (
    <section aria-label={source}>
      <h4><span className="badge" data-state={synthetic ? "warning" : undefined}>{source}</span></h4>
      {training ? (
        <dl className="ops-dl">
          <div><dt>기록 시각</dt><dd>{new Date(training.startedAtMs).toLocaleString("ko-KR")}</dd></div>
          <div><dt>상태</dt><dd>{trainingLabels[training.status ?? ""] ?? "확인 필요"}</dd></div>
          {training.skipReason && <div><dt>건너뜀 사유</dt><dd>{skipLabels[training.skipReason] ?? "상세 확인 필요"}</dd></div>}
          {training.offlineResult && <div><dt>오프라인 평가</dt><dd>{offlineLabels[training.offlineResult] ?? "확인 필요"}</dd></div>}
          {training.candidateNdcgAt3 !== null && <div><dt>NDCG@3 (기준 → 후보)</dt><dd>{training.baselineNdcgAt3?.toFixed(4) ?? "미집계"} → {training.candidateNdcgAt3.toFixed(4)}</dd></div>}
        </dl>
      ) : <p>기록된 학습이 없습니다.</p>}
    </section>
  );
}

function MlflowResults({ training, syntheticTraining, ab, status }: OpsMlflow) {
  if (status === "unconfigured") return <p>MLflow 내부 접속 주소가 설정되지 않았습니다.</p>;
  if (status === "unavailable") return <p role="status">지금은 MLflow에 접속할 수 없습니다.</p>;
  return (
    <>
      <h3>최근 학습</h3>
      <MlflowTrainingSummary training={training} />
      <MlflowTrainingSummary training={syntheticTraining} synthetic />
      <h3>최근 구매 A/B 집계</h3>
      {ab ? (
        <dl className="ops-dl">
          <div><dt>기록 시각</dt><dd>{new Date(ab.startedAtMs).toLocaleString("ko-KR")}</dd></div>
          <div><dt>실험 ID</dt><dd>{ab.experimentId ?? "미확인"}</dd></div>
          <div><dt>판정</dt><dd>{abLabels[ab.result ?? ""] ?? "확인 필요"}</dd></div>
          <div><dt>A 그룹 세션 / 구매율</dt><dd>{ab.aSessions?.toLocaleString("ko-KR") ?? "미집계"} / {displayRate(ab.aPurchaseRate)}</dd></div>
          <div><dt>B 그룹 세션 / 구매율</dt><dd>{ab.bSessions?.toLocaleString("ko-KR") ?? "미집계"} / {displayRate(ab.bPurchaseRate)}</dd></div>
          <div><dt>구매율 차이 (B − A)</dt><dd>{displayRate(ab.purchaseLift, "%p")}</dd></div>
        </dl>
      ) : <p>기록된 구매 A/B 집계가 없습니다.</p>}
    </>
  );
}

function historyNumber(value: number | null) {
  return value?.toLocaleString("ko-KR") ?? "미기록";
}

function historyDate(value: number | string | null) {
  return value === null ? "미기록" : new Date(value).toLocaleString("ko-KR");
}

function TrainingDetails({ run }: { run: OpsMlflowTraining }) {
  const hasComparison = run.baselineNdcgAt3 !== null || run.candidateNdcgAt3 !== null ||
    run.baselineHitAt1 !== null || run.candidateHitAt1 !== null;
  return (
    <>
      <dl className="ops-dl">
        <div><dt>데이터셋 해시</dt><dd><code className="mlflow-run-id">{run.datasetSha256 ?? "미기록"}</code></dd></div>
        <div><dt>데이터 추출 기준</dt><dd>{historyDate(run.dataAsOf)}</dd></div>
        <div><dt>후보 모델 버전</dt><dd><code title={run.modelSha256 ?? undefined}>{run.modelSha256?.slice(0, 16) ?? "미기록"}</code></dd></div>
        <div><dt>비교 기준</dt><dd>{run.baseline === "recorded-rule-rank" ? "기존 룰 추천" : run.baseline ?? "미기록"}</dd></div>
        {run.rows !== null && <div><dt>전체 노출</dt><dd>{historyNumber(run.rows)}</dd></div>}
        {run.developmentRows !== null && <div><dt>학습 / 검증 / 평가 노출</dt><dd>{historyNumber(run.developmentRows)} / {historyNumber(run.validationRows)} / {historyNumber(run.evaluationRows)}</dd></div>}
        {run.skipReason && <div><dt>건너뜀 사유</dt><dd>{skipLabels[run.skipReason] ?? "상세 확인 필요"}</dd></div>}
        {run.offlineResult && <div><dt>오프라인 판정</dt><dd>{offlineLabels[run.offlineResult] ?? "확인 필요"}</dd></div>}
      </dl>
      {hasComparison && (
        <table className="mlflow-score-table">
          <caption>같은 평가셋에서 기준 추천과 후보 비교</caption>
          <thead><tr><th scope="col">지표</th><th scope="col">기준</th><th scope="col">후보</th></tr></thead>
          <tbody>
            <tr><th scope="row">NDCG@3</th><td>{run.baselineNdcgAt3?.toFixed(4) ?? "미집계"}</td><td>{run.candidateNdcgAt3?.toFixed(4) ?? "미집계"}</td></tr>
            <tr><th scope="row">1위 적중률</th><td>{displayRate(run.baselineHitAt1)}</td><td>{displayRate(run.candidateHitAt1)}</td></tr>
          </tbody>
        </table>
      )}
    </>
  );
}

function AbDetails({ run }: { run: NonNullable<OpsMlflow["ab"]> }) {
  return (
    <dl className="ops-dl">
      <div><dt>실험 기간</dt><dd>{historyDate(run.start)} ~ {historyDate(run.end)}</dd></div>
      <div><dt>A 그룹 세션 / 구매 세션 / 구매율</dt><dd>{historyNumber(run.aSessions)} / {historyNumber(run.aPurchases)} / {displayRate(run.aPurchaseRate)}</dd></div>
      <div><dt>B 그룹 세션 / 구매 세션 / 구매율</dt><dd>{historyNumber(run.bSessions)} / {historyNumber(run.bPurchases)} / {displayRate(run.bPurchaseRate)}</dd></div>
      <div><dt>구매율 차이 (B − A)</dt><dd>{displayRate(run.purchaseLift, "%p")}</dd></div>
      {run.purchaseLiftCiLow !== null && run.purchaseLiftCiHigh !== null && (
        <div><dt>차이의 95% 신뢰구간</dt><dd>{displayRate(run.purchaseLiftCiLow, "%p")} ~ {displayRate(run.purchaseLiftCiHigh, "%p")}</dd></div>
      )}
    </dl>
  );
}

function MlflowHistory() {
  const [stage, setStage] = useState<"train" | "experiment">("train");
  const [tokens, setTokens] = useState<string[]>([]);
  const pageToken = tokens.at(-1);
  const history = useQuery({
    queryKey: ["ops-mlflow-history", stage, pageToken],
    queryFn: () => {
      const params = new URLSearchParams({ stage });
      if (pageToken) params.set("pageToken", pageToken);
      return api<OpsMlflowHistory>(`/ops/mlflow/history?${params}`);
    },
  });
  const nextPage = history.data?.nextPageToken;

  return (
    <div className="mlflow-history">
      <h3>실행 이력</h3>
      <p className="admin-hint">실행을 펼쳐 상세 결과를 확인하세요.</p>
      <div className="toolbar" role="group" aria-label="이력 종류">
        <button type="button" className="secondary" aria-pressed={stage === "train"} onClick={() => { if (stage !== "train") { setStage("train"); setTokens([]); } }}>학습 실행</button>
        <button type="button" className="secondary" aria-pressed={stage === "experiment"} onClick={() => { if (stage !== "experiment") { setStage("experiment"); setTokens([]); } }}>구매 A/B</button>
      </div>
      <LoadingError pending={history.isPending} error={history.error} onRetry={() => void history.refetch()} />
      {history.data?.status === "unconfigured" && <p>MLflow 내부 접속 주소가 설정되지 않았습니다.</p>}
      {history.data?.status === "unavailable" && <p role="status">지금은 MLflow 이력을 가져올 수 없습니다.</p>}
      {history.data?.status === "ready" && (
        <>
          {history.data.runs.length === 0 && <p>이 페이지에 실행 기록이 없습니다.</p>}
          {history.data.runs.map(({ runId, source, training, ab }) => {
            const recordedAt = training?.startedAtMs ?? ab?.startedAtMs ?? null;
            const status = training ? trainingLabels[training.status ?? ""] : abLabels[ab?.result ?? ""];
            return (
              <details key={runId} className="mlflow-run">
                <summary>
                  <span className="mlflow-run-summary">
                    <span>{historyDate(recordedAt)}</span>
                    <span className="badge" data-state={source === "synthetic" ? "warning" : undefined}>{source === "synthetic" ? "합성 데이터" : "실사용 데이터"}</span>
                    <strong>{status ?? "확인 필요"}</strong>
                    {ab?.experimentId && <span>{ab.experimentId}</span>}
                  </span>
                </summary>
                {training && <TrainingDetails run={training} />}
                {ab && <AbDetails run={ab} />}
              </details>
            );
          })}
          {(tokens.length > 0 || nextPage) && (
            <div className="toolbar" aria-label="실행 이력 페이지">
              <button type="button" className="secondary" disabled={tokens.length === 0} onClick={() => setTokens(current => current.slice(0, -1))}>이전 페이지</button>
              <button type="button" className="secondary" disabled={!nextPage || nextPage === pageToken} onClick={() => { if (nextPage) setTokens(current => [...current, nextPage]); }}>다음 페이지</button>
            </div>
          )}
        </>
      )}
    </div>
  );
}

export function OpsRecommendationsPage() {
  const cache = useQueryClient();
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const params = useMemo(() => {
    const search = new URLSearchParams();
    if (from) search.set("from", from);
    if (to) search.set("to", to);
    return search.toString();
  }, [from, to]);
  const q = useQuery({
    queryKey: ["ops-recommendations", from, to],
    queryFn: () => api<OpsRecommendations>(`/ops/recommendations${params ? `?${params}` : ""}`),
  });
  const serving = useQuery({
    queryKey: ["ops-skincare-serving"],
    queryFn: () => api<SkincareServingSummary>("/ops/skincare-serving"),
  });
  const experiments = useQuery({
    queryKey: ["ops-experiments"],
    queryFn: () => api<OpsExperiments>("/ops/experiments"),
  });
  const mlflow = useQuery({
    queryKey: ["ops-mlflow"],
    queryFn: () => api<OpsMlflow>("/ops/mlflow"),
  });
  const [draft, setDraft] = useState<OpsExperiments | null>(null);
  const current = draft ?? experiments.data;
  const save = useMutation({
    mutationFn: () => api<OpsExperiments>("/ops/experiments", {
      method: "PUT",
      body: JSON.stringify({
        arPaletteMode: current!.arPaletteMode,
        arPaletteExperiment: current!.arPaletteExperiment,
        cartRecommendationExperiment: current!.cartRecommendationExperiment,
      }),
    }),
    onSuccess: (data) => {
      setDraft(null);
      cache.setQueryData(["ops-experiments"], data);
      void cache.invalidateQueries({ queryKey: ["ops-recommendations"] });
    },
  });

  return (
    <>
      <h1>추천 집계</h1>
      <RefreshStatus
        updatedAt={q.dataUpdatedAt}
        fetching={q.isFetching || experiments.isFetching || serving.isFetching || mlflow.isFetching}
        onRefresh={() => { void q.refetch(); void experiments.refetch(); void serving.refetch(); void mlflow.refetch(); void cache.invalidateQueries({ queryKey: ["ops-mlflow-history"] }); }}
      />
      <div className="toolbar">
        <label>시작일<input type="date" value={from} onChange={(e) => setFrom(e.target.value)} /></label>
        <label>종료일<input type="date" value={to} onChange={(e) => setTo(e.target.value)} /></label>
        <button
          type="button"
          className="secondary"
          onClick={() => {
            void apiText(`/ops/recommendations.csv${params ? `?${params}` : ""}`).then((text) => {
              const blob = new Blob([text], { type: "text/csv" });
              const url = URL.createObjectURL(blob);
              const a = document.createElement("a");
              a.href = url;
              a.download = "recommendations.csv";
              a.click();
              URL.revokeObjectURL(url);
            });
          }}
        >CSV 다운로드</button>
      </div>
      <LoadingError pending={q.isPending} error={q.error} />
      {q.data && (
        <section className="panel" aria-labelledby="recommendation-activity-title">
          <div className="panel-heading">
            <h2 id="recommendation-activity-title">이용 건수</h2>
          </div>
          <dl className="recommendation-counts">
            {([
              ["스킨케어 추천 노출", "추천 카드가 화면에 보인 횟수", q.data.counts.recommendationImpressions],
              ["스킨케어 추천 상품 반응", "상세·장바구니 등 기록된 행동", q.data.counts.skincareEvents],
              ["장바구니 추천 방문", "실험 참여자가 장바구니를 연 횟수", q.data.counts.cartRecommendationVisits],
            ] as const).map(([label, description, count]) => (
              <div key={label}>
                <dt>{label}<small>{description}</small></dt>
                <dd>{count.toLocaleString("ko-KR")} <small>건</small></dd>
              </div>
            ))}
          </dl>
        </section>
      )}
      <section className="panel">
        <h2>스킨케어 serving</h2>
        <LoadingError pending={serving.isPending} error={serving.error} onRetry={() => void serving.refetch()} />
        {serving.data && (serving.data.configured ? (
          <dl className="ops-dl">
            <div><dt>data_version</dt><dd>{serving.data.dataVersion}</dd></div>
            <div><dt>payload 키</dt><dd>{serving.data.payloadKeys.join(", ") || "—"}</dd></div>
            <div><dt>대략 크기</dt><dd>{serving.data.payloadBytes?.toLocaleString("ko-KR") ?? "—"} bytes</dd></div>
          </dl>
        ) : <p>게시된 serving 행이 없습니다. 파일 publish는 job으로 유지합니다.</p>)}
      </section>
      <section className="panel" aria-labelledby="recommendation-mlflow-title">
        <h2 id="recommendation-mlflow-title">추천 모델 이력</h2>
        <LoadingError pending={mlflow.isPending} error={mlflow.error} onRetry={() => void mlflow.refetch()} />
        {mlflow.data && <MlflowResults {...mlflow.data} />}
        <RecommendationValidation />
        <MlflowHistory />
      </section>
      <section className="panel">
        <h2>실험 설정</h2>
        <LoadingError pending={experiments.isPending} error={experiments.error || save.error} />
        {current && (
          <form className="toolbar" onSubmit={(e) => { e.preventDefault(); if (window.confirm("실험 설정을 저장할까요? 재배포 없이 반영됩니다.")) save.mutate(); }}>
            <label>
              AR 팔레트 모드
              <select
                value={current.arPaletteMode}
                onChange={(e) => setDraft({ ...current, arPaletteMode: e.target.value as OpsExperiments["arPaletteMode"] })}
              >
                {(["legacy", "collect", "model", "experiment"] as const).map((mode) => <option key={mode} value={mode}>{mode}</option>)}
              </select>
            </label>
            <label>
              AR 실험명
              <input
                value={current.arPaletteExperiment}
                maxLength={16}
                onChange={(e) => setDraft({ ...current, arPaletteExperiment: e.target.value })}
              />
            </label>
            <label>
              장바구니 실험명
              <input
                value={current.cartRecommendationExperiment}
                maxLength={16}
                onChange={(e) => setDraft({ ...current, cartRecommendationExperiment: e.target.value })}
              />
            </label>
            <button disabled={save.isPending}>저장</button>
            <span className="badge">{current.source === "override" ? "DB 오버라이드" : "환경변수"}</span>
          </form>
        )}
      </section>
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
  const smoke = useMutation({
    mutationFn: () => api<ChatbotSmokeResult>("/ops/chatbot/smoke", { method: "POST" }),
    onSuccess: () => { void q.refetch(); },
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
            <div><dt>챗봇 API 주소</dt><dd>{q.data.baseUrl || "—"}</dd></div>
            <div><dt>서버 응답</dt><dd><ProbeStatus probe={q.data.healthz} /></dd></div>
            <div><dt>요청 처리 준비</dt><dd><ProbeStatus probe={q.data.readyz} /></dd></div>
            <div><dt>Redis</dt><dd><DependencyStatus status={dependencies?.redis} unknown={dependencies?.redis === null ? "미설정" : undefined} /></dd></div>
            <div><dt>카탈로그 API</dt><dd><DependencyStatus status={dependencies?.catalog} /></dd></div>
            <div><dt>LLM 설정</dt><dd><DependencyStatus status={dependencies?.llmConfigured} positive="설정됨" negative="미설정" /></dd></div>
            <div><dt>LLM 모델</dt><dd>{runtime?.llmModel || "미확인"}</dd></div>
            <div><dt>G1 프롬프트 버전</dt><dd>{runtime?.promptVersions.g1 || "미확인"}</dd></div>
            <div><dt>지식 상담 프롬프트 버전</dt><dd>{runtime?.promptVersions.knowledge || "미확인"}</dd></div>
          </dl>
          {q.data.langfuseProjectUrl && (
            <p><a href={q.data.langfuseProjectUrl} target="_blank" rel="noopener noreferrer">Langfuse 프로젝트 열기 ↗</a></p>
          )}
          <button
            disabled={smoke.isPending}
            onClick={() => {
              if (!window.confirm("검증 요청(스모크) 1회를 서버에서 기록할까요? LLM은 호출하지 않습니다.")) return;
              smoke.mutate();
            }}
          >
            검증 요청 1회
          </button>
          {smoke.data && (
            <p role="status">
              {smoke.data.ok
                ? `성공 · HTTP ${smoke.data.status ?? "—"} · ${smoke.data.latencyMs ?? "—"} ms`
                : `실패 · ${smoke.data.detail || "설정을 확인하세요"}`}
            </p>
          )}
          {smoke.error && <p className="form-error" role="alert">{smoke.error instanceof Error ? smoke.error.message : "스모크 실패"}</p>}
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
  const members = useQuery({
    queryKey: ["ops-members-summary"],
    queryFn: () => api<MembersSummary>("/ops/members-summary"),
  });
  const deletions = useQuery({
    queryKey: ["ops-account-deletions"],
    queryFn: () => api<AccountDeletionSummary>("/ops/account-deletions"),
  });
  return (
    <>
      <h1>시스템</h1>
      <RefreshStatus
        updatedAt={q.dataUpdatedAt}
        fetching={q.isFetching || members.isFetching || deletions.isFetching}
        onRefresh={() => { void q.refetch(); void members.refetch(); void deletions.refetch(); }}
      />
      <LoadingError pending={q.isPending} error={q.error} />
      {q.data && (
        <div className="panel">
          <dl className="ops-dl">
            <div><dt>실행 환경</dt><dd>{q.data.env}</dd></div>
            <div><dt>관리자 API</dt><dd>{q.data.adminEnabled ? "활성" : "비활성"}</dd></div>
            <div><dt>DB 마이그레이션</dt><dd>{q.data.alembicHead || "마이그레이션 버전 확인 필요"}</dd></div>
            <div>
              <dt>립 평가 저장소</dt>
              <dd>
                {q.data.lipEvalDir}{" "}
                <span className="badge">{q.data.lipEvalDirExists ? "경로 확인됨" : "경로 없음"}</span>
              </dd>
            </div>
            <div><dt>자연스러움 채점 모델</dt><dd>{q.data.llmConfigured ? "설정됨" : "API의 LLM 키와 모델 설정 필요"}</dd></div>
            <div><dt>웹 허용 주소</dt><dd>{q.data.corsOriginCount}개</dd></div>
          </dl>
        </div>
      )}
      {q.data && (
        <section className="panel mlflow-panel">
          <div className="mlflow-panel-head">
            <div className="mlflow-panel-title">
              <h2>MLflow</h2>
              <span className="badge">{q.data.mlflowUrl ? "링크 설정됨" : "클러스터 내부"}</span>
            </div>
            {q.data.mlflowUrl ? (
              <a className="mlflow-open" href={q.data.mlflowUrl} target="_blank" rel="noopener noreferrer">
                MLflow 열기 ↗
              </a>
            ) : null}
          </div>
          {q.data.mlflowUrl ? (
            <p className="mlflow-panel-copy">설정된 주소로 실험 추적 UI에 연결합니다.</p>
          ) : (
            <>
              <p className="mlflow-panel-copy">
                운영 MLflow는 클러스터 안에서만 접근됩니다. 로컬에서 보려면 포트포워드 후 브라우저로 여세요.
              </p>
              <ol className="mlflow-steps">
                <li>
                  <span>터미널</span>
                  <code className="mlflow-code">kubectl -n vishue port-forward svc/vishue-mlflow 5000:5000</code>
                </li>
                <li>
                  <span>브라우저</span>
                  <a href="http://127.0.0.1:5000" target="_blank" rel="noopener noreferrer">http://127.0.0.1:5000</a>
                </li>
              </ol>
              <p className="admin-hint">상시 링크가 필요하면 API에 <code>ADMIN_MLFLOW_URL</code>을 넣으면 됩니다. 외부 공개 프록시는 기본으로 열지 않습니다.</p>
            </>
          )}
        </section>
      )}
      <section className="panel">
        <h2>회원 요약</h2>
        <LoadingError pending={members.isPending} error={members.error} onRetry={() => void members.refetch()} />
        {members.data && (
          <dl className="ops-dl">
            <div><dt>회원 수</dt><dd>{members.data.membersTotal.toLocaleString("ko-KR")}</dd></div>
            <div><dt>약관 {members.data.termsVersion}</dt><dd>동의 {members.data.termsCurrent} · 구버전 {members.data.termsOutdated}</dd></div>
            <div><dt>출석 스탬프</dt><dd>{members.data.attendanceStamps.toLocaleString("ko-KR")}</dd></div>
            <div><dt>리워드 쿠폰</dt><dd>{members.data.rewardCoupons.toLocaleString("ko-KR")}</dd></div>
            <div><dt>스킨 체험</dt><dd>{members.data.skinTrialRun.toLocaleString("ko-KR")}</dd></div>
            <div><dt>스킨 구독 활성</dt><dd>{members.data.skinSubscriptionActive.toLocaleString("ko-KR")}</dd></div>
          </dl>
        )}
      </section>
      <section className="panel">
        <h2>계정 삭제 큐</h2>
        <LoadingError pending={deletions.isPending} error={deletions.error} onRetry={() => void deletions.refetch()} />
        {deletions.data && (
          <dl className="ops-dl">
            <div><dt>대기</dt><dd>{deletions.data.pending}</dd></div>
            <div><dt>처리 중</dt><dd>{deletions.data.inProgress}</dd></div>
            <div><dt>재시도 필요</dt><dd>{deletions.data.retryRequired}</dd></div>
            <div><dt>완료</dt><dd>{deletions.data.done}</dd></div>
            <div><dt>최근 오류 코드</dt><dd>{deletions.data.recentErrors.join(", ") || "없음"}</dd></div>
          </dl>
        )}
      </section>
    </>
  );
}
