import { useEffect, useMemo, useRef, useState } from "react";
import { AppGuideButton } from "./AppGuide";
import { IntroCanvas } from "./IntroCanvas";
import "./intro.css";

const CHAPTERS = [
  {
    id: "look",
    no: "01",
    label: "LOOK",
    title: [
      { text: "좋아하는 룩에서" },
      { text: "제품을 ", em: "발견", after: "해요." },
    ],
    body: "앱에서 관심 있는 아이돌을 고르면 커버 메이크업 영상이 모여 있어요. 영상마다 연결된 제품을 함께 살펴보세요.",
    media: {
      kind: "video" as const,
      src: "/intro/look.mp4",
      poster: "/intro/look.webp",
      alt: "장원영 커버 메이크업 영상 목록 시연",
    },
  },
  {
    id: "try",
    no: "02",
    label: "TRY",
    title: [
      { text: "한 번의 터치로" },
      { text: "다른 ", em: "립 컬러", after: "를." },
    ],
    body: "뷰티미러에서 팔레트를 돌려 색을 고르세요. 앱에서는 카메라를 켜 내 입술 위 발색도 비교할 수 있어요.",
    guide: "ar" as const,
    media: { kind: "video" as const, src: "/intro/try.mp4", poster: "/intro/try.webp", alt: "뷰티미러 색상 선택 시연" },
  },
  {
    id: "skin",
    no: "03",
    label: "SKIN",
    title: [
      { text: "내 피부에 맞는" },
      { em: "케어", after: "부터." },
    ],
    body: "스킨 체크를 마치면 피부 리포트에서 특징과 먼저 살펴볼 고민을 확인할 수 있어요.",
    guide: "skin" as const,
    media: { kind: "image" as const, src: "/intro/skin.webp", alt: "예시 피부 리포트" },
  },
  {
    id: "buy",
    no: "04",
    label: "BUY",
    title: [
      { text: "고른 색을" },
      { text: "내 ", em: "장바구니", after: "에." },
    ],
    body: "웹에서 제품을 열고 원하는 호수를 골라 담으세요. 체험에서 결정까지 끊기지 않게.",
    media: {
      kind: "video" as const,
      src: "/intro/shop.mp4",
      poster: "/intro/shop.webp",
      alt: "웹 쇼핑 시연",
      wide: true,
    },
  },
];

function useReducedMotion() {
  return useMemo(() => window.matchMedia("(prefers-reduced-motion: reduce)").matches, []);
}

function AutoMedia({
  kind,
  src,
  poster,
  alt,
  wide,
  className,
  priority,
}: {
  kind: "image" | "video";
  src: string;
  poster?: string;
  alt: string;
  wide?: boolean;
  className?: string;
  priority?: boolean;
}) {
  const ref = useRef<HTMLVideoElement>(null);
  const reduced = useReducedMotion();

  useEffect(() => {
    if (kind !== "video" || reduced) return;
    const video = ref.current;
    if (!video) return;
    const io = new IntersectionObserver(
      ([entry]) => {
        if (!entry) return;
        if (entry.isIntersecting && entry.intersectionRatio >= 0.4) {
          void video.play().catch(() => undefined);
        } else video.pause();
      },
      { threshold: [0.4, 0.65] },
    );
    io.observe(video);
    return () => io.disconnect();
  }, [kind, reduced]);

  if (kind === "image") {
    return (
      <img
        className={className}
        src={src}
        alt={alt}
        width={wide ? 1000 : 390}
        height={wide ? 640 : 730}
        loading={priority ? "eager" : "lazy"}
        fetchPriority={priority ? "high" : "auto"}
        decoding="async"
      />
    );
  }

  return (
    <video
      ref={ref}
      className={className}
      playsInline
      muted
      loop
      autoPlay={!reduced}
      preload="metadata"
      poster={poster}
      aria-label={alt}
      width={wide ? 1000 : 390}
      height={wide ? 640 : 730}
    >
      <source src={src} type="video/mp4" />
    </video>
  );
}

