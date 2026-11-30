import { useEffect, useState, type FormEvent } from "react";
import { Link, Navigate, useSearchParams } from "react-router";
import {
  GOOGLE_RETURN_PATH,
  isAuthConfigured,
  loginErrorMessage,
  shopReturnPath,
  signInWithEmail,
  signInWithGoogle,
  STAFF_HOME,
} from "./auth";

export function LoginPage({
  signedIn,
  isStaff = false,
}: {
  signedIn: boolean;
  isStaff?: boolean;
}) {
  const [params] = useSearchParams();
  const returnTo = shopReturnPath(params.get("returnTo") ?? (signedIn ? sessionStorage.getItem(GOOGLE_RETURN_PATH) : null));
  const signup = returnTo === "/" ? "/signup" : `/signup?${new URLSearchParams({ returnTo })}`;
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [googleBusy, setGoogleBusy] = useState(false);
  const [error, setError] = useState("");
  const configured = isAuthConfigured();

  useEffect(() => {
    if (signedIn) sessionStorage.removeItem(GOOGLE_RETURN_PATH);
  }, [signedIn]);

  // Parent sets signedIn only after role is known.
  if (signedIn)
    return <Navigate to={isStaff ? STAFF_HOME : returnTo} replace />;

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!configured) return;
    setBusy(true);
    setError("");
    try {
      sessionStorage.removeItem(GOOGLE_RETURN_PATH);
      await signInWithEmail(email.trim(), password);
    } catch (issue) {
      setError(loginErrorMessage(issue));
    } finally {
      setBusy(false);
    }
  }

  async function google() {
    if (!configured) return;
    setGoogleBusy(true);
    setError("");
    try {
      await signInWithGoogle(returnTo);
    } catch (issue) {
      setError(loginErrorMessage(issue));
      setGoogleBusy(false);
    }
  }

  return (
    <main className="auth-screen shop-login">
      <div className="auth-card">
        <Link to={returnTo} className="auth-back">← {returnTo === "/cart" ? "장바구니로" : "쇼핑으로"}</Link>
        <p className="auth-wordmark">VISHUE<span className="brand-dot">.</span></p>
        <h1>로그인</h1>
        {returnTo === "/cart" && <p className="auth-sub">로그인 후 장바구니에서 주문을 이어갈 수 있어요.</p>}
        {!configured && (
          <p className="form-error" role="alert">
            아직 로그인을 사용할 수 없어요. 나중에 다시 시도해 주세요.
          </p>
        )}
        <form className="auth-form" onSubmit={(e) => void submit(e)}>
          <label className="sr-only" htmlFor="web-login-email">
            이메일
          </label>
          <input
            id="web-login-email"
            type="email"
            required
            autoComplete="email"
            placeholder="이메일"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            disabled={busy || googleBusy}
          />
          <label className="sr-only" htmlFor="web-login-password">
            비밀번호
          </label>
          <input
            id="web-login-password"
            type="password"
            required
            autoComplete="current-password"
            placeholder="비밀번호"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            disabled={busy || googleBusy}
          />
          {error && (
            <p className="form-error" role="alert">
              {error}
            </p>
          )}
          <button type="submit" disabled={busy || googleBusy || !configured}>
            {busy ? "확인 중…" : "로그인"}
          </button>
        </form>
        <div className="auth-divider" />
        <button
          type="button"
          className="secondary auth-social"
          disabled={busy || googleBusy || !configured}
          onClick={() => void google()}
        >
          {googleBusy ? "연결 중…" : "Google로 계속하기"}
        </button>
        <p className="auth-signup">
          <Link to={signup}>회원가입</Link>
        </p>
      </div>
    </main>
  );
}

