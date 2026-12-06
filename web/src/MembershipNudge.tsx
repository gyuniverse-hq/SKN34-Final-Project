import { useEffect, useId, useRef } from "react";
import { iosAppStoreUrl, playStoreUrl } from "./api";

const STORAGE_KEY = "vishue.web.membershipNudge.dismissed";
const benefits = [
  ["출석 쿠폰", "누적 출석 4회마다 쿠폰 받기"],
  ["무제한 음성 조절", "말로 바꾸는 AR 메이크업"],
  ["AI 음성 가이드", "자연스러운 목소리로 듣는 답변"],
  ["K-뷰티 룩", "데일리부터 무대 메이크업까지"],
];

let dismissedThisVisit = false;

export function MembershipNudge() {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const titleId = useId();

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog || dismissedThisVisit) return;
    let restoreScroll: (() => void) | undefined;
    const timer = window.setTimeout(() => {
      try {
        if (localStorage.getItem(STORAGE_KEY) === "1") return;
      } catch {
        // Storage may be unavailable in private browsing.
      }
      if (document.querySelector('dialog[open], [aria-modal="true"]')) return;
      dialog.showModal();
      const previous = document.body.style.overflow;
      document.body.style.overflow = "hidden";
      restoreScroll = () => { document.body.style.overflow = previous; };
      dialog.addEventListener("close", restoreScroll, { once: true });
    }, 700);
    return () => {
      window.clearTimeout(timer);
      if (restoreScroll) {
        dialog.removeEventListener("close", restoreScroll);
        restoreScroll();
      }
      if (dialog.open) dialog.close();
    };
  }, []);

  function close() {
    dismissedThisVisit = true;
    try { localStorage.setItem(STORAGE_KEY, "1"); } catch { /* Use the in-memory flag. */ }
    dialogRef.current?.close();
  }

  return (
    <dialog ref={dialogRef} className="membership-nudge-card" aria-labelledby={titleId}
      onCancel={(event) => { event.preventDefault(); close(); }}
      onClick={(event) => { if (event.target === event.currentTarget) close(); }}>
      <div className="membership-nudge-layout">
        <button type="button" className="membership-nudge-close" aria-label="멤버십 안내 닫기" onClick={close}>×</button>
        <div className="membership-nudge-hero">
          <img src="/images/membership-hero.jpg" alt="" />
          <div className="membership-nudge-pass-copy">
            <h2 id={titleId}>VISHUE 멤버십</h2>
            <p className="membership-nudge-price"><small>월</small> 9,900<span>원</span></p>
            <p>누적 출석 4회마다 쿠폰 받기</p>
          </div>
        </div>
        <div className="membership-nudge-body">
          <ul className="membership-nudge-grid" aria-label="멤버십 혜택">
            {benefits.map(([title, detail]) => <li key={title}><strong>{title}</strong><span>{detail}</span></li>)}
          </ul>
          <p className="membership-nudge-prompt">앱에서 멤버십 시작하기</p>
          <div className="membership-nudge-stores">
            {[[iosAppStoreUrl, "App Store"], [playStoreUrl, "Google Play"]].map(([url, label]) =>
              <a key={label} href={url} target="_blank" rel="noreferrer" onClick={close}>{label}<span aria-hidden="true">↗</span></a>
            )}
          </div>
          <button type="button" className="membership-nudge-later" onClick={close}>쇼핑 계속하기</button>
        </div>
      </div>
    </dialog>
  );
}
