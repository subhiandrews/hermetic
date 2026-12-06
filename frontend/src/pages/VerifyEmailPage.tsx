import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { ApiError, auth } from "../api/client";
import { AuthLayout } from "../components/AuthLayout";
import { Alert, clock, TextField, useCountdown, useFocusFirstError, useHeadingFocus } from "../components/Form";
import { emailProblem, failureText, tokenFromHash } from "../lib/authForms";
import { useTitle } from "../lib/useTitle";

type Phase = "checking" | "verified" | "expired" | "ask" | "sent" | "failed";

/** The server limits a new link to one a minute per address. */
const RESEND_SECONDS = 60;

function Verified() {
  const heading = useHeadingFocus();
  return (
    <div className="card auth-card">
      <span className="badge badge-ok">Email verified</span>
      <div className="stack-6">
        <h1 ref={heading} tabIndex={-1}>
          You are all set
        </h1>
        <p className="muted">Your email address is confirmed. You can sign in now.</p>
      </div>
      <Link to="/sign-in" className="btn btn-primary btn-block">
        Continue to sign in
      </Link>
    </div>
  );
}

/** The link no longer works (or there was none): ask for an address and send a new one. */
function Ask({ expired, onSent }: { expired: boolean; onSent: (email: string) => void }) {
  const heading = useHeadingFocus();
  const [email, setEmail] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [problem, setProblem] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const form = useRef<HTMLFormElement>(null);
  useFocusFirstError(form, attempt);

  async function submit(event: FormEvent) {
    event.preventDefault();
    setProblem(null);
    const found = emailProblem(email);
    setError(found);
    if (found) return setAttempt((count) => count + 1);
    setBusy(true);
    try {
      await auth.resendVerification(email.trim());
      onSent(email.trim().toLowerCase());
    } catch (failure) {
      setProblem(failureText(failure));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form ref={form} className="card auth-card" onSubmit={(event) => void submit(event)} noValidate aria-labelledby="verify-title">
      {expired ? <span className="badge badge-bad">Link no longer works</span> : null}
      <div className="stack-6">
        <h1 id="verify-title" ref={heading} tabIndex={-1}>
          {expired ? "This link has expired" : "Send a new verification link"}
        </h1>
        <p className="muted">
          {expired ? "Verification links last 24 hours and work once. " : ""}Enter your email and we will send a new one.
        </p>
      </div>
      <TextField
        id="email"
        label="Email"
        type="email"
        autoComplete="email"
        value={email}
        onChange={(event) => setEmail(event.target.value)}
        error={error}
        required
      />
      {problem ? <Alert kind="bad">{problem}</Alert> : null}
      <button type="submit" className="btn btn-primary btn-block" disabled={busy}>
        {busy ? "Sending…" : "Send a new link"}
      </button>
      <p className="small muted">
        Already verified?{" "}
        <Link className="link" to="/sign-in">
          Sign in
        </Link>
        .
      </p>
    </form>
  );
}

function Sent({ email }: { email: string }) {
  const heading = useHeadingFocus();
  const [left, startWait] = useCountdown(RESEND_SECONDS);
  const [problem, setProblem] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  async function again() {
    setProblem(null);
    setBusy(true);
    try {
      await auth.resendVerification(email);
      startWait(RESEND_SECONDS);
    } catch (failure) {
      if (failure instanceof ApiError && failure.code === "throttled") startWait(failure.retryAfter ?? RESEND_SECONDS);
      setProblem(failureText(failure));
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="card auth-card">
      <span className="badge badge-pend">Waiting for you</span>
      <div className="stack-6">
        <h1 ref={heading} tabIndex={-1}>
          Check your email
        </h1>
        <p className="muted">If an account exists for that address, a new link is on its way. The earlier link no longer works.</p>
      </div>
      <Alert kind="info">
        The reply is the same whether or not the address has an account, so nobody can use this page to find out who is registered.
      </Alert>
      {problem ? <Alert kind="bad">{problem}</Alert> : null}
      <button type="button" className="btn btn-block" disabled={left > 0 || busy} onClick={() => void again()}>
        {left > 0 ? `Send again in ${clock(left)}` : "Send again"}
      </button>
    </div>
  );
}

export function VerifyEmailPage() {
  useTitle("Verify your email");
  const location = useLocation();
  const navigate = useNavigate();
  // The token is read once and taken out of the address bar, so it is not kept in history.
  const [token] = useState(() => tokenFromHash(location.hash));
  const [phase, setPhase] = useState<Phase>(token ? "checking" : "ask");
  const [email, setEmail] = useState("");
  const checked = useRef(false);

  const check = useCallback(
    (value: string) => {
      setPhase("checking");
      auth.verifyEmail(value).then(
        () => setPhase("verified"),
        (error: unknown) => setPhase(error instanceof ApiError && error.code === "bad_link" ? "expired" : "failed"),
      );
    },
    [],
  );

  useEffect(() => {
    if (!token || checked.current) return;
    checked.current = true; // a link works once: StrictMode's second run must not use it again
    navigate({ pathname: location.pathname, search: location.search }, { replace: true });
    check(token);
  }, [token, check, navigate, location.pathname, location.search]);

  let body;
  if (phase === "checking") {
    body = (
      <div className="card auth-card" role="status">
        <h1>Checking your link…</h1>
      </div>
    );
  } else if (phase === "verified") body = <Verified />;
  else if (phase === "sent") body = <Sent email={email} />;
  else if (phase === "failed") {
    body = (
      <div className="card auth-card">
        <h1>We could not check the link</h1>
        <Alert kind="bad">The server did not answer as expected. Try again; if it keeps failing, the link may have been used, and you can ask for a new one.</Alert>
        <button type="button" className="btn btn-primary btn-block" onClick={() => token && check(token)}>
          Try again
        </button>
      </div>
    );
  } else {
    body = (
      <Ask
        expired={phase === "expired"}
        onSent={(sentTo) => {
          setEmail(sentTo);
          setPhase("sent");
        }}
      />
    );
  }

  return (
    <AuthLayout>
      <div className="auth-col">{body}</div>
    </AuthLayout>
  );
}