export function Intro({ onShop }: { onShop: () => void }) {
  const reducedMotion = useReducedMotion();
  const [phase, setPhase] = useState<"splash" | "story">("splash");
  const [progress, setProgress] = useState(0);
  const [active, setActive] = useState(0);

  useEffect(() => {
    if (phase !== "splash" || reducedMotion) {
      if (phase === "splash" && reducedMotion) setProgress(1);
      return;
    }
    let raf = 0;
    const started = performance.now();
    const duration = 2600;
    function tick(now: number) {
      const t = Math.min(1, (now - started) / duration);
      setProgress(t);
      if (t < 1) raf = requestAnimationFrame(tick);
    }
    raf = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(raf);
  }, [phase, reducedMotion]);

  useEffect(() => {
    if (phase !== "story") return;
    const nodes = [...document.querySelectorAll<HTMLElement>("[data-intro-chapter]")];
    if (!nodes.length) return;
    const io = new IntersectionObserver(
      (entries) => {
        const visible = entries
          .filter((e) => e.isIntersecting)
          .sort((a, b) => b.intersectionRatio - a.intersectionRatio)[0];
        if (!visible) return;
        const idx = Number((visible.target as HTMLElement).dataset.introChapter);
        if (!Number.isNaN(idx)) setActive(idx);
      },
      { threshold: [0.35, 0.55, 0.7] },
    );
    for (const node of nodes) io.observe(node);
    return () => io.disconnect();
  }, [phase]);

  function scrollToChapter(index: number) {
    requestAnimationFrame(() => {
      document.getElementById(`intro-chapter-${index}`)?.scrollIntoView({
        behavior: reducedMotion ? "instant" : "smooth",
        block: "start",
      });
    });
  }

  function enterStory(index = 0) {
    setPhase("story");
    setActive(index);
    scrollToChapter(index);
  }

  const ready = progress >= 0.5 || reducedMotion;
  const fill = Math.round(progress * 100);
  const journeyLit = progress < 0.34 ? 0 : progress < 0.67 ? 1 : 2;

  return (
    <main className={`intro intro-${phase}`} data-reduced={reducedMotion ? "1" : "0"}>
      {phase === "story" ? (
        <div className="intro-canvas-slot" aria-hidden="true">
          <IntroCanvas reducedMotion={reducedMotion} />
        </div>
      ) : null}
      <div className="intro-grain" aria-hidden="true" />

      {phase === "splash" ? (
        <section className="intro-splash" aria-labelledby="intro-splash-title">
          <div className="intro-hero-stage" aria-hidden="true">
            <picture>
              <source media="(max-width: 720px)" srcSet="/intro/hero-mobile.jpg" />
              <img
                className="intro-hero-photo"
                src="/intro/hero.jpg"
                alt=""
                width={1920}
                height={1080}
                decoding="async"
                fetchPriority="high"
              />
            </picture>
            <div className="intro-hero-veil" />
          </div>

          <header className="intro-top">
            <div className="intro-brand-lockup">
              <p className="intro-brand-hero" aria-hidden="true">
                VISHUE
              </p>
              <p className="intro-tag">K-BEAUTY · AR MAKEUP</p>
            </div>
            <button type="button" className="intro-skip" onClick={onShop}>
              SKIP →
            </button>
          </header>

          <div className="intro-hero-copy">
            <p className="intro-brand-mark">VISHUE</p>
            <h1 id="intro-splash-title" className="intro-lead">
              영상에서 본 그 룩,
              <br />
              내 얼굴에 어울릴까?
            </h1>
            <p className="intro-sub">앱 AR로 먼저 입어보고, 마음에 든 색은 웹에서 고르세요.</p>

            <div className="intro-splash-actions">
              <button type="button" className="intro-cta" onClick={() => enterStory(0)} disabled={!ready}>
                흐름 보기 →
              </button>
              <button type="button" className="intro-ghost" onClick={onShop}>
                바로 시작 →
              </button>
            </div>
          </div>

          <footer className="intro-splash-foot">
            <div className="intro-timeline" aria-hidden="true">
              <div className="intro-timeline-head">
                <strong>{progress >= 1 ? "READY" : "LOADING"}</strong>
                <span>{fill}%</span>
              </div>
              <div className="intro-timeline-track">
                <span style={{ width: `${fill}%` }} />
              </div>
              <div className="intro-timeline-range">
                {(["LOOK", "TRY", "BUY"] as const).map((label, i) => (
                  <button
                    key={label}
                    type="button"
                    className={journeyLit === i ? "is-lit" : undefined}
                    disabled={!ready}
                    onClick={() => enterStory(i === 0 ? 0 : i === 1 ? 1 : 3)}
                  >
                    {label}
                  </button>
                ))}
              </div>
            </div>
            <p className="intro-scroll-hint">SCROLL</p>
          </footer>
        </section>
      ) : (
        <div className="intro-story">
          <header className="intro-top intro-top-sticky">
            <p className="intro-brand">VISHUE</p>
            <nav className="intro-rail" aria-label="여정">
              {CHAPTERS.map((c, i) => (
                <button
                  key={c.id}
                  type="button"
                  className={i === active ? "is-active" : undefined}
                  aria-current={i === active ? "step" : undefined}
                  onClick={() => scrollToChapter(i)}
                >
                  {c.label}
                </button>
              ))}
            </nav>
            <button type="button" className="intro-skip" onClick={onShop}>
              SKIP →
            </button>
          </header>

          <p className="intro-progress-float" aria-live="polite">
            {CHAPTERS[active]?.no} / {String(CHAPTERS.length).padStart(2, "0")}
          </p>

          <nav className="intro-dots" aria-label="챕터">
            {CHAPTERS.map((c, i) => (
              <button
                key={c.id}
                type="button"
                className={i === active ? "is-active" : undefined}
                aria-current={i === active ? "step" : undefined}
                onClick={() => scrollToChapter(i)}
              >
                {c.no}
              </button>
            ))}
          </nav>

          <div className="intro-chapters">
            {CHAPTERS.map((c, i) => (
              <section
                key={c.id}
                id={`intro-chapter-${i}`}
                className={`intro-chapter${i === active ? " is-active" : ""}${c.media.wide ? " is-wide" : ""}`}
                data-intro-chapter={i}
                data-flip={i % 2 === 1 ? "1" : "0"}
                aria-labelledby={`intro-h-${i}`}
              >
                <div className="intro-caption">
                  <p className="intro-meta">
                    {c.no} — {c.label}
                  </p>
                  <h2 id={`intro-h-${i}`} tabIndex={-1}>
                    {c.title.map((line) => (
                      <span key={`${line.text ?? ""}${line.em ?? ""}${line.after ?? ""}`}>
                        {line.text}
                        {line.em ? <em>{line.em}</em> : null}
                        {line.after}
                        <br />
                      </span>
                    ))}
                  </h2>
                  <p>{c.body}</p>
                  <div className="intro-actions">
                    {"guide" in c && c.guide ? <AppGuideButton kind={c.guide} className="intro-guide" /> : null}
                    {i === CHAPTERS.length - 1 ? (
                      <button type="button" className="intro-cta" onClick={onShop}>
                        쇼핑 시작 →
                      </button>
                    ) : (
                      <button type="button" className="intro-ghost" onClick={() => scrollToChapter(i + 1)}>
                        다음 →
                      </button>
                    )}
                  </div>
                </div>

                <figure className={`intro-figure${c.media.wide ? " is-wide" : ""}`}>
                  <div className={`intro-device${c.media.wide ? " is-browser" : " is-phone"}`}>
                    <AutoMedia
                      kind={c.media.kind}
                      src={c.media.src}
                      poster={c.media.poster}
                      alt={c.media.alt}
                      wide={c.media.wide}
                      className={c.media.wide ? "intro-browser" : "intro-phone"}
                    />
                  </div>
                </figure>
              </section>
            ))}
          </div>
        </div>
      )}
    </main>
  );
}
