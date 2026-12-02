import { FormEvent, useState } from "react";
import { Link } from "react-router";
import { partnerInquiryEmail } from "./api";

type FormState = {
  company: string;
  name: string;
  email: string;
  siteUrl: string;
  message: string;
};

const EMPTY: FormState = {
  company: "",
  name: "",
  email: "",
  siteUrl: "",
  message: "",
};

function buildMail(form: FormState) {
  const subject = `[VISHUE AR 위젯 문의] ${form.company.trim()}`;
  const body = [
    "브랜드용 AR 위젯 도입 문의입니다.",
    "",
    `회사/브랜드: ${form.company.trim()}`,
    `담당자: ${form.name.trim()}`,
    `이메일: ${form.email.trim()}`,
    `사이트/앱 URL: ${form.siteUrl.trim() || "(없음)"}`,
    "",
    "요청 내용:",
    form.message.trim() || "(없음)",
    "",
    "— VISHUE 파트너 문의",
  ].join("\n");
  return { subject, body };
}

function PartnerInquiryForm() {
  const [form, setForm] = useState<FormState>(EMPTY);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState<"mail" | "copied" | null>(null);

  function update<K extends keyof FormState>(key: K, value: FormState[K]) {
    setForm((prev) => ({ ...prev, [key]: value }));
  }

  async function submit(event: FormEvent) {
    event.preventDefault();
    setError(null);

    if (!form.company.trim() || !form.name.trim() || !form.email.trim()) {
      setError("회사명, 담당자, 이메일은 필수입니다.");
      return;
    }
    if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(form.email.trim())) {
      setError("담당자 이메일 형식을 확인해 주세요.");
      return;
    }

    const { subject, body } = buildMail(form);
    const mailto = `mailto:${partnerInquiryEmail}?subject=${encodeURIComponent(subject)}&body=${encodeURIComponent(body)}`;

    try {
      window.location.href = mailto;
      setDone("mail");
    } catch {
      try {
        await navigator.clipboard.writeText(`${subject}\n\n${body}`);
        setDone("copied");
      } catch {
        setError("메일 앱을 열지 못했습니다. 아래 주소로 직접 보내 주세요.");
      }
    }
  }

  if (done) {
    return (
      <div className="partner-done" role="status">
        <p>
          {done === "mail"
            ? "메일 작성 창을 열었습니다. 보내기만 누르면 문의가 접수됩니다."
            : "문의 내용을 클립보드에 복사했습니다. 메일로 붙여 넣어 보내 주세요."}
        </p>
        <p className="partner-done-mail">
          수신: <a href={`mailto:${partnerInquiryEmail}`}>{partnerInquiryEmail}</a>
        </p>
        <Link className="btn btn-ghost" to="/">
          쇼핑 홈으로
        </Link>
      </div>
    );
  }

  return (
    <form className="partner-form" onSubmit={(event) => void submit(event)}>
      <label>
        회사 / 브랜드 <span aria-hidden="true">*</span>
        <input
          name="company"
          autoComplete="organization"
          value={form.company}
          onChange={(e) => update("company", e.target.value)}
          required
        />
      </label>
      <div className="partner-form-row">
        <label>
          담당자 <span aria-hidden="true">*</span>
          <input
            name="name"
            autoComplete="name"
            value={form.name}
            onChange={(e) => update("name", e.target.value)}
            required
          />
        </label>
        <label>
          이메일 <span aria-hidden="true">*</span>
          <input
            type="email"
            name="email"
            autoComplete="email"
            value={form.email}
            onChange={(e) => update("email", e.target.value)}
            required
          />
        </label>
      </div>
      <label>
        사이트 / 앱 URL
        <input
          type="url"
          name="siteUrl"
          placeholder="https://"
          autoComplete="url"
          value={form.siteUrl}
          onChange={(e) => update("siteUrl", e.target.value)}
        />
      </label>
      <label>
        요청 내용
        <textarea
          name="message"
          rows={4}
          placeholder="자사몰 상세 페이지에 립 AR을 붙이고 싶습니다."
          value={form.message}
          onChange={(e) => update("message", e.target.value)}
        />
      </label>
      {error ? (
        <p className="form-error" role="alert">
          {error}
        </p>
      ) : null}
      <div className="partner-form-actions">
        <button type="submit" className="btn">
          문의 메일 보내기 →
        </button>
        <p className="partner-form-hint">메일 앱이 열리면 내용이 채워진 상태로 나갑니다.</p>
      </div>
    </form>
  );
}

