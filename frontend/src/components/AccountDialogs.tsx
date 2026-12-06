import { useEffect, useRef, useState, type FormEvent } from "react";
import { account, ApiError, members } from "../api/client";
import type { LegacyToken, Token, TokenCreated } from "../api/types";
import { accountFailureText, leaveFailureText } from "../lib/accountText";
import { requiredProblem } from "../lib/authForms";
import { CopyButton } from "./CopyButton";
import { Dialog, DialogActions } from "./Dialog";
import { Alert, TextField, useFocusFirstError } from "./Form";

/** The longest name the server takes for a token. */
const MAX_NAME = 100;

/**
 * Makes a personal API token. The same dialog then shows the secret, once: it lives only in this
 * component's state (never the URL, storage or the query cache), so closing the dialog drops it.
 * While it is shown, Escape does nothing (the dialog counts as busy): the only way out is the
 * button that says it has been saved.
 */
export function CreateTokenDialog({ onClose, onCreated }: { onClose: () => void; onCreated: () => void }) {
  const [name, setName] = useState("");
  const [nameError, setNameError] = useState<string | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [busy, setBusy] = useState(false);
  const [created, setCreated] = useState<TokenCreated | null>(null);
  const form = useRef<HTMLFormElement>(null);
  useFocusFirstError(form, attempt);
  // The dialog stays the same one when the secret replaces the form, so its own focus step does not
  // run again: the form's button is gone, and focus goes to the button that ends the dialog.
  const saved = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (created) saved.current?.focus();
  }, [created]);

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (busy) return;
    setProblem(null);
    const found = requiredProblem(name, "a name for the token, such as ci or laptop");
    setNameError(found);
    if (found) return setAttempt((count) => count + 1);
    setBusy(true);
    try {
      setCreated(await account.createToken(name.trim()));
      onCreated();
    } catch (failure) {
      if (failure instanceof ApiError && failure.code === "validation") {
        setNameError(`Enter a name of 1 to ${MAX_NAME} characters.`);
        setAttempt((count) => count + 1);
      } else setProblem(accountFailureText(failure));
    } finally {
      setBusy(false);
    }
  }

  if (created) {
    return (
      <Dialog
        title="Copy your new token now"
        description="You will not see this again. Only a fingerprint of it is kept, so a lost token cannot be read back, only replaced."
        onClose={onClose}
        busy
      >
        <div className="stack-12">
          <span className="small muted">Token “{created.name}”</span>
          <code className="secret" aria-label="The new token">
            {created.secret}
          </code>
          <div>
            <CopyButton label="Copy token" payload={() => ({ text: created.secret, done: "Copied token" })} />
          </div>
          <Alert kind="warn">
            Set it as <code>HERMETIC_API_TOKEN</code> where you run <code>hermetic run --history-dir</code>. It can only record
            runs, and stops working when it is revoked or your role drops to Viewer.
          </Alert>
        </div>
        <DialogActions>
          <button ref={saved} type="button" className="btn btn-primary" data-autofocus onClick={onClose}>
            I have saved the token
          </button>
        </DialogActions>
      </Dialog>
    );
  }

  return (
    <Dialog title="Create an API token" description="A named token that can only record runs." onClose={onClose} busy={busy}>
      <form ref={form} className="stack-16" onSubmit={(event) => void submit(event)} noValidate>
        <TextField
          id="token-name"
          label="Name"
          autoComplete="off"
          maxLength={MAX_NAME}
          value={name}
          onChange={(event) => setName(event.target.value)}
          hint="What it is for, such as ci or laptop."
          error={nameError}
          required
        />
        {problem ? <Alert kind="bad">{problem}</Alert> : null}
        <DialogActions>
          <button type="button" className="btn" onClick={onClose} disabled={busy}>
            Cancel
          </button>
          <button type="submit" className="btn btn-primary" disabled={busy}>
            {busy ? "Creating…" : "Create token"}
          </button>
        </DialogActions>
      </form>
    </Dialog>
  );
}

export function RevokeTokenDialog({
  token,
  onClose,
  onDone,
  onGone,
  owner,
}: {
  token: Token;
  /** Set when an Admin or the Owner revokes someone else's token: whose it is, named in the dialog. */
  owner?: string;
  onClose: () => void;
  onDone: () => void;
  /** The server no longer has the token: nothing to revoke any more. */
  onGone: () => void;
}) {
  const [problem, setProblem] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  async function confirm() {
    setProblem(null);
    setBusy(true);
    try {
      await account.revokeToken(token.id);
      onDone();
    } catch (failure) {
      if (failure instanceof ApiError && failure.code === "not_found") onGone();
      else setProblem(accountFailureText(failure));
    } finally {
      setBusy(false);
    }
  }
  return (
    <Dialog
      kind="alertdialog"
      title={`Revoke the token “${token.name}”?`}
      description={
        owner
          ? `This is ${owner}'s token. It stops working at once: a job of theirs that still uses it gets a 401 and its run is not stored.`
          : "It stops working at once. A job that still uses it gets a 401 and its run is not stored."
      }
      onClose={onClose}
      busy={busy}
    >
      <div className="small muted">
        Starts with <code>{token.prefix}</code>
      </div>
      {owner ? <div className="small muted">The revocation is written to the audit log with your name.</div> : null}
      {problem ? <Alert kind="bad">{problem}</Alert> : null}
      <DialogActions>
        <button type="button" className="btn" data-autofocus onClick={onClose} disabled={busy}>
          Cancel
        </button>
        <button type="button" className="btn btn-danger" onClick={() => void confirm()} disabled={busy}>
          {busy ? "Revoking…" : "Revoke token"}
        </button>
      </DialogActions>
    </Dialog>
  );
}

