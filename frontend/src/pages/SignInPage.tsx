import { useRef, useState, type FormEvent } from "react";
import { Link, Navigate, useLocation, useNavigate } from "react-router-dom";
import { ApiError, auth } from "../api/client";
import type { SignInState } from "../auth/guards";
import { useSession } from "../auth/session";
import { AuthLayout } from "../components/AuthLayout";
import { Alert, clock, TextField, useCountdown, useFocusFirstError } from "../components/Form";
import { ErrorNote, Loading } from "../components/Parts";
import { emailProblem, failureText, timeIn, waitWords } from "../lib/authForms";
import { useTitle } from "../lib/useTitle";

/** A path of this app and nothing else, so a crafted state cannot send anyone to another site. */
function safeFrom(from: string | undefined): string {
  return from && from.startsWith("/") && !from.startsWith("//") && !from.startsWith("/sign-in") ? from : "/";
}

type Failure =
  | { kind: "wrong" }
  | { kind: "unverified" }
  | { kind: "removed" }
  | { kind: "paused"; seconds: number | null }
  | { kind: "other"; text: string };

const ALERT = "sign-in-alert";

/** An unverified account: say so, with a way to get a new link. */
function Unverified({ email }: { email: string }) {
  const [left, startWait] = useCountdown();
  const [note, setNote] = useState<string | null>(null);
  const [sent, setSent] = useState(false);
  const [busy, setBusy] = useState(false);
  async function resend() {
    setBusy(true);
    setNote(null);
    try {
      await auth.resendVerification(email);
      setSent(true);
      startWait(60);
    } catch (error) {
      if (error instanceof ApiError && error.code === "throttled") startWait(error.retryAfter ?? 60);
      setNote(failureText(error));
    } finally {
      setBusy(false);
    }
  }
  return (
    <>
      <Alert kind="warn" id={ALERT}>
        Verify your email before signing in. We sent a link to {email}.
      </Alert>
      {sent ? (
        <p role="status" className="small c-pass">
          If that address can use it, a new link is on its way.
        </p>
      ) : null}
      {note ? <Alert kind="bad">{note}</Alert> : null}
      <button type="button" className="btn btn-block" disabled={busy || left > 0} onClick={() => void resend()}>
        {left > 0 ? `Send again in ${clock(left)}` : "Send a new link"}
      </button>
    </>
  );
}

function FailureAlert({ failure, email }: { failure: Failure; email: string }) {
  switch (failure.kind) {
    case "wrong":
      // The same words for a wrong password and an address with no account.
      return (
        <Alert kind="bad" id={ALERT}>
          That email and password do not match. Check them and try again.
        </Alert>
      );
    case "unverified":
      return <Unverified email={email} />;
    case "removed":
      return (
        <Alert kind="bad" id={ALERT}>
          This account is no longer a member of the workspace. Ask an admin.
        </Alert>
      );
    case "paused":
      return (
        <Alert kind="bad" id={ALERT}>
          Too many attempts. Sign-in is paused for a while
          {failure.seconds ? `: try again at ${timeIn(failure.seconds)} (in ${waitWords(failure.seconds)})` : ""}, or{" "}
          <Link className="link" to="/reset-password">
            reset your password
          </Link>
          .
        </Alert>
      );
    case "other":
      return (
        <Alert kind="bad" id={ALERT}>
          {failure.text}
        </Alert>
      );
  }
}

