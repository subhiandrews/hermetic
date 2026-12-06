import { useRef, useState, type FormEvent, type ReactNode } from "react";
import { ApiError, members } from "../api/client";
import type { GrantableRole, Invitation, Member } from "../api/types";
import { emailProblem, serverFieldErrors } from "../lib/authForms";
import { isRefusal, memberFailureText, refusalText } from "../lib/memberText";
import { GRANTABLE_ROLES, ROLE_ABILITY, ROLE_LABEL, type Role } from "../lib/roles";
import { Dialog, DialogActions } from "./Dialog";
import { Alert, TextField, useFocusFirstError } from "./Form";

/** The person as a sentence names them: their name, or the address when they gave none. */
export function personName(member: Pick<Member, "name" | "email">): string {
  return member.name?.trim() || member.email;
}

/** Fixed text inside a dialog, which the dialog's own description already announces: no live region. */
function Note({ kind, children }: { kind: "warn" | "bad"; children: ReactNode }) {
  return <div className={`alert alert-${kind}`}>{children}</div>;
}

/** Called when the server refused a change for a rule: the dialog closes and the reason is shown. */
type Refused = (reason: string) => void;

/** The most addresses one invitation request takes (`MAX_INVITES` in the server's models). */
export const MAX_INVITES = 20;

/** Addresses typed with commas, spaces or new lines between them, lower-cased, each once. */
export function parseEmails(text: string): string[] {
  return [...new Set(text.split(/[\s,;]+/).map((part) => part.trim().toLowerCase()).filter(Boolean))];
}

/** Why a typed list of addresses cannot be sent, or null. */
export function emailsProblem(emails: string[]): string | null {
  if (emails.length === 0) return "Enter at least one email address.";
  if (emails.length > MAX_INVITES) return `Invite at most ${MAX_INVITES} people at a time.`;
  const bad = emails.find((email) => emailProblem(email));
  return bad ? `"${bad}" is not an email address, like name@company.example.` : null;
}

/** `memberEmails` are the workspace's members as the page last loaded them: when the server says
 * one of the typed addresses is a member (`already_member`, which names nobody), the first typed
 * address on that list is the one to point at. */
export function InviteDialog({
  memberEmails,
  onClose,
  onSent,
}: {
  memberEmails: string[];
  onClose: () => void;
  onSent: (sent: Invitation[]) => void;
}) {
  const [text, setText] = useState("");
  const [role, setRole] = useState<GrantableRole>("viewer");
  const [error, setError] = useState<string | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [busy, setBusy] = useState(false);
  const form = useRef<HTMLFormElement>(null);
  useFocusFirstError(form, attempt);
  const emails = parseEmails(text);

  async function submit(event: FormEvent) {
    event.preventDefault();
    setProblem(null);
    const found = emailsProblem(emails);
    setError(found);
    if (found) return setAttempt((count) => count + 1);
    setBusy(true);
    try {
      const sent = await members.invite(emails, role);
      onSent(sent.invitations);
    } catch (failure) {
      if (failure instanceof ApiError && failure.code === "already_member") {
        const members = new Set(memberEmails.map((email) => email.toLowerCase()));
        const taken = emails.find((email) => members.has(email.toLowerCase()));
        setError(`${taken ?? "One of these people"} is already in the workspace. Take them off the list; nothing was sent.`);
        setAttempt((count) => count + 1);
      } else if (serverFieldErrors(failure).email) {
        setError(serverFieldErrors(failure).email ?? null);
        setAttempt((count) => count + 1);
      } else if (failure instanceof ApiError && failure.status === 422) {
        // The server keeps list positions in `loc`, so a bad address arrives without a field name.
        setError("One of these addresses or the role is not valid. Check the list and try again.");
        setAttempt((count) => count + 1);
      } else setProblem(memberFailureText(failure));
    } finally {
      setBusy(false);
    }
  }

  const count = emails.length;
  return (
    <Dialog title="Invite people" description="They get an email with a link valid for 7 days." onClose={onClose} busy={busy}>
      <form ref={form} className="stack-16" onSubmit={(event) => void submit(event)} noValidate>
        <TextField
          id="invite-emails"
          label="Email addresses"
          autoComplete="off"
          value={text}
          onChange={(event) => setText(event.target.value)}
          hint="Separate several with commas."
          error={error}
          required
        />
        <div className="field">
          <label htmlFor="invite-role">Role</label>
          <select
            id="invite-role"
            className="input"
            value={role}
            aria-describedby="invite-role-hint"
            onChange={(event) => setRole(event.target.value as GrantableRole)}
          >
            {[...GRANTABLE_ROLES].reverse().map((option) => (
              <option key={option} value={option}>
                {ROLE_LABEL[option]}
                {option === "viewer" ? " (default)" : ""}
              </option>
            ))}
          </select>
          <span id="invite-role-hint" className="hint">
            {ROLE_ABILITY[role]}
          </span>
        </div>
        {problem ? <Alert kind="bad">{problem}</Alert> : null}
        <DialogActions>
          <button type="button" className="btn" onClick={onClose} disabled={busy}>
            Cancel
          </button>
          <button type="submit" className="btn btn-primary" disabled={busy}>
            {busy ? "Sending…" : count > 1 ? `Send ${count} invitations` : "Send invitation"}
          </button>
        </DialogActions>
      </form>
    </Dialog>
  );
}