/** Turns the legacy shared ingest token off or on, after saying what that means. */
export function LegacyTokenDialog({
  turnOn,
  onClose,
  onDone,
}: {
  /** The change asked for: true to accept the shared token again. */
  turnOn: boolean;
  onClose: () => void;
  onDone: (setting: LegacyToken) => void;
}) {
  const [problem, setProblem] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  async function confirm() {
    setProblem(null);
    setBusy(true);
    try {
      onDone(await account.setLegacyToken(turnOn));
    } catch (failure) {
      setProblem(accountFailureText(failure));
    } finally {
      setBusy(false);
    }
  }
  return (
    <Dialog
      kind="alertdialog"
      title={turnOn ? "Accept the shared token again?" : "Turn off the shared token?"}
      description={
        turnOn
          ? "Anyone who holds the shared HERMETIC_API_TOKEN can record runs again."
          : "From now on only personal tokens can record runs. Personal tokens are not affected."
      }
      onClose={onClose}
      busy={busy}
    >
      <ul className="muted">
        {turnOn ? (
          <li>Runs recorded with it have no person and no token: the audit log names the actor “legacy shared token”.</li>
        ) : (
          <>
            <li>CI jobs and scripts that still send the shared token get a 401, and their runs are not stored, until they switch to a personal token.</li>
            <li>Runs already recorded with it stay as they are, with no person.</li>
          </>
        )}
        <li>The change is written to the audit log with your name. You can change it back here.</li>
      </ul>
      {problem ? <Alert kind="bad">{problem}</Alert> : null}
      <DialogActions>
        <button type="button" className="btn" data-autofocus onClick={onClose} disabled={busy}>
          Cancel
        </button>
        <button type="button" className={turnOn ? "btn btn-primary" : "btn btn-danger"} onClick={() => void confirm()} disabled={busy}>
          {busy ? "Saving…" : turnOn ? "Accept the shared token" : "Turn off the shared token"}
        </button>
      </DialogActions>
    </Dialog>
  );
}

/** Leaving the workspace on one's own. Nothing happens until the password is confirmed; Cancel has
 * focus. The password lives only in this component's state. */
export function LeaveDialog({ onClose, onDone }: { onClose: () => void; onDone: () => void }) {
  const [password, setPassword] = useState("");
  const [passwordError, setPasswordError] = useState<string | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [busy, setBusy] = useState(false);
  const form = useRef<HTMLFormElement>(null);
  useFocusFirstError(form, attempt);

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (busy) return;
    setProblem(null);
    if (!password) {
      setPasswordError("Enter your password to confirm.");
      return setAttempt((count) => count + 1);
    }
    setPasswordError(null);
    setBusy(true);
    try {
      await members.leave(password);
      onDone();
    } catch (failure) {
      if (failure instanceof ApiError && failure.code === "wrong_password") {
        setPassword("");
        setPasswordError("That password is not right. Enter your own password.");
        setAttempt((count) => count + 1);
      } else setProblem(leaveFailureText(failure));
      setBusy(false);
    }
  }

  return (
    <Dialog
      kind="alertdialog"
      title="Leave this workspace?"
      description="You are signed out everywhere and your personal tokens stop working. Your past runs stay under your name. An Admin can invite you again."
      onClose={onClose}
      busy={busy}
    >
      <form ref={form} className="stack-16" onSubmit={(event) => void submit(event)} noValidate>
        <TextField
          id="leave-password"
          label="Your password"
          type="password"
          autoComplete="current-password"
          value={password}
          onChange={(event) => setPassword(event.target.value)}
          error={passwordError}
        />
        {problem ? <Alert kind="bad">{problem}</Alert> : null}
        <DialogActions>
          <button type="button" className="btn" data-autofocus onClick={onClose} disabled={busy}>
            Cancel
          </button>
          <button type="submit" className="btn btn-danger" disabled={busy}>
            {busy ? "Leaving…" : "Leave workspace"}
          </button>
        </DialogActions>
      </form>
    </Dialog>
  );
}
