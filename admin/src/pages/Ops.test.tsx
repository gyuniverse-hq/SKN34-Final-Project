import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { api } from "../api/client";
import { demoResponse } from "../api/demo";
import type { OpsChatbot } from "../api/types";
import { OpsChatbotPage, OpsRecommendationsPage } from "./Ops";

vi.mock("../api/client", () => ({ api: vi.fn() }));

const status: OpsChatbot = {
  configured: true,
  baseUrl: "http://chatbot:8000",
  healthz: { ok: true, status: 200 },
  readyz: { ok: false, status: 503 },
  dependencies: { redis: true, catalog: false, llmConfigured: false },
  runtime: { llmModel: "test-model", promptVersions: { g1: "g1-ko-v7" } },
  trafficStatus: "unconfigured",
  traffic: null,
  langfuseProjectUrl: null,
  error: null,
};

function renderOps(data: OpsChatbot) {
  vi.mocked(api).mockImplementation(async path => path === "/ops/chatbot" ? data : {
    status: "ready", usage: { calls: 4, tokens: 1765, costUsd: null },
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><OpsChatbotPage /></QueryClientProvider>);
}

afterEach(() => vi.clearAllMocks());

it("관리자 추천 집계에서 MLflow의 최근 학습과 구매 A/B 결과를 표시한다", async () => {
  vi.mocked(api).mockImplementation(async (path) => {
    if (path === "/ops/mlflow") return {
      status: "ready",
      training: {
        startedAtMs: 1795584000000, status: "skipped", skipReason: "insufficient_collection_days",
        offlineResult: null, baselineNdcgAt3: null, candidateNdcgAt3: null,
      },
      syntheticTraining: {
        startedAtMs: 1795597200000, status: "candidate_created", skipReason: null,
        offlineResult: "unconfigured", baselineNdcgAt3: 0.63, candidateNdcgAt3: 1,
      },
      ab: {
        startedAtMs: 1795584000000, experimentId: "pilot", result: "pending",
        aSessions: 10, bSessions: 15, aPurchaseRate: 0, bPurchaseRate: null, purchaseLift: null,
      },
    };
    if (path === "/ops/recommendations") return {
      counts: { recommendationImpressions: 0, skincareEvents: 0, cartRecommendationVisits: 0 },
    };
    if (path === "/ops/skincare-serving") return { configured: false };
    return { arPaletteMode: "legacy", arPaletteExperiment: "", cartRecommendationExperiment: "", source: "env" };
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><OpsRecommendationsPage /></QueryClientProvider>);

  const panel = within(screen.getByRole("region", { name: "추천 모델 이력" }));
  const real = within(await panel.findByRole("region", { name: "실사용 데이터" }));
  const synthetic = within(panel.getByRole("region", { name: "합성 데이터" }));
  expect(real.getByText("관찰 기간 부족")).toBeInTheDocument();
  expect(synthetic.getByText("후보 생성")).toBeInTheDocument();
  expect(synthetic.getByText("0.6300 → 1.0000")).toBeInTheDocument();
  expect(panel.getByText("판정 대기")).toBeInTheDocument();
  expect(panel.getByText("10 / 0.00%")).toBeInTheDocument();
  expect(panel.getByText("15 / 미집계")).toBeInTheDocument();

  const archive = within(panel.getByRole("region", { name: "합성 데이터 검증 결과" }));
  expect(archive.getByText("추천 요청 1,000건 · 색상칩 노출 2,590행")).toBeInTheDocument();
  expect(archive.getByText("42.31% (33/78) → 46.15% (36/78)")).toBeInTheDocument();
  const ab = within(archive.getByRole("table", { name: "합성 구매 A/B 그룹별 집계" }));
  expect(within(ab.getByRole("row", { name: /A · 기준 모델/ })).getByText("18.75%")).toBeInTheDocument();
  expect(within(ab.getByRole("row", { name: /B · 후보 모델/ })).getByText("75.00%")).toBeInTheDocument();
});

it("학습 실행 상세와 구매 A/B 이력을 전환한다", async () => {
  vi.mocked(api).mockImplementation(async path => {
    if (!path.startsWith("/ops/mlflow/history?")) return demoResponse(path);
    const training = path.endsWith("=train") ? {
      startedAtMs: 1795597200000, status: "candidate_created", offlineResult: "failed",
      dataAsOf: null, rows: 2590, datasetSha256: null, modelSha256: null,
      developmentRows: 1810, validationRows: 392, evaluationRows: 388,
      baselineNdcgAt3: null, candidateNdcgAt3: null, baselineHitAt1: 33 / 78, candidateHitAt1: 36 / 78,
    } : null;
    const ab = training ? null : {
      startedAtMs: 1795584000000, experimentId: "pilot", result: "pending",
      start: null, end: null, aSessions: 24, bSessions: 27, aPurchases: null, bPurchases: null,
      aPurchaseRate: null, bPurchaseRate: null, purchaseLift: null,
      purchaseLiftCiLow: null, purchaseLiftCiHigh: null,
    };
    return {
      status: "ready", nextPageToken: null,
      runs: [{ runId: training ? "training" : "ab", source: training ? "synthetic" : "db", training, ab }],
    };
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><OpsRecommendationsPage /></QueryClientProvider>);

  const first = await screen.findByText("같은 평가셋에서 기준 추천과 후보 비교");
  const trainingDetails = first.closest("details")!;
  expect(trainingDetails).not.toHaveAttribute("open");
  expect(within(trainingDetails).getByText("합성 데이터")).toBeInTheDocument();
  fireEvent.click(trainingDetails.querySelector("summary")!);
  expect(trainingDetails).toHaveAttribute("open");
  expect(within(trainingDetails).getByText("1위 적중률")).toBeInTheDocument();

  fireEvent.click(screen.getByRole("button", { name: "구매 A/B" }));
  const abDetails = (await screen.findByText("pilot")).closest("details")!;
  fireEvent.click(abDetails.querySelector("summary")!);
  expect(within(abDetails).getByText("판정 대기")).toBeInTheDocument();
  expect(within(abDetails).getByText("24 / 미기록 / 미집계")).toBeInTheDocument();
  expect(screen.queryByText("같은 평가셋에서 기준 추천과 후보 비교")).toBeNull();
});

it("챗봇 운영 상태를 읽고 기존 새로고침으로 다시 조회한다", async () => {
  renderOps({ ...status, langfuseProjectUrl: "https://cloud.langfuse.com/project/example" });
  expect(await screen.findByText("test-model")).toBeInTheDocument();
  expect(screen.getByText("연결 실패")).toBeInTheDocument();
  expect(screen.getByText("g1-ko-v7")).toBeInTheDocument();
  expect(screen.getByText("집계 설정이 필요합니다.")).toBeInTheDocument();
  expect(screen.getByRole("link", { name: /Langfuse 프로젝트/ })).toHaveAttribute(
    "href", "https://cloud.langfuse.com/project/example",
  );
  expect(screen.queryByText(/Neo4j|진단 응답/)).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "새로고침" }));
  await waitFor(() => expect(api).toHaveBeenCalledTimes(4));
  expect(screen.getByText("1,765")).toBeInTheDocument();
  expect(screen.getByText("미집계")).toBeInTheDocument();
});

it("설정되지 않은 프로젝트 링크를 표시하지 않는다", async () => {
  renderOps({ ...status, dependencies: null, runtime: null });
  expect(await screen.findByText("http://chatbot:8000")).toBeInTheDocument();
  expect(screen.queryByRole("link", { name: /Langfuse 프로젝트/ })).toBeNull();
});

it("일반 요청과 검증 요청을 별도로 표시한다", async () => {
  renderOps({
    ...status,
    trafficStatus: "ready",
    traffic: {
      windowHours: 24,
      regular: { requests: 0, serverErrors: 0, averageLatencyMs: null },
      smoke: { requests: 2, serverErrors: 1, averageLatencyMs: 125.5 },
    },
  });
  const regular = within(await screen.findByRole("region", { name: "일반 요청" }));
  const smoke = within(screen.getByRole("region", { name: "검증 요청" }));
  expect(regular.getByText("—")).toBeInTheDocument();
  expect(smoke.getByText("2건")).toBeInTheDocument();
  expect(smoke.getByText("1건 · 50.0%")).toBeInTheDocument();
  expect(smoke.getByText("125.5 ms")).toBeInTheDocument();
});