export function SignInPage() {
  useTitle("Sign in");
  const session = useSession();
  const navigate = useNavigate();
  const location = useLocation();
  const state = (location.state ?? {}) as SignInState;
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [emailError, setEmailError] = useState<string | null>(null);
  const [passwordError, setPasswordError] = useState<string | null>(null);
  const [failure, setFailure] = useState<Failure | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [busy, setBusy] = useState(false);
  const form = useRef<HTMLFormElement>(null);
  useFocusFirstError(form, attempt);

  const status = session.status;
  if (session.loading) return <AuthLayout><Loading what="the page" /></AuthLayout>;
  if (session.failed || !status) {
    return (
      <AuthLayout>
        <ErrorNote error={null} what="this page" onRetry={session.retry} />
      </AuthLayout>
    );
  }
  if (session.signedIn) return <Navigate to={safeFrom(state.from)} replace />;

  async function submit(event: FormEvent) {
    event.preventDefault();
    setFailure(null);
    const found = emailProblem(email);
    const missing = password ? null : "Enter your password.";
    setEmailError(found);
    setPasswordError(missing);
    if (found || missing) return setAttempt((count) => count + 1);
    setBusy(true);
    try {
      const me = await auth.signIn(email.trim(), password);
      session.started(me);
      navigate(safeFrom(state.from), { replace: true });
    } catch (error) {
      setPassword("");
      if (error instanceof ApiError && error.code === "wrong_credentials") setFailure({ kind: "wrong" });
      else if (error instanceof ApiError && error.code === "unverified") setFailure({ kind: "unverified" });
      else if (error instanceof ApiError && error.code === "removed") setFailure({ kind: "removed" });
      else if (error instanceof ApiError && error.code === "throttled") setFailure({ kind: "paused", seconds: error.retryAfter });
      else setFailure({ kind: "other", text: failureText(error) });
      setAttempt((count) => count + 1);
    } finally {
      setBusy(false);
    }
  }

  // The password field is the one to return to after a rejected attempt (it was cleared).
  const passwordInvalid = failure?.kind === "wrong" || failure?.kind === "paused" || failure?.kind === "other";
  return (
    <AuthLayout
      aside={
        status.registration_open ? (
          <>
            New here?{" "}
            <Link className="link" to="/register">
              Create an account
            </Link>
          </>
        ) : null
      }
    >
      <div className="auth-col">
        <form ref={form} className="card auth-card" onSubmit={(event) => void submit(event)} noValidate aria-labelledby="sign-in-title">
          <div className="stack-6">
            <h1 id="sign-in-title">Welcome back</h1>
            <p className="muted">Sign in to Hermetic.</p>
          </div>
          {state.ended ? <Alert kind="info">Your session ended. Sign in again to continue.</Alert> : null}
          {state.notice === "left" ? <Alert kind="ok">You left the workspace. Your sessions and tokens there have ended.</Alert> : null}
          {state.notice === "reset" ? <Alert kind="ok">Your password was changed. Sign in with the new one.</Alert> : null}
          {!status.accounts ? (
            <Alert kind="info">This server does not keep accounts, so there is nothing to sign in to.</Alert>
          ) : status.setup ? (
            <Alert kind="info">
              No account exists yet.{" "}
              <Link className="link" to="/register">
                Register the Owner
              </Link>{" "}
              to turn sign-in on.
            </Alert>
          ) : null}
          <TextField
            id="email"
            label="Email"
            type="email"
            autoComplete="username"
            value={email}
            onChange={(event) => setEmail(event.target.value)}
            error={emailError}
            required
          />
          <TextField
            id="password"
            label="Password"
            type="password"
            autoComplete="current-password"
            value={password}
            onChange={(event) => setPassword(event.target.value)}
            error={passwordError}
            invalid={passwordInvalid}
            alertId={ALERT}
            aside={
              <Link className="link small" to="/reset-password">
                Forgot password?
              </Link>
            }
            required
          />
          <button type="submit" className="btn btn-primary btn-block" disabled={busy}>
            {busy ? "Signing in…" : "Sign in"}
          </button>
          {failure ? <FailureAlert failure={failure} email={email.trim()} /> : null}
          <div className="sep">or</div>
          <button type="button" className="btn btn-block" disabled aria-describedby="sso-note">
            Continue with SSO
          </button>
          <p id="sso-note" className="hint">
            <span className="badge">Not available yet</span> Single sign-on (Okta, Microsoft Entra, Google) is coming. This is
            where it will appear; your admin will turn it on.
          </p>
        </form>
      </div>
    </AuthLayout>
  );
}
