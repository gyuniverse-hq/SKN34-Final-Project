import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { api } from "../api/client";
import type { OpsChatbot } from "../api/types";
import { OpsChatbotPage } from "./Ops";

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
