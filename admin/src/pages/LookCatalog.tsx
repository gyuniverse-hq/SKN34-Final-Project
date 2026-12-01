import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { api } from "../api/client";
import type { LookCatalogItem, Page } from "../api/types";
import { RefreshStatus } from "../components/RefreshStatus";
import { LoadingError } from "./Commerce";

export default function LookCatalogPage() {
  const cache = useQueryClient();
  const [published, setPublished] = useState("");
  const [lookType, setLookType] = useState("");
  const [cursor, setCursor] = useState("");
  const [history, setHistory] = useState<string[]>([]);
  const q = useQuery({
    queryKey: ["look-catalog", published, lookType, cursor],
    queryFn: () => api<Page<LookCatalogItem>>(`/look-catalog?${new URLSearchParams({
      ...(published ? { published } : {}),
      ...(lookType ? { lookType } : {}),
      ...(cursor ? { cursor } : {}),
    })}`),
  });
  const patch = useMutation({
    mutationFn: ({ id, body }: { id: string; body: { isCatalogPublished?: boolean; catalogPosition?: number } }) =>
      api<LookCatalogItem>(`/look-catalog/${encodeURIComponent(id)}`, {
        method: "PATCH",
        body: JSON.stringify(body),
      }),
    onSuccess: () => void cache.invalidateQueries({ queryKey: ["look-catalog"] }),
  });

  return (
    <>
      <h1>룩 카탈로그</h1>
      <p>카탈로그 공개 여부와 정렬 위치를 관리합니다. 대량 job 실행은 포함하지 않습니다.</p>
      <RefreshStatus updatedAt={q.dataUpdatedAt} fetching={q.isFetching} onRefresh={() => void q.refetch()} />
      <div className="toolbar">
        <label>
          공개
          <select value={published} onChange={(e) => { setPublished(e.target.value); setCursor(""); setHistory([]); }}>
            <option value="">전체</option>
            <option value="true">공개</option>
            <option value="false">비공개</option>
          </select>
        </label>
        <label>
          유형
          <select value={lookType} onChange={(e) => { setLookType(e.target.value); setCursor(""); setHistory([]); }}>
            <option value="">전체</option>
            <option value="style">style</option>
            <option value="celebrity">celebrity</option>
          </select>
        </label>
      </div>
      <LoadingError pending={q.isPending} error={q.error || patch.error} onRetry={() => void q.refetch()} />
      <div className="panel table-wrap">
        <table>
          <thead>
            <tr>
              <th>제목</th>
              <th>유형</th>
              <th>위치</th>
              <th>공개</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {q.data?.items.map((row) => (
              <tr key={row.lookId}>
                <td>
                  <strong>{row.catalogTitle || row.videoTitle || row.lookId}</strong>
                  <small>{row.youtubeId}</small>
                </td>
                <td>{row.lookType || "—"}</td>
                <td>
                  <input
                    type="number"
                    defaultValue={row.catalogPosition ?? ""}
                    style={{ width: 72 }}
                    onBlur={(e) => {
                      const value = e.target.value === "" ? null : Number(e.target.value);
                      if (value === null || Number.isNaN(value) || value === row.catalogPosition) return;
                      patch.mutate({ id: row.lookId, body: { catalogPosition: value } });
                    }}
                  />
                </td>
                <td>{row.isCatalogPublished ? "공개" : "비공개"}</td>
                <td>
                  <button
                    className="secondary"
                    disabled={patch.isPending}
                    onClick={() => {
                      const next = !row.isCatalogPublished;
                      if (!window.confirm(next ? "이 룩을 카탈로그에 공개할까요?" : "카탈로그에서 숨길까요?")) return;
                      patch.mutate({ id: row.lookId, body: { isCatalogPublished: next } });
                    }}
                  >
                    {row.isCatalogPublished ? "비공개" : "공개"}
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        {q.data?.items.length === 0 && <p className="empty">조건에 맞는 룩이 없습니다.</p>}
      </div>
      <div className="pagination">
        <button disabled={!history.length} onClick={() => { setCursor(history.at(-1) || ""); setHistory(history.slice(0, -1)); }}>이전</button>
        <button disabled={!q.data?.nextCursor} onClick={() => { setHistory([...history, cursor]); setCursor(q.data?.nextCursor || ""); }}>다음</button>
      </div>
    </>
  );
}
