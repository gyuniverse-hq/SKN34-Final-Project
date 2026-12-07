import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { api } from "../api/client";
import SkinEvaluations from "./SkinEvaluations";

vi.mock("../api/client", () => ({ api: vi.fn() }));

it("모델을 선택하면 해당 버전의 평가 기준과 점수를 표시한다", async () => {
  vi.mocked(api).mockResolvedValue({
    status: "ready",
    models: ["v3", "v4"].map(version => ({
      version: "skin-analysis-" + version, report: version + ".md", results: [{
        task: "pore", target: version === "v3" ? "0~5등급" : "양호 / 유의",
        dataset: "스마트폰 ROI", samples: 822, accuracy: version === "v3" ? 0.49 : 0.73,
        macroF1: 0.6, checkpointSha256: "a".repeat(64),
      }],
    })),
  });
  render(<QueryClientProvider client={new QueryClient()}><SkinEvaluations /></QueryClientProvider>);
  expect(await screen.findByRole("heading", { name: "skin-analysis-v4.1 평가 결과" })).toBeInTheDocument();
  expect(screen.getByText("여드름 (전체 이미지)")).toBeInTheDocument();
  expect(screen.getByText("88.34%")).toBeInTheDocument();
  expect(screen.getByText(/보고서 보관본/)).toBeInTheDocument();

  const versions = screen.getByLabelText("조회할 모델 버전");
  fireEvent.change(versions, { target: { value: "skin-analysis-v4" } });
  expect(await screen.findByText("73.00%")).toBeInTheDocument();
  expect(screen.getByText("MLflow · v4.md")).toBeInTheDocument();
  expect(screen.queryByText("여드름 (전체 이미지)")).toBeNull();

  fireEvent.change(versions, { target: { value: "skin-analysis-v3" } });
  expect(screen.getByText("0~5등급")).toBeInTheDocument();
  expect(screen.getByText("49.00%")).toBeInTheDocument();
  expect(screen.queryByText("73.00%")).not.toBeInTheDocument();
  fireEvent.change(versions, { target: { value: "skin-analysis-v4.1" } });
  expect(screen.getByText("88.34%")).toBeInTheDocument();
  expect(api).toHaveBeenCalledWith("/ops/skin-evaluations");
});
