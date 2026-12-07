import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { account, ApiError, members } from "../api/client";
import type { Token } from "../api/types";
import { useSession } from "../auth/session";
import { CreateTokenDialog, LeaveDialog, LegacyTokenDialog, RevokeTokenDialog } from "../components/AccountDialogs";
import { RoleBadge } from "../components/Badges";
import { Alert, TextField, useFocusFirstError } from "../components/Form";
import { personName, RefusedDialog, TransferDialog } from "../components/MemberDialogs";
import { ErrorNote, Loading } from "../components/Parts";
import { accountFailureText } from "../lib/accountText";
import { newPasswordProblem, requiredProblem } from "../lib/authForms";
import { formatWhen, timeAgo } from "../lib/format";
import { useTitle } from "../lib/useTitle";

function ProfileSection() {
  const { me } = useSession();
  if (!me) return null;
  return (
    <section className="card card-section stack-16" aria-labelledby="profile-title">
      <h2 id="profile-title">Profile</h2>
      <dl className="facts">
        <div>
          <dt>Name</dt>
          <dd>{me.user.name || "Not set"}</dd>
        </div>
        <div>
          <dt>Email</dt>
          <dd className="wrap">{me.user.email}</dd>
        </div>
        <div>
          <dt>Workspace</dt>
          <dd className="wrap">{me.workspace.name}</dd>
        </div>
        <div>
          <dt>Role</dt>
          <dd>
            <RoleBadge role={me.role} />
          </dd>
        </div>
      </dl>
    </section>
  );
}

type PasswordField = "current" | "next";

function PasswordSection() {
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [errors, setErrors] = useState<Partial<Record<PasswordField, string>>>({});
  const [problem, setProblem] = useState<string | null>(null);
  const [done, setDone] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [busy, setBusy] = useState(false);
  const form = useRef<HTMLFormElement>(null);
  useFocusFirstError(form, attempt);

  function fail(found: Partial<Record<PasswordField, string>>) {
    setErrors(found);
    setAttempt((count) => count + 1);
  }

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (busy) return;
    setProblem(null);
    setDone(false);
    const found: Partial<Record<PasswordField, string>> = {};
    const noCurrent = requiredProblem(current, "your current password");
    if (noCurrent) found.current = noCurrent;
    const weak = newPasswordProblem(next);
    if (weak) found.next = weak;
    if (Object.keys(found).length > 0) return fail(found);
    setErrors({});
    setBusy(true);
    try {
      await account.changePassword(current, next);
      setCurrent("");
      setNext("");
      setDone(true);
    } catch (failure) {
      if (failure instanceof ApiError && failure.code === "wrong_password") {
        setCurrent("");
        setNext("");
        fail({ current: "That is not your current password." });
      } else if (failure instanceof ApiError && failure.code === "validation") {
        fail({ next: newPasswordProblem(next) ?? "Use 12 to 1024 characters, without control characters." });
      } else setProblem(accountFailureText(failure));
    } finally {
      // A password that was accepted or refused is not kept; a failure that says nothing about
      // it (network, throttle, server) keeps what was typed so it can be sent again.
      setBusy(false);
    }
  }

  return (
    <section className="card card-section" aria-labelledby="password-title">
      <form ref={form} className="stack-16 form-narrow" onSubmit={(event) => void submit(event)} noValidate>
        <div className="stack-6">
          <h2 id="password-title">Change password</h2>
          <p className="muted">Your other sessions are signed out when you change it. This one stays signed in.</p>
        </div>
        <TextField
          id="current-password"
          label="Current password"
          type="password"
          autoComplete="current-password"
          value={current}
          onChange={(event) => setCurrent(event.target.value)}
          error={errors.current}
          required
        />
        <TextField
          id="new-password"
          label="New password"
          type="password"
          autoComplete="new-password"
          value={next}
          onChange={(event) => setNext(event.target.value)}
          hint="At least 12 characters. A passphrase works well."
          error={errors.next}
          required
        />
        <div role="status">{done ? <Alert kind="ok">Password changed. Your other sessions were signed out.</Alert> : null}</div>
        {problem ? <Alert kind="bad">{problem}</Alert> : null}
        <div>
          <button type="submit" className="btn btn-primary" disabled={busy}>
            {busy ? "Changing…" : "Change password"}
          </button>
        </div>
      </form>
    </section>
  );
}

