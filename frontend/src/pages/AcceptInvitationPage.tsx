import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { ApiError, members } from "../api/client";
import type { InvitationPreview } from "../api/types";
import { useSession } from "../auth/session";
import { RoleBadge } from "../components/Badges";
import { AuthLayout } from "../components/AuthLayout";
import { Alert, TextField, useFocusFirstError, useHeadingFocus } from "../components/Form";
import { failureText, newPasswordProblem, requiredProblem, serverFieldErrors, tokenFromHash } from "../lib/authForms";
import { ROLE_ABILITY } from "../lib/roles";
import { useTitle } from "../lib/useTitle";

type Phase =
  | { kind: "checking" }
  | { kind: "ready"; preview: InvitationPreview }
  | { kind: "unusable" } // no link, or the server's one answer for unknown, expired, cancelled and used
  | { kind: "no-accounts" }
  | { kind: "failed"; text: string };

/** The server answers one 400 for an unknown, expired, cancelled and used link, so it cannot be
 * told which it was: the page lists what it can be and what to do. */
function Unusable() {
  const heading = useHeadingFocus();
  return (
    <div className="card auth-card">
      <span className="badge badge-bad">Invitation not usable</span>
      <div className="stack-6">
        <h1 ref={heading} tabIndex={-1}>
          This invitation cannot be used
        </h1>
        <p className="muted">
          The link may have expired (invitations last 7 days), been cancelled by an admin, or already been used. For safety the
          server does not say which.
        </p>
      </div>
      <p className="muted">Ask an admin of the workspace to send a new invitation. If you already joined, sign in.</p>
      <Link to="/sign-in" className="btn btn-block">
        Sign in
      </Link>
    </div>
  );
}

function Failed({ text, onRetry }: { text: string; onRetry: () => void }) {
  const heading = useHeadingFocus();
  return (
    <div className="card auth-card">
      <h1 ref={heading} tabIndex={-1}>
        We could not check the invitation
      </h1>
      <Alert kind="bad">{text}</Alert>
      <button type="button" className="btn btn-primary btn-block" onClick={onRetry}>
        Try again
      </button>
    </div>
  );
}

function Join({ token, preview, onUnusable }: { token: string; preview: InvitationPreview; onUnusable: () => void }) {
  const session = useSession();
  const navigate = useNavigate();
  const heading = useHeadingFocus();
  const [name, setName] = useState("");
  const [password, setPassword] = useState("");
  const [errors, setErrors] = useState<{ name?: string; password?: string }>({});
  const [problem, setProblem] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [busy, setBusy] = useState(false);
  const form = useRef<HTMLFormElement>(null);
  useFocusFirstError(form, attempt);

  async function submit(event: FormEvent) {
    event.preventDefault();
    setProblem(null);
    const found = { name: requiredProblem(name, "your name") ?? undefined, password: newPasswordProblem(password) ?? undefined };
    setErrors(found);
    if (found.name || found.password) return setAttempt((count) => count + 1);
    setBusy(true);
    try {
      // The server opens a session, as sign-in does: this person lands on the dashboard, signed in.
      const me = await members.acceptInvitation(token, name.trim(), password);
      session.started(me);
      navigate("/", { replace: true });
    } catch (error) {
      if (error instanceof ApiError && error.code === "bad_link") return onUnusable();
      const fields = serverFieldErrors(error);
      if (fields.name || fields.password) setErrors({ name: fields.name, password: fields.password });
      else setProblem(failureText(error));
      setAttempt((count) => count + 1);
    } finally {
      setBusy(false);
    }
  }

  return (
    <form ref={form} className="card auth-card" onSubmit={(event) => void submit(event)} noValidate aria-labelledby="accept-title">
      <div className="stack-8">
        <span className="small muted">You have been invited to</span>
        <h1 id="accept-title" ref={heading} tabIndex={-1}>
          {preview.workspace}
        </h1>
        <div className="stack-6">
          <span className="small muted">You will join as</span>
          <RoleBadge role={preview.role} />
        </div>
        <p className="small muted">{ROLE_ABILITY[preview.role]} An admin can change your role later.</p>
      </div>
      <TextField
        id="email"
        label="Email"
        type="email"
        value={preview.email}
        readOnly
        hint="Set by the invitation. It cannot be changed here."
      />
      <TextField
        id="name"
        label="Your name"
        autoComplete="name"
        value={name}
        onChange={(event) => setName(event.target.value)}
        error={errors.name}
        required
      />
      <TextField
        id="password"
        label="Create a password"
        type="password"
        autoComplete="new-password"
        value={password}
        onChange={(event) => setPassword(event.target.value)}
        hint="At least 12 characters. A passphrase works well."
        error={errors.password}
        required
      />
      {problem ? <Alert kind="bad">{problem}</Alert> : null}
      <button type="submit" className="btn btn-primary btn-block" disabled={busy}>
        {busy ? "Joining…" : "Accept invitation and sign in"}
      </button>
      <p className="small muted">
        Already joined?{" "}
        <Link className="link" to="/sign-in">
          Sign in
        </Link>
        .
      </p>
    </form>
  );
}

export function AcceptInvitationPage() {
  useTitle("Accept invitation");
  const location = useLocation();
  const navigate = useNavigate();
  // The token is read once, kept in memory only, and taken out of the address bar.
  const [token] = useState(() => tokenFromHash(location.hash));
  const [phase, setPhase] = useState<Phase>(token ? { kind: "checking" } : { kind: "unusable" });
  const asked = useRef(false);

  const look = useCallback((value: string) => {
    setPhase({ kind: "checking" });
    members.previewInvitation(value).then(
      (preview) => setPhase({ kind: "ready", preview }),
      (error: unknown) => {
        if (error instanceof ApiError && error.code === "bad_link") setPhase({ kind: "unusable" });
        else if (error instanceof ApiError && (error.code === "no_accounts" || error.status === 404)) setPhase({ kind: "no-accounts" });
        else setPhase({ kind: "failed", text: failureText(error) });
      },
    );
  }, []);

  useEffect(() => {
    if (!token || asked.current) return;
    asked.current = true; // StrictMode runs this twice: the preview is asked once
    navigate({ pathname: location.pathname, search: location.search }, { replace: true });
    look(token);
  }, [token, look, navigate, location.pathname, location.search]);

  let body;
  if (phase.kind === "checking") {
    body = (
      <div className="card auth-card" role="status">
        <h1>Checking your invitation…</h1>
      </div>
    );
  } else if (phase.kind === "ready" && token) {
    body = <Join token={token} preview={phase.preview} onUnusable={() => setPhase({ kind: "unusable" })} />;
  } else if (phase.kind === "no-accounts") {
    body = (
      <div className="card auth-card">
        <h1>This server has no accounts</h1>
        <p className="muted">There is nothing to join here. The dashboard is open to anyone who can reach it.</p>
        <Link to="/" className="btn btn-primary btn-block">
          Go to the dashboard
        </Link>
      </div>
    );
  } else if (phase.kind === "failed") {
    body = <Failed text={phase.text} onRetry={() => token && look(token)} />;
  } else {
    body = <Unusable />;
  }

  return (
    <AuthLayout>
      <div className="auth-col">{body}</div>
    </AuthLayout>
  );
}
