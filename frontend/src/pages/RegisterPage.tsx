import { useRef, useState, type FormEvent } from "react";
import { Link } from "react-router-dom";
import { ApiError, auth } from "../api/client";
import { useSession } from "../auth/session";
import { AuthLayout } from "../components/AuthLayout";
import { Alert, clock, TextField, useCountdown, useFocusFirstError, useHeadingFocus } from "../components/Form";
import { ErrorNote, Loading } from "../components/Parts";
import {
  emailProblem,
  failureText,
  newPasswordProblem,
  requiredProblem,
  serverFieldErrors,
} from "../lib/authForms";
import { useTitle } from "../lib/useTitle";

type Field = "email" | "password" | "workspace" | "setup_code";
type Errors = Partial<Record<Field, string>>;

/** The server limits resending to once a minute per address. */
const RESEND_SECONDS = 60;

function Closed({ accounts }: { accounts: boolean }) {
  const heading = useHeadingFocus();
  return (
    <div className="card auth-card">
      <h1 ref={heading} tabIndex={-1}>
        {accounts ? "Registration is closed" : "This server has no accounts"}
      </h1>
      <p className="muted">
        {accounts
          ? "People join this workspace by invitation. Ask an admin to invite you, then open the link in the email."
          : "Accounts need a database history. The dashboard here is open to anyone who can reach it."}
      </p>
      <Link to={accounts ? "/sign-in" : "/"} className="btn btn-primary btn-block">
        {accounts ? "Go to sign in" : "Go to the dashboard"}
      </Link>
    </div>
  );
}

