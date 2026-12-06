import { useEffect, useRef, useState, type FormEvent } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { ApiError, auth } from "../api/client";
import type { SignInState } from "../auth/guards";
import { AuthLayout } from "../components/AuthLayout";
import { Alert, TextField, useFocusFirstError, useHeadingFocus } from "../components/Form";
import { emailProblem, failureText, newPasswordProblem, serverFieldErrors, tokenFromHash } from "../lib/authForms";
import { useTitle } from "../lib/useTitle";

function Requested() {
  const heading = useHeadingFocus();
  return (
    <div className="card auth-card">
      <div className="stack-6">
        <h1 ref={heading} tabIndex={-1}>
          Check your email
        </h1>
        <p className="muted">If an account exists for that address, a reset link is on its way. It works once and lasts 1 hour.</p>
      </div>
      <Alert kind="info">The reply is the same whether or not the address has an account.</Alert>
      <Link to="/sign-in" className="btn btn-block">
        Back to sign in
      </Link>
    </div>
  );
}

/** Step one: ask for a link. */
function Request({ onSent }: { onSent: () => void }) {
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
      await auth.requestReset(email.trim());
      onSent();
    } catch (failure) {
      setProblem(failureText(failure));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form ref={form} className="card auth-card" onSubmit={(event) => void submit(event)} noValidate aria-labelledby="reset-title">
      <div className="stack-6">
        <h1 id="reset-title">Reset your password</h1>
        <p className="muted">Enter your email and we will send a link if an account exists.</p>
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
        {busy ? "Sending…" : "Send reset link"}
      </button>
      <Alert kind="info">Reset links last 1 hour and work once. Resetting signs you out everywhere.</Alert>
      <p className="small muted">
        Remembered it?{" "}
        <Link className="link" to="/sign-in">
          Sign in
        </Link>
        .
      </p>
    </form>
  );
}

/** Step two: the link's token and a new password. */
function Choose({ token, onExpired }: { token: string; onExpired: () => void }) {
  const navigate = useNavigate();
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [problem, setProblem] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const form = useRef<HTMLFormElement>(null);
  useFocusFirstError(form, attempt);

  async function submit(event: FormEvent) {
    event.preventDefault();
    setProblem(null);
    const found = newPasswordProblem(password);
    setError(found);
    if (found) return setAttempt((count) => count + 1);
    setBusy(true);
    try {
      await auth.confirmReset(token, password);
      const state: SignInState = { notice: "reset" };
      navigate("/sign-in", { replace: true, state });
    } catch (failure) {
      if (failure instanceof ApiError && failure.code === "bad_link") {
        setPassword("");
        return onExpired();
      }
      const fromServer = serverFieldErrors(failure).password;
      if (fromServer) {
        setPassword("");
        setError(fromServer);
        setAttempt((count) => count + 1);
      } else setProblem(failureText(failure)); // throttled or unreachable: keep what they typed
    } finally {
      setBusy(false);
    }
  }

  return (
    <form ref={form} className="card auth-card" onSubmit={(event) => void submit(event)} noValidate aria-labelledby="choose-title">
      <div className="stack-6">
        <h1 id="choose-title">Choose a new password</h1>
        <p className="muted">Resetting signs you out everywhere.</p>
      </div>
      <TextField
        id="password"
        label="New password"
        type="password"
        autoComplete="new-password"
        value={password}
        onChange={(event) => setPassword(event.target.value)}
        hint="At least 12 characters. A passphrase works well."
        error={error}
        required
      />
      {problem ? <Alert kind="bad">{problem}</Alert> : null}
      <button type="submit" className="btn btn-primary btn-block" disabled={busy}>
        {busy ? "Saving…" : "Change password"}
      </button>
    </form>
  );
}

function Expired({ onAsk }: { onAsk: () => void }) {
  const heading = useHeadingFocus();
  return (
    <div className="card auth-card">
      <span className="badge badge-bad">Link no longer works</span>
      <div className="stack-6">
        <h1 ref={heading} tabIndex={-1}>
          This link has expired
        </h1>
        <p className="muted">Reset links last 1 hour and work once. Ask for a new one.</p>
      </div>
      <button type="button" className="btn btn-primary btn-block" onClick={onAsk}>
        Ask for a new link
      </button>
    </div>
  );
}

type Step = "request" | "requested" | "choose" | "expired";

export function ResetPasswordPage() {
  useTitle("Reset your password");
  const location = useLocation();
  const navigate = useNavigate();
  // The token is read once and taken out of the address bar, so it is not kept in history.
  const [token] = useState(() => tokenFromHash(location.hash));
  const [step, setStep] = useState<Step>(token ? "choose" : "request");

  useEffect(() => {
    if (token) navigate({ pathname: location.pathname, search: location.search }, { replace: true });
  }, [token, navigate, location.pathname, location.search]);

  let body;
  if (step === "requested") body = <Requested />;
  else if (step === "expired") body = <Expired onAsk={() => setStep("request")} />;
  else if (step === "choose" && token) body = <Choose token={token} onExpired={() => setStep("expired")} />;
  else body = <Request onSent={() => setStep("requested")} />;

  return (
    <AuthLayout>
      <div className="auth-col">{body}</div>
    </AuthLayout>
  );
}
