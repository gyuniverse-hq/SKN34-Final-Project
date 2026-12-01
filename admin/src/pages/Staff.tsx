import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { api } from "../api/client";
import type { Role, StaffListItem } from "../api/types";
import { RefreshStatus } from "../components/RefreshStatus";
import { LoadingError } from "./Commerce";

export default function StaffPage() {
  const cache = useQueryClient();
  const [userId, setUserId] = useState("");
  const [role, setRole] = useState<Role>("viewer");
  const q = useQuery({
    queryKey: ["staff"],
    queryFn: () => api<{ items: StaffListItem[] }>("/staff"),
  });
  const grant = useMutation({
    mutationFn: () => api(`/staff/${encodeURIComponent(userId.trim())}`, {
      method: "PUT",
      body: JSON.stringify({ role }),
    }),
    onSuccess: () => {
      setUserId("");
      void cache.invalidateQueries({ queryKey: ["staff"] });
    },
  });
  const revoke = useMutation({
    mutationFn: (id: string) => api(`/staff/${encodeURIComponent(id)}`, { method: "DELETE" }),
    onSuccess: () => void cache.invalidateQueries({ queryKey: ["staff"] }),
  });

  return (
    <>
      <h1>직원</h1>
      <p>약관에 동의한 회원에게 관리자·조회자 역할을 부여합니다.</p>
      <RefreshStatus updatedAt={q.dataUpdatedAt} fetching={q.isFetching} onRefresh={() => void q.refetch()} />
      <form
        className="panel toolbar"
        onSubmit={(e) => {
          e.preventDefault();
          if (!userId.trim()) return;
          if (!window.confirm(`${userId.trim()}에게 ${role === "admin" ? "관리자" : "조회자"} 역할을 부여할까요?`)) return;
          grant.mutate();
        }}
      >
        <label>
          회원 ID
          <input value={userId} onChange={(e) => setUserId(e.target.value)} placeholder="Supabase user id" />
        </label>
        <label>
          역할
          <select value={role} onChange={(e) => setRole(e.target.value as Role)}>
            <option value="viewer">조회자</option>
            <option value="admin">관리자</option>
          </select>
        </label>
        <button disabled={grant.isPending || !userId.trim()}>역할 부여</button>
      </form>
      <LoadingError pending={q.isPending} error={q.error || grant.error || revoke.error} onRetry={() => void q.refetch()} />
      <div className="panel table-wrap">
        <table>
          <thead>
            <tr>
              <th>회원 ID</th>
              <th>역할</th>
              <th>부여 시각</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {q.data?.items.map((row) => (
              <tr key={row.userId}>
                <td><code>{row.userId}</code></td>
                <td><span className="badge">{row.role === "admin" ? "관리자" : "조회자"}</span></td>
                <td>{new Date(row.createdAt).toLocaleString("ko-KR")}</td>
                <td>
                  <button
                    className="secondary"
                    disabled={revoke.isPending}
                    onClick={() => {
                      if (!window.confirm(`${row.userId} 권한을 회수할까요?`)) return;
                      revoke.mutate(row.userId);
                    }}
                  >
                    회수
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        {q.data?.items.length === 0 && <p className="empty">등록된 직원이 없습니다.</p>}
      </div>
    </>
  );
}