function Sent({ email, onRestart }: { email: string; onRestart: () => void }) {
  const heading = useHeadingFocus();
  // The link was sent a moment ago, so the first resend must wait a minute.
  const [left, startWait] = useCountdown(RESEND_SECONDS);
  const [note, setNote] = useState<"sent" | string | null>(null);
  const [busy, setBusy] = useState(false);
  async function resend() {
    setBusy(true);
    setNote(null);
    try {
      await auth.resendVerification(email);
      setNote("sent");
      startWait(RESEND_SECONDS);
    } catch (error) {
      if (error instanceof ApiError && error.code === "throttled") startWait(error.retryAfter ?? RESEND_SECONDS);
      setNote(failureText(error));
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="stack-10 auth-col">
      <span className="small muted">Step 2 of 2</span>
      <div className="card auth-card">
        <div className="avatar avatar-lg" aria-hidden="true">
          @
        </div>
        <div className="stack-6">
          <h1 ref={heading} tabIndex={-1}>
            Check your email
          </h1>
          <p className="muted">
            We sent a link to <b className="strong-2">{email}</b>. Open it on this device to finish creating your workspace.
          </p>
        </div>
        <Alert kind="info">The link works once and expires in 24 hours. Until you open it you cannot sign in.</Alert>
        {note === "sent" ? (
          <p role="status" className="small c-pass">
            If that address can use it, a new link is on its way. The earlier link no longer works.
          </p>
        ) : note ? (
          <Alert kind="bad">{note}</Alert>
        ) : null}
        <button type="button" className="btn btn-block" disabled={left > 0 || busy} onClick={() => void resend()}>
          {left > 0 ? `Send again in ${clock(left)}` : "Send a new link"}
        </button>
        <p className="small muted">
          Wrong address?{" "}
          <button type="button" className="link-btn" onClick={onRestart}>
            Start again
          </button>
          . Nothing arrived? Check spam, then resend. You can resend once a minute.
        </p>
      </div>
    </div>
  );
}

function Form({ mailReady, onSent }: { mailReady: boolean; onSent: (email: string) => void }) {
  const { refresh } = useSession();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [workspace, setWorkspace] = useState("");
  const [setupCode, setSetupCode] = useState("");
  const [errors, setErrors] = useState<Errors>({});
  const [attempt, setAttempt] = useState(0);
  const [problem, setProblem] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const form = useRef<HTMLFormElement>(null);
  useFocusFirstError(form, attempt);

  function fail(found: Errors) {
    setErrors(found);
    setAttempt((count) => count + 1);
  }

  async function submit(event: FormEvent) {
    event.preventDefault();
    setProblem(null);
    const found: Errors = {};
    const checks: [Field, string | null][] = [
      ["email", emailProblem(email)],
      ["password", newPasswordProblem(password)],
      ["workspace", requiredProblem(workspace, "a workspace name")],
      ["setup_code", requiredProblem(setupCode, "the setup code")],
    ];
    for (const [field, text] of checks) if (text) found[field] = text;
    if (Object.keys(found).length > 0) return fail(found);
    setErrors({});
    setBusy(true);
    try {
      await auth.register({ email: email.trim(), password, workspace: workspace.trim(), setup_code: setupCode.trim() });
      setPassword("");
      setSetupCode("");
      onSent(email.trim().toLowerCase());
    } catch (error) {
      if (error instanceof ApiError && error.code === "setup_code") {
        fail({ setup_code: "That setup code is not right. It is printed in the server log when the server starts." });
      } else if (error instanceof ApiError && error.code === "registration_closed") {
        refresh(); // someone registered first: the page becomes the closed one
      } else if (error instanceof ApiError && error.code === "validation") {
        const fromServer = serverFieldErrors(error);
        if (Object.keys(fromServer).length > 0) fail(fromServer);
        else setProblem(failureText(error));
      } else {
        setProblem(failureText(error));
      }
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="stack-10 auth-col">
      <span className="small muted">Step 1 of 2</span>
      <form ref={form} className="card auth-card" onSubmit={(event) => void submit(event)} noValidate aria-labelledby="register-title">
        <div className="stack-6">
          <h1 id="register-title">Create your account</h1>
          <p className="muted">You will be the owner of this Hermetic workspace. You can invite your team afterwards.</p>
        </div>
        {mailReady ? null : (
          <Alert kind="warn" id="mail-note">
            This server cannot send email yet, so it cannot send the link you need. Whoever runs it sets that up with the SMTP
            options (<code>--smtp-host</code>, <code>--smtp-from</code>, <code>--public-url</code>); then try again.
          </Alert>
        )}
        <TextField
          id="email"
          label="Work email"
          type="email"
          autoComplete="email"
          value={email}
          onChange={(event) => setEmail(event.target.value)}
          hint="We send a link to confirm this address."
          error={errors.email}
          required
        />
        <TextField
          id="password"
          label="Password"
          type="password"
          autoComplete="new-password"
          value={password}
          onChange={(event) => setPassword(event.target.value)}
          hint="At least 12 characters. A passphrase works well."
          error={errors.password}
          required
        />
        <TextField
          id="workspace"
          label="Workspace name"
          type="text"
          autoComplete="organization"
          value={workspace}
          onChange={(event) => setWorkspace(event.target.value)}
          hint="Shown to people you invite."
          error={errors.workspace}
          required
        />
        <TextField
          id="setup-code"
          label="Setup code"
          type="text"
          autoComplete="one-time-code"
          autoCapitalize="none"
          spellCheck={false}
          value={setupCode}
          onChange={(event) => setSetupCode(event.target.value)}
          hint="Printed in the server log when the server started. It proves you control this server."
          error={errors.setup_code}
          required
        />
        {problem ? <Alert kind="bad">{problem}</Alert> : null}
        <button type="submit" className="btn btn-primary btn-block" disabled={busy || !mailReady} aria-describedby={mailReady ? undefined : "mail-note"}>
          {busy ? "Creating…" : "Create account"}
        </button>
        <p className="small muted">Nothing is shared until you verify your email.</p>
      </form>
    </div>
  );
}

export function RegisterPage() {
  useTitle("Create your account");
  const session = useSession();
  const [sentTo, setSentTo] = useState<string | null>(null);
  const status = session.status;

  let body;
  if (session.loading) body = <Loading what="the page" />;
  else if (session.failed || !status) body = <ErrorNote error={null} what="this page" onRetry={session.retry} />;
  else if (sentTo) body = <Sent email={sentTo} onRestart={() => setSentTo(null)} />;
  else if (!status.accounts || !status.registration_open) body = <Closed accounts={status.accounts} />;
  else body = <Form mailReady={status.email} onSent={setSentTo} />;

  return (
    <AuthLayout
      aside={
        <>
          Already have an account?{" "}
          <Link className="link" to="/sign-in">
            Sign in
          </Link>
        </>
      }
    >
      {body}
    </AuthLayout>
  );
}
