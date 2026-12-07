export function RecommendationValidation() {
  return (
    <section className="mlflow-history" aria-labelledby="recommendation-validation-title">
      <h3 id="recommendation-validation-title">합성 데이터 검증 결과</h3>

      <h4>1,000건 목업 학습 평가</h4>
      <dl className="ops-dl">
        <div><dt>데이터 규모</dt><dd>추천 요청 1,000건 · 색상칩 노출 2,590행</dd></div>
        <div><dt>최종 평가 표본</dt><dd>장바구니에 담긴 색을 포함한 요청 78건</dd></div>
        <div><dt>1위 적중률 (기존 룰 → 후보)</dt><dd>42.31% (33/78) → 46.15% (36/78)</dd></div>
        <div><dt>개선 폭 · 95% 신뢰구간</dt><dd>+3.85%p · −8.34~+16.00%p</dd></div>
        <div><dt>오프라인 판정</dt><dd>기준 미충족</dd></div>
      </dl>
      <small>출처 · AR 추천 MLOps v1.2 목업 검증 보고서 · 2026-11-19</small>

      <h4>합성 구매 A/B 검증</h4>
      <p>가상 구매 건수를 정해 집계와 판정 흐름을 검증했습니다.</p>
      <div className="table-wrap">
        <table className="mlflow-score-table" aria-label="합성 구매 A/B 그룹별 집계">
          <thead>
            <tr><th scope="col">그룹</th><th scope="col">추천 세션</th><th scope="col">구매 세션</th><th scope="col">세션 대비 구매율</th></tr>
          </thead>
          <tbody>
            <tr><th scope="row">A · 기준 모델 v1</th><td>16</td><td>3</td><td>18.75%</td></tr>
            <tr><th scope="row">B · 후보 모델 v2</th><td>16</td><td>12</td><td>75.00%</td></tr>
          </tbody>
        </table>
      </div>
      <dl className="ops-dl">
        <div><dt>구매율 차이 (B − A) · 95% 신뢰구간</dt><dd>+56.25%p · +31.25~+81.25%p</dd></div>
        <div><dt>판정</dt><dd>72시간 구매 관찰 완료 후 검증 기준 통과</dd></div>
      </dl>
      <small>출처 · AR 추천 MLOps v1.3 검증 보고서 · 2026-11-23</small>
    </section>
  );
}