function TokensSection({ onNotice }: { onNotice: (text: string | null) => void }) {
  const queryClient = useQueryClient();
  const list = useQuery({ queryKey: ["account", "tokens"], queryFn: ({ signal }) => account.tokens(signal) });
  const [dialog, setDialog] = useState<{ kind: "create" } | { kind: "revoke"; token: Token } | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const refocus = useRef(false);
  useEffect(() => {
    if (refocus.current && (!document.activeElement || document.activeElement === document.body)) {
      heading.current?.focus();
      refocus.current = false;
    }
  }, [list.data]);
  const reload = () => void queryClient.invalidateQueries({ queryKey: ["account", "tokens"] });
  const close = () => setDialog(null);

  return (
    <section className="card card-section stack-16" aria-labelledby="tokens-title">
      <div className="head-row">
        <div className="stack-6">
          <h2 id="tokens-title" ref={heading} tabIndex={-1}>
            Personal API tokens
          </h2>
          <p className="muted">
            Send runs from the CLI with <code>HERMETIC_API_TOKEN</code>. A token can only record runs, and its secret is shown once.
          </p>
        </div>
        <div className="head-actions">
          <button type="button" className="btn btn-primary" onClick={() => setDialog({ kind: "create" })}>
            Create token
          </button>
        </div>
      </div>

      {list.isPending ? <Loading what="your tokens" /> : null}
      {list.isError ? <ErrorNote error={list.error} what="your tokens" onRetry={() => void list.refetch()} /> : null}
      {list.data && list.data.tokens.length === 0 ? <p className="muted">You have no tokens. Create one to record runs from the CLI.</p> : null}
      {list.data && list.data.tokens.length > 0 ? (
        <div className="table-wrap">
          <table className="grid table-tokens" aria-label="Personal API tokens">
            <thead>
              <tr>
                <th scope="col">Name</th>
                <th scope="col">Starts with</th>
                <th scope="col">Created</th>
                <th scope="col">Last used</th>
                <th scope="col">
                  <span className="sr-only">Actions</span>
                </th>
              </tr>
            </thead>
            <tbody>
              {list.data.tokens.map((token) => (
                <tr key={token.id}>
                  <td>
                    <b className="wrap">{token.name}</b>
                  </td>
                  <td>
                    <code>{token.prefix}…</code>
                  </td>
                  <td className="muted">{formatWhen(token.created_at)}</td>
                  <td className="muted">{token.last_used_at ? timeAgo(token.last_used_at) : "Never"}</td>
                  <td>
                    <div className="cell-actions">
                      <button
                        type="button"
                        className="btn"
                        aria-label={`Revoke the token ${token.name}`}
                        onClick={() => setDialog({ kind: "revoke", token })}
                      >
                        Revoke
                      </button>
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}

      {dialog?.kind === "create" ? (
        <CreateTokenDialog
          onClose={close}
          onCreated={() => {
            onNotice(null);
            reload();
          }}
        />
      ) : null}
      {dialog?.kind === "revoke" ? (
        <RevokeTokenDialog
          token={dialog.token}
          onClose={close}
          onDone={() => {
            refocus.current = true;
            close();
            onNotice(`The token “${dialog.token.name}” was revoked. It no longer works.`);
            reload();
          }}
          onGone={() => {
            refocus.current = true;
            close();
            onNotice(`The token “${dialog.token.name}” was already gone.`);
            reload();
          }}
        />
      ) : null}
    </section>
  );
}

/** Admin and Owner: other people's tokens, to revoke one that leaked or whose holder has moved on.
 * The caller's own are left out: they are in "Personal API tokens" above, with the create button. */
function EveryoneTokensSection({ onNotice }: { onNotice: (text: string | null) => void }) {
  const queryClient = useQueryClient();
  const session = useSession();
  const list = useQuery({ queryKey: ["account", "tokens", "everyone"], queryFn: ({ signal }) => account.everyoneTokens(signal) });
  const [revoking, setRevoking] = useState<Token | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const refocus = useRef(false);
  useEffect(() => {
    if (refocus.current && (!document.activeElement || document.activeElement === document.body)) {
      heading.current?.focus();
      refocus.current = false;
    }
  }, [list.data]);
  const mine = session.me?.user.id;
  const others = (list.data?.tokens ?? []).filter((token) => token.user_id !== mine);
  const reload = () => void queryClient.invalidateQueries({ queryKey: ["account", "tokens"] });
  const finish = (text: string) => {
    refocus.current = true;
    setRevoking(null);
    onNotice(text);
    reload();
  };
  return (
    <section className="card card-section stack-16" aria-labelledby="everyone-tokens-title">
      <div className="stack-6">
        <h2 id="everyone-tokens-title" ref={heading} tabIndex={-1}>
          Everyone&apos;s tokens
        </h2>
        <p className="muted">Other people&apos;s personal tokens. Revoking one stops it at once and is written to the audit log with your name.</p>
      </div>
      {list.isPending ? <Loading what="everyone's tokens" /> : null}
      {list.isError ? <ErrorNote error={list.error} what="everyone's tokens" onRetry={() => void list.refetch()} /> : null}
      {list.data && others.length === 0 ? <p className="muted">Nobody else has a token.</p> : null}
      {others.length > 0 ? (
        <div className="table-wrap">
          <table className="grid table-everyone-tokens" aria-label="Everyone's tokens">
            <thead>
              <tr>
                <th scope="col">Person</th>
                <th scope="col">Name</th>
                <th scope="col">Starts with</th>
                <th scope="col">Created</th>
                <th scope="col">Last used</th>
                <th scope="col">
                  <span className="sr-only">Actions</span>
                </th>
              </tr>
            </thead>
            <tbody>
              {others.map((token) => (
                <tr key={token.id}>
                  <td className="wrap">{token.owner_email}</td>
                  <td>
                    <b className="wrap">{token.name}</b>
                  </td>
                  <td>
                    <code>{token.prefix}…</code>
                  </td>
                  <td className="muted">{formatWhen(token.created_at)}</td>
                  <td className="muted">{token.last_used_at ? timeAgo(token.last_used_at) : "Never"}</td>
                  <td>
                    <div className="cell-actions">
                      <button
                        type="button"
                        className="btn"
                        aria-label={`Revoke the token ${token.name} of ${token.owner_email}`}
                        onClick={() => setRevoking(token)}
                      >
                        Revoke
                      </button>
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
      {revoking ? (
        <RevokeTokenDialog
          token={revoking}
          owner={revoking.owner_email}
          onClose={() => setRevoking(null)}
          onDone={() => finish(`The token “${revoking.name}” of ${revoking.owner_email} was revoked. It no longer works.`)}
          onGone={() => finish(`The token “${revoking.name}” of ${revoking.owner_email} was already gone.`)}
        />
      ) : null}
    </section>
  );
}

/** Owner only: whether the shared HERMETIC_API_TOKEN may still record runs. */
function LegacySection({ onNotice }: { onNotice: (text: string | null) => void }) {
  const queryClient = useQueryClient();
  const setting = useQuery({ queryKey: ["account", "legacy-token"], queryFn: ({ signal }) => account.legacyToken(signal) });
  const [asking, setAsking] = useState(false);
  const data = setting.data;
  return (
    <section className="card card-section stack-16" aria-labelledby="legacy-title">
      <div className="stack-6">
        <h2 id="legacy-title">Shared API token</h2>
        <p className="muted">
          The shared <code>HERMETIC_API_TOKEN</code> is deprecated: personal tokens replace it. Runs recorded with it have no person.
        </p>
      </div>
      {setting.isPending ? <Loading what="the shared token setting" /> : null}
      {setting.isError ? <ErrorNote error={setting.error} what="the shared token setting" onRetry={() => void setting.refetch()} /> : null}
      {data && !data.configured ? <p className="muted">This server was started without a shared token, so there is nothing to turn off.</p> : null}
      {data?.configured ? (
        <div className="row-between">
          <p>
            <span className={`badge ${data.enabled ? "badge-pend" : "badge-ok"}`}>{data.enabled ? "On" : "Off"}</span>{" "}
            <span className="small muted">
              {data.enabled ? "Runs sent with it are accepted." : "Runs sent with it get a 401 and are not stored."}
            </span>
          </p>
          <button type="button" className="btn" onClick={() => setAsking(true)}>
            {data.enabled ? "Turn off…" : "Turn on…"}
          </button>
        </div>
      ) : null}
      {data && asking ? (
        <LegacyTokenDialog
          turnOn={!data.enabled}
          onClose={() => setAsking(false)}
          onDone={(next) => {
            queryClient.setQueryData(["account", "legacy-token"], next);
            setAsking(false);
            onNotice(next.enabled ? "The shared token records runs again." : "The shared token is off. Only personal tokens record runs now.");
          }}
        />
      ) : null}
    </section>
  );
}

/** Admin: a read-only notice while the shared HERMETIC_API_TOKEN still records runs (the server has
 * one and the Owner has left it on). It says nothing otherwise, and also nothing while loading or
 * when the setting cannot be read: a notice that cannot be checked is not worth an error. The
 * Owner's switch is in LegacySection. */
function LegacyNotice() {
  const setting = useQuery({ queryKey: ["account", "legacy-token"], queryFn: ({ signal }) => account.legacyToken(signal) });
  if (!setting.data?.configured || !setting.data.enabled) return null;
  return (
    <section className="card card-section stack-6" aria-labelledby="legacy-notice-title">
      <h2 id="legacy-notice-title">Shared API token in use</h2>
      <p className="muted">
        This server still accepts the shared <code>HERMETIC_API_TOKEN</code>. Runs recorded with it have no person attached. It is
        deprecated in favour of personal tokens, and only the Owner can turn it off.
      </p>
    </section>
  );
}

/** Owner only: hand the workspace to an Admin, with the dialog the Members page uses. */
function OwnershipSection({ onTransferred }: { onTransferred: (to: string) => void }) {
  const queryClient = useQueryClient();
  const session = useSession();
  const list = useQuery({ queryKey: ["members"], queryFn: ({ signal }) => members.list(signal) });
  const [dialog, setDialog] = useState<{ kind: "transfer" } | { kind: "refused"; reason: string } | null>(null);
  const admins = (list.data?.members ?? []).filter((person) => person.role === "admin");
  return (
    <section className="card card-section stack-16" aria-labelledby="ownership-title">
      <div className="stack-6">
        <h2 id="ownership-title">Ownership</h2>
        <p className="muted">
          You own this workspace. Transferring it makes an Admin the Owner and you an Admin. You cannot leave the workspace until
          you transfer ownership. Billing and account information: Not available yet.
        </p>
      </div>
      {list.isError ? (
        <ErrorNote error={list.error} what="the members" onRetry={() => void list.refetch()} />
      ) : (
        <div>
          <button type="button" className="btn" disabled={list.isPending} onClick={() => setDialog({ kind: "transfer" })}>
            Transfer ownership
          </button>
        </div>
      )}
      {dialog?.kind === "transfer" ? (
        <TransferDialog
          admins={admins}
          onClose={() => setDialog(null)}
          onRefused={(reason) => {
            setDialog({ kind: "refused", reason });
            void queryClient.invalidateQueries({ queryKey: ["members"] });
          }}
          onDone={(to) => {
            setDialog(null);
            session.refresh(); // the old Owner is an Admin now: the page follows the new role
            void queryClient.invalidateQueries({ queryKey: ["members"] });
            onTransferred(`Ownership moved to ${personName(to)}. You are now an Admin.`);
          }}
        />
      ) : null}
      {dialog?.kind === "refused" ? <RefusedDialog reason={dialog.reason} onClose={() => setDialog(null)} /> : null}
    </section>
  );
}

/** Everyone but the Owner: leave on one's own, after confirming the password. */
function LeaveSection() {
  const session = useSession();
  const [asking, setAsking] = useState(false);
  return (
    <section className="card card-section stack-16" aria-labelledby="leave-title">
      <div className="stack-6">
        <h2 id="leave-title">Leave workspace</h2>
        <p className="muted">
          You are signed out everywhere and your tokens stop working. Your past runs stay under your name, and an Admin can invite you
          again.
        </p>
      </div>
      <div>
        <button type="button" className="btn btn-danger" onClick={() => setAsking(true)}>
          Leave workspace…
        </button>
      </div>
      {asking ? (
        <LeaveDialog
          onClose={() => setAsking(false)}
          onDone={session.left} // the session guard then sends the page to sign-in, with the notice
        />
      ) : null}
    </section>
  );
}

export function AccountPage() {
  useTitle("Account");
  const session = useSession();
  const [notice, setNotice] = useState<string | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  // The Ownership section goes away when the Owner transfers: focus would fall to the page.
  const refocus = useRef(false);
  useEffect(() => {
    if (refocus.current && (!document.activeElement || document.activeElement === document.body)) {
      heading.current?.focus();
      refocus.current = false;
    }
  }, [session.role]);

  return (
    <>
      <div className="stack-6">
        <h1 ref={heading} tabIndex={-1}>
          Account
        </h1>
        <p className="muted">Your profile, password and API tokens.</p>
      </div>
      <div role="status">{notice ? <Alert kind="ok">{notice}</Alert> : null}</div>
      <ProfileSection />
      <PasswordSection />
      {session.can("developer") ? <TokensSection onNotice={setNotice} /> : null}
      {session.can("admin") ? <EveryoneTokensSection onNotice={setNotice} /> : null}
      {session.role === "owner" ? <LegacySection onNotice={setNotice} /> : null}
      {session.role === "admin" ? <LegacyNotice /> : null}
      {session.role === "owner" ? (
        <OwnershipSection
          onTransferred={(text) => {
            refocus.current = true;
            setNotice(text);
          }}
        />
      ) : null}
      {session.role && session.role !== "owner" ? <LeaveSection /> : null}
    </>
  );
}