/** What changing to `to` means for the person, in a sentence. */
function changeEffect(from: Role, to: Role): string {
  if (to === "viewer") return "They can still see the dashboard but can no longer record runs. Their API tokens stop working for recording.";
  if (to === "developer") {
    return from === "viewer"
      ? "They can see the dashboard and will be able to record runs."
      : "They can still record runs but can no longer invite people or change roles.";
  }
  return "They will be able to invite people, change roles and remove members.";
}

export function ChangeRoleDialog({
  person,
  to,
  you,
  onClose,
  onDone,
  onRefused,
}: {
  person: Member;
  to: GrantableRole;
  /** The person is the one signed in. */
  you: boolean;
  onClose: () => void;
  onDone: () => void;
  onRefused: Refused;
}) {
  const [problem, setProblem] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const name = you ? "yourself" : personName(person);
  async function confirm() {
    setProblem(null);
    setBusy(true);
    try {
      await members.changeRole(person.user_id, to);
      onDone();
    } catch (failure) {
      if (isRefusal(failure)) onRefused(refusalText(failure));
      else setProblem(memberFailureText(failure));
    } finally {
      setBusy(false);
    }
  }
  return (
    <Dialog
      kind="alertdialog"
      title={`Change ${name} from ${ROLE_LABEL[person.role]} to ${ROLE_LABEL[to]}?`}
      description={you ? "You will have the new role on your next request, and may lose access to this page." : changeEffect(person.role, to)}
      onClose={onClose}
      busy={busy}
    >
      <Note kind="warn">The change takes effect on their next request and is written to the audit log with your name.</Note>
      {problem ? <Alert kind="bad">{problem}</Alert> : null}
      <DialogActions>
        <button type="button" className="btn" data-autofocus onClick={onClose} disabled={busy}>
          Cancel
        </button>
        <button type="button" className="btn btn-primary" onClick={() => void confirm()} disabled={busy}>
          {busy ? "Changing…" : `Change to ${ROLE_LABEL[to]}`}
        </button>
      </DialogActions>
    </Dialog>
  );
}

/** A change the server refused, with its reason. Nothing was changed. */
export function RefusedDialog({ reason, onClose }: { reason: string; onClose: () => void }) {
  return (
    <Dialog kind="alertdialog" title="That change is not allowed" description="Nothing was changed." onClose={onClose}>
      <Note kind="bad">{reason}</Note>
      <DialogActions>
        <button type="button" className="btn btn-primary" data-autofocus onClick={onClose}>
          OK
        </button>
      </DialogActions>
    </Dialog>
  );
}

export function RemoveDialog({
  person,
  onClose,
  onDone,
  onRefused,
}: {
  person: Member;
  onClose: () => void;
  onDone: () => void;
  onRefused: Refused;
}) {
  const [typed, setTyped] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const name = personName(person);
  const matches = typed.trim().toLowerCase() === person.email.toLowerCase();
  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!matches || busy) return; // Enter in the field cannot remove anyone before the address matches
    setProblem(null);
    setBusy(true);
    try {
      await members.remove(person.user_id);
      onDone();
    } catch (failure) {
      if (isRefusal(failure)) onRefused(refusalText(failure));
      else setProblem(memberFailureText(failure));
    } finally {
      setBusy(false);
    }
  }
  return (
    <Dialog
      kind="alertdialog"
      title={`Remove ${name}?`}
      description="They lose access to this workspace immediately."
      onClose={onClose}
      busy={busy}
    >
      <form className="stack-16" onSubmit={(event) => void submit(event)} noValidate>
        <ul className="muted">
          <li>They are signed out everywhere and their API tokens stop working.</li>
          <li>Runs they recorded stay in the history, still shown under their name.</li>
          <li>They can be invited again later; the removal stays in the audit log.</li>
        </ul>
        <TextField
          id="remove-email"
          label={`Type their email to confirm: ${person.email}`}
          autoComplete="off"
          spellCheck={false}
          value={typed}
          onChange={(event) => setTyped(event.target.value)}
        />
        {problem ? <Alert kind="bad">{problem}</Alert> : null}
        <DialogActions>
          <button type="button" className="btn" data-autofocus onClick={onClose} disabled={busy}>
            Cancel
          </button>
          <button type="submit" className="btn btn-danger" disabled={!matches || busy}>
            {busy ? "Removing…" : `Remove ${name}`}
          </button>
        </DialogActions>
      </form>
    </Dialog>
  );
}

