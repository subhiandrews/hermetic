import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useId, useRef, useState, type KeyboardEvent } from "react";
import { members } from "../api/client";
import type { GrantableRole, Invitation, Member } from "../api/types";
import { useSession } from "../auth/session";
import { RoleBadge } from "../components/Badges";
import { Alert } from "../components/Form";
import {
  ChangeRoleDialog,
  InviteDialog,
  personName,
  RefusedDialog,
  RemoveDialog,
  RevokeDialog,
  TransferDialog,
} from "../components/MemberDialogs";
import { ErrorNote, Loading } from "../components/Parts";
import { plural, timeAgo, timeUntil } from "../lib/format";
import { memberFailureText, isRefusal } from "../lib/memberText";
import { GRANTABLE_ROLES, ROLE_ABILITY, ROLE_LABEL } from "../lib/roles";
import { useTitle } from "../lib/useTitle";

function initials(text: string): string {
  return (
    text
      .split(/[\s@.]+/)
      .filter(Boolean)
      .slice(0, 2)
      .map((part) => part[0])
      .join("")
      .toUpperCase() || "?"
  );
}

/** The role of one person as a button that opens a listbox of the roles it may be changed to. Owner
 * is never among them: only a transfer of ownership grants it. */
function RoleMenu({ person, label, onChoose }: { person: Member; label: string; onChoose: (role: GrantableRole) => void }) {
  const [open, setOpen] = useState(false);
  const button = useRef<HTMLButtonElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const listId = useId();

  useEffect(() => {
    if (!open) return;
    const options = list.current?.querySelectorAll<HTMLElement>('[role="option"]');
    (list.current?.querySelector<HTMLElement>('[aria-selected="true"]') ?? options?.[0])?.focus();
    const onClick = (event: MouseEvent) => {
      if (!list.current?.contains(event.target as Node) && !button.current?.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener("mousedown", onClick);
    return () => document.removeEventListener("mousedown", onClick);
  }, [open]);

  function onKey(event: KeyboardEvent) {
    if (event.key === "Escape") {
      event.stopPropagation();
      setOpen(false);
      button.current?.focus();
      return;
    }
    const options = [...(list.current?.querySelectorAll<HTMLElement>('[role="option"]') ?? [])];
    const at = options.indexOf(document.activeElement as HTMLElement);
    if (event.key === "ArrowDown") options[(at + 1) % options.length]?.focus();
    else if (event.key === "ArrowUp") options[(at - 1 + options.length) % options.length]?.focus();
    else if (event.key === "Tab") setOpen(false);
    else return;
    if (event.key !== "Tab") event.preventDefault();
  }

  function choose(role: GrantableRole) {
    setOpen(false);
    button.current?.focus(); // the confirmation returns focus here
    if (role !== person.role) onChoose(role);
  }

  return (
    <div className="role-cell">
      <button
        ref={button}
        type="button"
        className="sel"
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-controls={open ? listId : undefined}
        aria-label={`Role of ${label}: ${ROLE_LABEL[person.role]}`}
        onClick={() => setOpen(!open)}
      >
        <span>{ROLE_LABEL[person.role]}</span>
        <span aria-hidden="true">{open ? "▴" : "▾"}</span>
      </button>
      {open ? (
        <div id={listId} ref={list} className="listbox" role="listbox" aria-label={`Role for ${label}`} onKeyDown={onKey}>
          {GRANTABLE_ROLES.map((role) => (
            <button
              key={role}
              type="button"
              role="option"
              className="option"
              aria-selected={role === person.role}
              onClick={() => choose(role)}
            >
              <b>
                {ROLE_LABEL[role]}
                {role === person.role ? " ✓" : ""}
              </b>
              <span className="small muted">{ROLE_ABILITY[role]}</span>
            </button>
          ))}
          <div className="listbox-foot small muted">Owner is changed only by transferring ownership.</div>
        </div>
      ) : null}
    </div>
  );
}

type Dialogs =
  | { kind: "invite" }
  | { kind: "change"; person: Member; to: GrantableRole }
  | { kind: "remove"; person: Member }
  | { kind: "revoke"; invitation: Invitation }
  | { kind: "transfer" }
  | { kind: "refused"; reason: string };

export function MembersPage() {
  useTitle("Members");
  const session = useSession();
  const queryClient = useQueryClient();
  const list = useQuery({ queryKey: ["members"], queryFn: ({ signal }) => members.list(signal) });
  const [dialog, setDialog] = useState<Dialogs | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [resending, setResending] = useState<ReadonlySet<number>>(new Set()); // every invitation being sent again
  const heading = useRef<HTMLHeadingElement>(null);
  // After a change that removes the control that opened the dialog (a removed person's row, a revoked
  // invitation, the Owner's Transfer button), focus would fall to the page: put it on the heading.
  const refocus = useRef(false);
  useEffect(() => {
    if (refocus.current && (!document.activeElement || document.activeElement === document.body)) {
      heading.current?.focus();
      refocus.current = false;
    }
  }, [list.data, session.role]);

  const isOwner = session.role === "owner";
  const myId = session.me?.user.id;
  const reload = () => void queryClient.invalidateQueries({ queryKey: ["members"] });

  if (list.isPending) return <Loading what="members" />;
  if (list.isError) return <ErrorNote error={list.error} what="the members" onRetry={() => void list.refetch()} />;

  const people = list.data.members;
  const invitations = list.data.invitations;
  const nameOf = (userId: number) => {
    const found = people.find((person) => person.user_id === userId);
    return found ? personName(found) : "a former member";
  };
  const close = () => setDialog(null);
  const refused = (reason: string) => {
    setDialog({ kind: "refused", reason });
    reload();
  };
  const done = (text: string) => {
    setDialog(null);
    setProblem(null);
    setNotice(text);
    reload();
  };

  async function resend(invitation: Invitation) {
    setNotice(null);
    setProblem(null);
    setResending((now) => new Set(now).add(invitation.id));
    try {
      await members.resend(invitation.id);
      setNotice(`Invitation sent again to ${invitation.email}. The earlier link no longer works.`);
      reload();
    } catch (failure) {
      setProblem(memberFailureText(failure));
      if (isRefusal(failure)) reload();
    } finally {
      setResending((now) => {
        const left = new Set(now);
        left.delete(invitation.id);
        return left;
      });
    }
  }

  const admins = people.filter((person) => person.role === "admin");
  return (
    <>
      <div className="head-row">
        <div className="stack-6">
          <h1 ref={heading} tabIndex={-1}>
            Members
          </h1>
          <p className="muted">
            {people.length} {people.length === 1 ? "person" : "people"} and {plural(invitations.length, "pending invitation")} in{" "}
            {session.me?.workspace.name}.
          </p>
        </div>
        <div className="head-actions">
          {isOwner ? (
            <button type="button" className="btn" onClick={() => setDialog({ kind: "transfer" })}>
              Transfer ownership
            </button>
          ) : null}
          <button type="button" className="btn btn-primary" onClick={() => setDialog({ kind: "invite" })}>
            Invite people
          </button>
        </div>
      </div>

      <div role="status">{notice ? <Alert kind="ok">{notice}</Alert> : null}</div>
      {problem ? <Alert kind="bad">{problem}</Alert> : null}

      <div className="card table-wrap">
        <table className="grid table-members" aria-label="Members">
          <thead>
            <tr>
              <th scope="col">Person</th>
              <th scope="col">Role</th>
              <th scope="col">Status</th>
              <th scope="col">Last active</th>
              <th scope="col">
                <span className="sr-only">Actions</span>
              </th>
            </tr>
          </thead>
          <tbody>
            {people.map((person) => {
              const you = person.user_id === myId;
              const name = personName(person);
              const label = you ? `${name} (you)` : name;
              const reasonId = `owner-reason-${person.user_id}`;
              return (
                <tr key={person.user_id}>
                  <td>
                    <div className="person">
                      <span className="avatar" aria-hidden="true">
                        {initials(name)}
                      </span>
                      <div className="person-text">
                        <b className="wrap">{label}</b>
                        {person.name ? <span className="small muted wrap">{person.email}</span> : null}
                      </div>
                    </div>
                  </td>
                  <td>
                    {person.role === "owner" ? (
                      <div className="role-cell">
                        <button type="button" className="sel" disabled aria-describedby={reasonId} aria-label={`Role of ${label}: Owner`}>
                          <span>Owner</span>
                        </button>
                        <span id={reasonId} className="small muted">
                          {you
                            ? "Your role cannot be changed here. Transfer ownership first."
                            : "The Owner's role cannot be changed. Transfer ownership first."}
                        </span>
                      </div>
                    ) : (
                      <RoleMenu
                        person={person}
                        label={label}
                        onChoose={(to) => setDialog({ kind: "change", person, to })}
                      />
                    )}
                  </td>
                  <td>
                    <span className="badge badge-ok">Active</span>
                  </td>
                  <td className="muted">{person.last_active_at ? timeAgo(person.last_active_at) : "Not yet"}</td>
                  <td>
                    <div className="cell-actions">
                      {person.role === "owner" || you ? null : (
                        <button
                          type="button"
                          className="btn btn-sm"
                          aria-label={`Remove ${name}`}
                          onClick={() => setDialog({ kind: "remove", person })}
                        >
                          Remove
                        </button>
                      )}
                    </div>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>

      <section className="section-h" aria-labelledby="pending-title">
        <h2 id="pending-title">Pending invitations</h2>
        {invitations.length === 0 ? (
          <p className="muted">No pending invitations. Invite people to see them here.</p>
        ) : (
          <div className="card table-wrap">
            <table className="grid table-members" aria-label="Pending invitations">
              <thead>
                <tr>
                  <th scope="col">Email</th>
                  <th scope="col">Role</th>
                  <th scope="col">Invited by</th>
                  <th scope="col">Status</th>
                  <th scope="col">
                    <span className="sr-only">Actions</span>
                  </th>
                </tr>
              </thead>
              <tbody>
                {invitations.map((invitation) => (
                  <tr key={invitation.id}>
                    <td>
                      <b className="wrap">{invitation.email}</b>
                    </td>
                    <td>
                      <RoleBadge role={invitation.role} />
                    </td>
                    <td className="muted">{nameOf(invitation.invited_by)}</td>
                    <td>
                      <span className={`badge ${invitation.status === "expired" ? "badge-bad" : "badge-pend"}`}>
                        {invitation.status === "expired" ? "Expired" : "Invited"}
                      </span>{" "}
                      <span className="small muted">{timeUntil(invitation.expires_at)}</span>
                    </td>
                    <td>
                      <div className="cell-actions">
                        <button
                          type="button"
                          className="btn btn-sm"
                          aria-label={`Resend the invitation to ${invitation.email}`}
                          disabled={resending.has(invitation.id)}
                          onClick={() => void resend(invitation)}
                        >
                          {resending.has(invitation.id) ? "Sending…" : "Resend"}
                        </button>
                        <button
                          type="button"
                          className="btn btn-sm"
                          aria-label={`Revoke the invitation to ${invitation.email}`}
                          onClick={() => setDialog({ kind: "revoke", invitation })}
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
        )}
      </section>

      <Alert kind="info">
        Remove, Revoke and role changes always ask first; removing a person needs their email typed. There is always exactly one
        Owner, and an Admin cannot change or remove the Owner.
      </Alert>

      {dialog?.kind === "invite" ? (
        <InviteDialog
          memberEmails={people.map((person) => person.email)}
          onClose={close}
          onSent={(sent) => done(sent.length === 1 ? `Invitation sent to ${sent[0]?.email}.` : `${sent.length} invitations sent.`)}
        />
      ) : null}
      {dialog?.kind === "change" ? (
        <ChangeRoleDialog
          person={dialog.person}
          to={dialog.to}
          you={dialog.person.user_id === myId}
          onClose={close}
          onRefused={refused}
          onDone={() => {
            // A change to the signed-in person's own role changes what this page may show them.
            if (dialog.person.user_id === myId) session.refresh();
            done(`${personName(dialog.person)} is now ${ROLE_LABEL[dialog.to] === "Admin" ? "an" : "a"} ${ROLE_LABEL[dialog.to]}.`);
          }}
        />
      ) : null}
      {dialog?.kind === "remove" ? (
        <RemoveDialog
          person={dialog.person}
          onClose={close}
          onRefused={refused}
          onDone={() => {
            refocus.current = true;
            done(`${personName(dialog.person)} was removed. They are signed out everywhere.`);
          }}
        />
      ) : null}
      {dialog?.kind === "revoke" ? (
        <RevokeDialog
          invitation={dialog.invitation}
          onClose={close}
          onRefused={refused}
          onDone={() => {
            refocus.current = true;
            done(`The invitation to ${dialog.invitation.email} was revoked.`);
          }}
        />
      ) : null}
      {dialog?.kind === "transfer" ? (
        <TransferDialog
          admins={admins}
          onClose={close}
          onRefused={refused}
          onDone={(to) => {
            refocus.current = true;
            session.refresh(); // the old Owner is an Admin now: the session's role changes
            done(`Ownership moved to ${personName(to)}. You are now an Admin.`);
          }}
        />
      ) : null}
      {dialog?.kind === "refused" ? <RefusedDialog reason={dialog.reason} onClose={close} /> : null}
    </>
  );
}
