import { useEffect, useId, useRef, useState } from "react";
import { iosAppStoreUrl, playStoreUrl } from "./api";

type GuideKind = "ar" | "skin";

const COPY: Record<
  GuideKind,
  { title: string; lead: string; highlight: string; button: string; stepOpen: string }
> = {
  ar: {
    title: "앱에서 AR 체험하기",
    lead: "웹에서는 쇼핑만 가능하고,",
    highlight: "가상 메이크업 AR은 VISHUE 앱에서 바로 체험할 수 있어요.",
    button: "앱에서 체험하기",
    stepOpen: "앱을 실행한 뒤 AR 메뉴를 열어 메이크업을 입어 보세요.",
  },
  skin: {
    title: "앱에서 피부 분석하기",
    lead: "웹에서는 제품 탐색이 가능하고,",
    highlight: "피부 분석·맞춤 추천은 VISHUE 앱에서 이용할 수 있어요.",
    button: "앱에서 체험하기",
    stepOpen: "앱을 실행한 뒤 피부 분석을 시작해 보세요.",
  },
};

export function AppGuideButton({
  kind,
  className = "btn btn-sm",
}: {
  kind: GuideKind;
  className?: string;
}) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button type="button" className={className} onClick={() => setOpen(true)}>
        {COPY[kind].button}
      </button>
      {open ? <AppGuideModal kind={kind} onClose={() => setOpen(false)} /> : null}
    </>
  );
}

function AppGuideModal({ kind, onClose }: { kind: GuideKind; onClose: () => void }) {
  const titleId = useId();
  const closeRef = useRef<HTMLButtonElement>(null);
  const copy = COPY[kind];

  useEffect(() => {
    const previous = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    closeRef.current?.focus();
    function onKey(event: KeyboardEvent) {
      if (event.key === "Escape") onClose();
    }
    window.addEventListener("keydown", onKey);
    return () => {
      document.body.style.overflow = previous;
      window.removeEventListener("keydown", onKey);
    };
  }, [onClose]);

  return (
    <div className="app-guide-backdrop" onClick={onClose} role="presentation">
      <div
        className="app-guide-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        onClick={(event) => event.stopPropagation()}
      >
        <button
          ref={closeRef}
          type="button"
          className="app-guide-close"
          aria-label="닫기"
          onClick={onClose}
        >
          ×
        </button>

        <p className="app-guide-eyebrow">모바일 앱 전용</p>
        <h2 id={titleId}>{copy.title}</h2>
        <p className="app-guide-lead">
          {copy.lead}
          <br />
          <strong>{copy.highlight}</strong>
        </p>

        <ol className="app-guide-steps" aria-label="이용 방법">
          <li>
            <span className="app-guide-step-num" aria-hidden="true">1</span>
            <div>
              <strong>스토어에서 설치</strong>
              <p>App Store 또는 Google Play에서 VISHUE를 설치하세요.</p>
            </div>
          </li>
          <li>
            <span className="app-guide-step-num" aria-hidden="true">2</span>
            <div>
              <strong>{kind === "skin" ? "피부 분석 시작" : "AR 실행"}</strong>
              <p>{copy.stepOpen}</p>
            </div>
          </li>
          <li>
            <span className="app-guide-step-num" aria-hidden="true">3</span>
            <div>
              <strong>웹은 쇼핑 계속</strong>
              <p>설치 후에도 이 웹에서 장바구니·결제는 그대로 쓸 수 있어요.</p>
            </div>
          </li>
        </ol>

        <div className="app-guide-stores" aria-label="앱 다운로드">
          <a
            className="store-badge store-badge-ios"
            href={iosAppStoreUrl}
            target="_blank"
            rel="noreferrer"
          >
            <AppleMark />
            <span className="store-badge-copy">
              <small>Download on the</small>
              <strong>App Store</strong>
            </span>
          </a>
          <a
            className="store-badge store-badge-play"
            href={playStoreUrl}
            target="_blank"
            rel="noreferrer"
          >
            <PlayMark />
            <span className="store-badge-copy">
              <small>GET IT ON</small>
              <strong>Google Play</strong>
            </span>
          </a>
        </div>
      </div>
    </div>
  );
}

function AppleMark() {
  return (
    <svg className="store-badge-icon" viewBox="0 0 24 24" aria-hidden="true">
      <path
        fill="currentColor"
        d="M16.37 12.63c.03-2.3 1.88-3.4 1.96-3.45-1.07-1.56-2.73-1.78-3.32-1.8-1.41-.14-2.76.83-3.48.83-.72 0-1.83-.81-3.01-.79-1.55.02-2.98.9-3.78 2.29-1.61 2.8-.41 6.94 1.16 9.21.77 1.11 1.68 2.36 2.88 2.31 1.16-.05 1.6-.75 3-.75 1.4 0 1.8.75 3.02.73 1.25-.02 2.04-1.13 2.8-2.25.88-1.29 1.24-2.54 1.26-2.61-.03-.01-2.41-.93-2.49-3.72ZM14.7 5.6c.64-.77 1.07-1.85.95-2.92-.92.04-2.03.61-2.69 1.39-.59.69-1.11 1.79-.97 2.84 1.03.08 2.08-.52 2.71-1.31Z"
      />
    </svg>
  );
}

function PlayMark() {
  return (
    <svg className="store-badge-icon" viewBox="0 0 24 24" aria-hidden="true">
      <path fill="#EA4335" d="M3.6 2.2 13.7 12 3.6 21.8c-.5-.3-.8-.8-.8-1.4V3.6c0-.6.3-1.1.8-1.4Z" />
      <path fill="#FBBC04" d="m13.7 12 2.7-2.7 4.4 2.5c.7.4.7 1.4 0 1.8l-4.4 2.5L13.7 12Z" />
      <path fill="#4285F4" d="M13.7 12 3.6 2.2c.3-.2.6-.2.9-.1l11.9 6.8L13.7 12Z" />
      <path fill="#34A853" d="m13.7 12 2.7 2.7-11.9 6.8c-.3.2-.6.1-.9-.1L13.7 12Z" />
    </svg>
  );
}
