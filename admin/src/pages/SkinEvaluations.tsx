import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { api } from "../api/client";
import type { SkinEvaluationHistory } from "../api/types";
import { RefreshStatus } from "../components/RefreshStatus";
import { LoadingError } from "./Commerce";
import archive from "../data/archived-skin-evaluations.json";

const taskLabels = {
  pore: "모공", pigmentation: "색소침착", wrinkle: "주름", skin_type_roi: "피부 타입", acne: "여드름 (전체 이미지)",
};

const archived = archive.map(({ version, report, results }) => ({
  version,
  report,
  results: results.map(({ task, dataset, target, samples, accuracy, macro_f1 }) => ({
    task: task as keyof typeof taskLabels, dataset, target, samples, accuracy, macroF1: macro_f1,
  })),
  source: "보고서 보관본",
}));

export default function SkinEvaluations() {
  const query = useQuery({
    queryKey: ["skin-evaluations"],
    queryFn: () => api<SkinEvaluationHistory>("/ops/skin-evaluations"),
  });
  const [selected, setSelected] = useState("");
  const history = query.data;
  const byVersion = new Map(archived.map(model => [model.version, model]));
  for (const model of history?.models ?? []) {
    byVersion.set(model.version, { ...model, source: "MLflow" });
  }
  const models = [...byVersion.values()].sort((a, b) =>
    b.version.localeCompare(a.version, "en", { numeric: true }));
  const model = models.find(item => item.version === selected) ?? models[0];
  return <>
    <h1>피부 분석 모델 평가</h1>
    <RefreshStatus updatedAt={query.dataUpdatedAt} fetching={query.isFetching} onRefresh={() => void query.refetch()} />
    <LoadingError pending={query.isPending} error={query.error} onRetry={() => void query.refetch()} />
    {history?.status === "unconfigured" && <p>MLflow 연결이 설정되지 않았습니다.</p>}
    {history?.status === "unavailable" && <p role="alert">MLflow 평가 기록을 읽을 수 없습니다.</p>}
    {history?.status === "ready" && history.models.length === 0 && <p>MLflow에 기록된 피부 분석 모델 평가가 없습니다.</p>}
    {model && <section className="panel">
      <label>조회할 모델 버전{" "}
        <select value={model.version} onChange={e => setSelected(e.target.value)}>
          {models.map(item => <option key={item.version}>{item.version}</option>)}
        </select>
      </label>
      <h2>{model.version} 평가 결과</h2>
      <p>표본 단위는 피부 영역(ROI) 또는 전체 이미지입니다. 평가 데이터와 판정 기준을 함께 확인하세요.</p>
      <div className="table-wrap"><table>
        <thead><tr>{["분석 항목", "평가 데이터", "판정 기준", "표본 수", "정확도", "Macro F1"].map(label =>
          <th key={label} scope="col">{label}</th>)}</tr></thead>
        <tbody>{model.results.map(row => <tr key={row.task}>
          <th scope="row">{taskLabels[row.task]}</th><td>{row.dataset}</td><td>{row.target}</td>
          <td>{row.samples.toLocaleString("ko-KR")}</td><td>{(row.accuracy * 100).toFixed(2)}%</td>
          <td>{row.macroF1.toFixed(4)}</td>
        </tr>)}</tbody>
      </table></div>
      <small>{model.source} · {model.report}</small>
    </section>}
  </>;
}