/** Shop-home band: one job, one CTA → /partners */
export function PartnerBand() {
  return (
    <section className="partner-band" aria-labelledby="partner-band-title">
      <div className="partner-band-copy-col">
        <p className="partner-kicker">FOR BRANDS</p>
        <h2 id="partner-band-title">자사몰에도, 같은 AR을.</h2>
        <p className="partner-band-copy">
          브랜드 공식몰에서 고객이 메이크업을 가상으로 체험할 수 있어요.
        </p>
        <Link className="btn btn-ghost partner-band-cta" to="/partners">
          도입 문의하기 →
        </Link>
      </div>
      <figure className="partner-band-media">
        <img
          src="/images/shop-hero-lip-edit.webp"
          width={1536}
          height={1024}
          alt="로즈 톤 립 틴트와 발색 샘플"
          loading="lazy"
          decoding="async"
        />
      </figure>
    </section>
  );
}

/** Dedicated B2B landing + inquiry form */
export function PartnersPage() {
  return (
    <article className="partners-page">
      <header className="partners-hero">
        <div className="partners-hero-copy">
          <p className="partner-kicker">PARTNERS</p>
          <h1>자사몰에도, 같은 AR을.</h1>
          <p>
            소비자가 VISHUE에서 본 그 발색 경험을, 브랜드 자사몰·상세 페이지에서도 이어갈 수 있게 돕습니다.
          </p>
        </div>
        <figure className="partners-hero-media">
          <img
            src="/images/partner-widget-demo.png"
            width={1536}
            height={1024}
            alt="브랜드 상품 상세 페이지에 연결된 AR 위젯 도입 예시. 얼굴에서 립 발색을 확인하고 색상을 선택하는 화면"
            fetchPriority="high"
            decoding="async"
          />
        </figure>
      </header>

      <ul className="partners-points" aria-label="도입 가치">
        <li>
          <strong>상세에서 바로 시착</strong>
          <span>제품 페이지에 가상 메이크업을 붙여 구매 전 확인을 줄입니다.</span>
        </li>
        <li>
          <strong>기기 내 처리</strong>
          <span>얼굴 영상·분석용 이미지는 서버로 보내지 않는 설계를 따릅니다.</span>
        </li>
        <li>
          <strong>맞춤 연동</strong>
          <span>위젯·SDK 범위와 일정은 문의 후 브랜드 환경에 맞게 협의합니다.</span>
        </li>
      </ul>

      <section className="partners-inquiry" aria-labelledby="partners-form-title">
        <div className="partners-form-block">
          <h2 id="partners-form-title">도입 문의</h2>
          <p className="partners-form-lead">아래를 남겨 주시면 메일로 이어받습니다.</p>
          <PartnerInquiryForm />
        </div>
        <aside className="partners-aside" aria-label="문의 안내">
          <p className="partner-kicker">WHAT HAPPENS NEXT</p>
          <h3>문의 후 진행</h3>
          <ol>
            <li>연동 목표·채널(자사몰/앱) 확인</li>
            <li>위젯·SDK 범위와 일정 협의</li>
            <li>샘플 연동 후 본 적용</li>
          </ol>
          <p className="partners-aside-note">
            얼굴 영상은 기기 안에서 처리하는 설계를 기준으로 안내드립니다.
          </p>
        </aside>
      </section>
    </article>
  );
}