export function RevokeDialog({
  invitation,
  onClose,
  onDone,
  onRefused,
}: {
  invitation: Invitation;
  onClose: () => void;
  onDone: () => void;
  onRefused: Refused;
}) {
  const [problem, setProblem] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  async function confirm() {
    setProblem(null);
    setBusy(true);
    try {
      await members.revoke(invitation.id);
      onDone();
    } catch (failure) {
      if (isRefusal(failure)) onRefused(refusalText(failure));
      else setProblem(memberFailureText(failure));
    } finally {
      setBusy(false);
    }
  }
  return (
    <Dialog
      kind="alertdialog"
      title={`Revoke the invitation to ${invitation.email}?`}
      description="The link in the email stops working. You can invite them again."
      onClose={onClose}
      busy={busy}
    >
      {problem ? <Alert kind="bad">{problem}</Alert> : null}
      <DialogActions>
        <button type="button" className="btn" data-autofocus onClick={onClose} disabled={busy}>
          Cancel
        </button>
        <button type="button" className="btn btn-danger" onClick={() => void confirm()} disabled={busy}>
          {busy ? "Revoking…" : "Revoke invitation"}
        </button>
      </DialogActions>
    </Dialog>
  );
}

export function TransferDialog({
  admins,
  onClose,
  onDone,
  onRefused,
}: {
  /** The members who are Admins: the only people ownership can go to. */
  admins: Member[];
  onClose: () => void;
  onDone: (to: Member) => void;
  onRefused: Refused;
}) {
  const [chosen, setChosen] = useState(admins[0]?.user_id ?? 0);
  const [password, setPassword] = useState("");
  const [passwordError, setPasswordError] = useState<string | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [busy, setBusy] = useState(false);
  const form = useRef<HTMLFormElement>(null);
  useFocusFirstError(form, attempt);
  const [lost, setLost] = useState(false);
  // The list refetches while the dialog is open. A chosen Admin who is gone is never replaced by
  // someone else: the choice and the typed password are cleared and the Owner picks again.
  const target = admins.find((admin) => admin.user_id === chosen);
  if (!target && chosen !== 0) {
    setChosen(0);
    setPassword("");
    setLost(true);
  }

  if (admins.length === 0) {
    return (
      <Dialog kind="alertdialog" title="Transfer ownership" onClose={onClose}>
        <Note kind="warn">
          There is no Admin to hand the workspace to. Make someone an Admin first (change their role in the list), then come back.
        </Note>
        <DialogActions>
          <button type="button" className="btn btn-primary" data-autofocus onClick={onClose}>
            OK
          </button>
        </DialogActions>
      </Dialog>
    );
  }

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!target || busy) return;
    setProblem(null);
    if (!password) {
      setPasswordError("Enter your password to confirm.");
      return setAttempt((count) => count + 1);
    }
    setPasswordError(null);
    setBusy(true);
    try {
      await members.transferOwnership(target.user_id, password);
      onDone(target);
    } catch (failure) {
      if (failure instanceof ApiError && failure.code === "wrong_password") {
        setPassword("");
        setPasswordError("That password is not right. Enter your own password.");
        setAttempt((count) => count + 1);
      } else if (isRefusal(failure)) onRefused(refusalText(failure));
      else setProblem(memberFailureText(failure));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Dialog
      kind="alertdialog"
      title="Transfer ownership"
      description="The new owner takes over the workspace and its account settings. You become an Admin. Only one person can own the workspace."
      onClose={onClose}
      busy={busy}
    >
      <form ref={form} className="stack-16" onSubmit={(event) => void submit(event)} noValidate>
        <div className="field">
          <label htmlFor="transfer-to">New owner</label>
          <select
            id="transfer-to"
            className="input"
            value={target?.user_id ?? 0}
            aria-describedby="transfer-to-hint"
            onChange={(event) => {
              setChosen(Number(event.target.value));
              setLost(false);
            }}
          >
            {target ? null : (
              <option value={0} disabled>
                Choose an Admin
              </option>
            )}
            {admins.map((admin) => (
              <option key={admin.user_id} value={admin.user_id}>
                {personName(admin)} ({admin.email})
              </option>
            ))}
          </select>
          <span id="transfer-to-hint" className="hint">
            Only current Admins can be chosen. Promote someone first if needed.
          </span>
        </div>
        <TextField
          id="transfer-password"
          label="Your password"
          type="password"
          autoComplete="current-password"
          value={password}
          onChange={(event) => setPassword(event.target.value)}
          error={passwordError}
        />
        {lost ? <Note kind="warn">The Admin you chose is no longer an Admin. Pick the new owner again and re-enter your password.</Note> : null}
        {target ? <Note kind="warn">You cannot undo this yourself. {personName(target)} would have to transfer it back.</Note> : null}
        {problem ? <Alert kind="bad">{problem}</Alert> : null}
        <DialogActions>
          <button type="button" className="btn" data-autofocus onClick={onClose} disabled={busy}>
            Cancel
          </button>
          <button type="submit" className="btn btn-danger" disabled={busy || !target}>
            {busy ? "Transferring…" : "Transfer ownership"}
          </button>
        </DialogActions>
      </form>
    </Dialog>
  );
}
