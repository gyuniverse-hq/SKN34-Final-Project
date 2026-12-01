import { AppGuideButton } from "./AppGuide";

export function LookBanner() {
  return (
    <section className="shop-hero" aria-labelledby="shop-hero-title">
      <div className="shop-hero-copy">
        <h1 id="shop-hero-title" tabIndex={-1}>좋아하는 K-스타일을<br />내 얼굴에</h1>
        <p>앱에서 AR로 메이크업 룩을 입어보고, 피부 분석으로 내게 맞는 화장품을 찾아보세요.</p>
        <div className="hero-actions">
          <AppGuideButton kind="ar" className="btn" />
        </div>
      </div>
      <div className="shop-hero-media">
        <img className="shop-hero-image" src="/images/vishue-beauty-studio.webp"
          width={1280} height={640} fetchPriority="high"
          alt="휴대폰 화면에서 세 가지 립 컬러를 비교하는 모습" />
      </div>
    </section>
  );
}
