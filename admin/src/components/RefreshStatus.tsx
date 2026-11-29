export function RefreshStatus({ updatedAt, fetching, onRefresh }: {
  updatedAt: number;
  fetching: boolean;
  onRefresh: () => void;
}) {
  return (
    <div className="admin-refresh">
      <small>{updatedAt ? `마지막 조회 ${new Date(updatedAt).toLocaleTimeString("ko-KR")}` : "조회 기록 없음"}</small>
      <button type="button" className="secondary" disabled={fetching} onClick={onRefresh}>새로고침</button>
    </div>
  );
}
