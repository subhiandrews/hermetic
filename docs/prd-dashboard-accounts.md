# PRD: Dashboard accounts, roles and audit trail

Status: approved design, not built. Design: [design/dashboard-accounts.md](design/dashboard-accounts.md). Builds on [prd-dashboard.md](prd-dashboard.md) (v1, delivered), whose non-goals include "sign-in, users and roles"; the older role sketch there is superseded by this document. The code and `docs/architecture.md` are authoritative once a phase ships; this document records what was decided and why.

## Problem

Today the dashboard has no accounts. Anyone who can reach the server can read every run, and anyone with the one shared `HERMETIC_API_TOKEN` can write. Run history holds request and response bodies, headers and log excerpts (secrets are masked at capture, with known gaps), so an open read API cannot be shared beyond one trusted team. A shared token also cannot say who recorded a run. The dashboard will not stay open source and may later become multi-tenant; both need accounts and roles first.

## Goals

1. Gate all access to the dashboard behind an account, with four roles: Owner, Admin, Developer, Viewer.
2. Registration with email and email verification; the registrant becomes the Owner; ownership is transferable.
3. Owners and Admins invite people with a role (default Viewer); the invitee sets only their name and a password.
4. Every state change and every recorded run leaves an audit event; the audit trail can be exported.
5. Keep the design ready for single sign-on (Okta and others) and for multi-tenancy, without building either now.

## Non-goals (this iteration)

- Multi-tenancy (several workspaces on one install, per-tenant isolation), billing, plans, invoices. The Owner's "billing and account information" entry is reserved and shows "Not available yet".
- Single sign-on, SCIM, MFA. The sign-in page reserves a disabled "Continue with SSO" slot.
- Per-service permissions (a role applies to the whole workspace).
- Changing the CLI's behaviour beyond sending a personal token instead of the shared one.

## Roles

A person has exactly one role in a workspace.

| Can | Viewer | Developer | Admin | Owner |
|---|---|---|---|---|
| See the dashboard (services, runs, tests, coverage, canary) | yes | yes | yes | yes |
| Record a run (create personal API tokens, send runs from the CLI) | no | yes | yes | yes |
| Invite people | no | no | yes | yes |
| Change roles (including their own; never the Owner's) | no | no | yes | yes |
| Remove members, revoke invitations | no | no | yes | yes |
| See and export the audit log | no | no | yes | yes |
| Transfer ownership | no | no | no | yes |
| Billing and account information (reserved, not built) | no | no | no | yes |

Rules that always hold:

- A workspace has exactly one Owner. The Owner is whoever registered it, until they transfer it to an Admin (they become an Admin). The Owner role is granted only by that transfer: the role menu offers Admin, Developer and Viewer, never Owner.
- Nobody removes themselves through the members list. Anyone but the Owner can leave from Account, confirming their password (sessions and personal tokens end, their past runs and audit events stay, an Admin can invite them again); the Owner must transfer ownership first. The Owner cannot be demoted, removed or leave. An Admin cannot change or remove the Owner, and cannot grant Owner.
- Because one Owner always exists, the workspace always has someone who can manage it, so there is no separate "last Admin" rule; a request that breaks any rule above is refused with the reason shown.
- A control a role can never use is absent; a control the role normally has but cannot use now is disabled, with the reason beside it.

## User stories and acceptance criteria

**Register.** As the first user of an install I create the workspace.
- Self-registration is available only while the install has no accounts. After that, people join only by invitation, and the sign-in page does not offer "Create an account".
- To complete the first registration I enter a setup code, which proves I control the server: a one-time code printed to the server log at startup. The shared `HERMETIC_API_TOKEN` is not accepted, because CI jobs and developers who record runs also hold it.
- Email, password (12 or more characters) and workspace name; nothing else.
- I cannot sign in until I open the verification link (valid 24 hours, single use); opening it creates the workspace with me as Owner.
- Resending is limited to once a minute; an expired or used link offers a new one; the reply never says whether an address is registered.

**Sign in.**
- Email and password. A wrong email and a wrong password give the same message.
- Failed sign-ins are throttled per (account, source IP) with growing delays; five failures from one source pause that source for 15 minutes. Another source can still sign in, so a stranger cannot lock the Owner out by repeating failures. A per-account delay across all sources applies only to sources that have already failed on that account, counted from that source's own last attempt so other sources cannot renew it, so attackers rotating sources cannot lock the Owner out and the Owner on a new source is never held by it; guessing across many fresh sources is bounded only by the per-source limits, the 12-character password minimum and the decoy cost, and that is the accepted residual risk (on the order of a thousand guesses an hour from a routed /48). The source IP comes from `X-Forwarded-For` only when a trusted proxy set it. Throttles count an IPv6 source by its /56 network (an IPv4-mapped address as its IPv4), and the audit trail keeps the full address. The throttled reply is the same for an address that has no account, so it does not reveal who is registered.
- An unverified account is told to verify, with a resend button.
- Password reset sends a link valid 1 hour, single use; resetting ends every session.
- A session ends after 12 hours idle, after 7 days in any case, on sign out and on password change elsewhere.

**Invite.** As an Owner or Admin I invite people.
- One or more emails and a role (default Viewer); each gets a link valid 7 days, single use.
- Pending invitations are listed with Resend and Revoke; Revoke asks for confirmation.
- A person already in the workspace is not invited twice.

**Accept an invitation.** As an invitee I join.
- The page shows the workspace and the role; the email is fixed by the invitation; I enter my name and create a password only.
- The invitation counts as email verification. An expired, revoked, used or unknown link gets one reply that does not say which (so a link reveals nothing about who invited whom), and tells me to ask an admin. The page shows the workspace and role only once the link is valid.

**Members.**
- Owners and Admins see everyone with role, status (Active, Invited) and last activity.
- Changing a role confirms first and takes effect on the person's next request.
- Removing a person asks for their email to be typed to confirm (proposed, see decision 5); the button is off until it matches; Cancel has focus. They are signed out everywhere and their API tokens stop working; runs they recorded stay in the history under their name.

**Transfer ownership.** As the Owner I hand the workspace to an Admin.
- I pick an Admin and re-enter my password; I become an Admin; there is still exactly one Owner.
- It is written to the audit log; I cannot undo it myself.

**Record a run.** As a Developer (or above) I send runs from the CLI.
- I create a named personal API token in Account; it is shown once and can only record runs; I can revoke it; its last use is shown. Every use checks the owner's current role, so a token stops working when its owner is demoted to Viewer or removed.
- `HERMETIC_API_TOKEN` takes that token. A revoked token gets 401 and the run is not stored.
- Each recorded run is attributed in the audit log ("recorded run X on service Y via token Z").

**Audit trail.** As an Owner or Admin I review what happened.
- Events: account created, sign-in locked, invite sent, accepted, revoked, role changed, member removed, member left, ownership transferred, token created and revoked, run recorded, export performed.
- Filter by person, action and date; export CSV and JSON of everything matching the filters (the export is itself an event). In the CSV, any cell that starts with `=`, `+`, `-`, `@`, tab or carriage return is prefixed with a single quote, so a name chosen by a user cannot run as a spreadsheet formula.
- No user can edit or delete an entry; only the retention job removes them, after 400 days by default (configurable). They hold names, roles, ids, the email an invitation went to, and the source IP of the request; never passwords, tokens or response bodies. A failed sign-in for an address with no account stores the source IP and no email. IP addresses and emails are personal data: the retention applies to them, and removing a person does not delete their past entries (it is the audit trail).
- A run recorded with the legacy shared token has no person or token: its `run.recorded` event names the actor as "legacy shared token" and leaves `recorded_by` and `via_token` empty. There is one small event per run (no bodies); if volume becomes a problem, run events can get a shorter retention than account events.

## Security requirements

- Passwords hashed with argon2id; verification, invitation, reset and API tokens are random, stored only as hashes, compared in constant time.
- Cookie sessions (HttpOnly, Secure, SameSite=Lax) with CSRF protection on every state-changing route; session ids rotate at sign-in.
- Rate limits on sign-in, resend and reset; no user enumeration on sign-in, reset, resend or invite.
- Every API route declares the least role it needs through one shared dependency; a test fails if a route has no declaration. Reads require sign-in.
- Role checks and the Owner rules (exactly one Owner, granted only by transfer; the Owner cannot be demoted, removed or leave) are enforced on the server; the UI only mirrors them.
- Audit events are written in the same transaction as the change they record.
- The server also masks credentials in ingested run records (today only the CLI does), so one client's leak does not become the workspace's.
- Email is sent by a pluggable mailer (SMTP first). Printing links to the server log is an explicit opt-in flag, off by default, because a link is a bearer credential and anyone who can read the log could use it. With no mailer configured and the flag off, every flow that issues a link (registration, reset, invitation) is refused with a message saying how to configure SMTP.

## Single sign-on readiness

- Authentication sits behind an `AuthProvider` seam: local password now; OIDC and SAML later. Permission checks only ever see "this user has this role in this workspace".
- Roles can later be mapped from identity-provider groups (for example group `hermetic-admins` to Admin); local passwords can then be turned off per workspace.
- Users carry a stable internal id, not their email, so a changed email or an IdP subject does not break history or the audit trail.

## Data model (additive migrations, 0005 onward)

New tables only; nothing dropped, renamed or retyped. Tables: `orgs`, `users`, `memberships` (user, org, role), `invitations`, `email_tokens` (verification and reset), `sessions`, `api_tokens`, `audit_events`. Existing `services` and `runs` gain a nullable `org_id` (backfilled to the first workspace) so multi-tenancy later is additive. `runs` also gains a nullable `recorded_by` (user) and `via_token`.

## API

New routes under `/api` for registration, verification, sign-in and out, password reset, members, invitations, ownership transfer, API tokens and the audit log (list and export), each with its minimum role in `docs/api/openapi.json`. Existing read routes keep their shape and now need a session; the ingest route accepts a personal token (and the legacy shared token while it is allowed).

## Upgrading an existing install

- On upgrade with no accounts yet, the dashboard stays in an open "setup" mode with a banner asking someone to register the Owner; nothing else changes until they do. Registering needs the setup code (see Register), so a stranger who reaches the server first cannot take ownership and the run history.
- After the Owner registers, reads need sign-in. The legacy `HERMETIC_API_TOKEN` keeps working for ingest, shown to admins as deprecated, until an Owner turns it off. Existing runs are kept and attributed to the workspace, with no author.

## Phasing

1. **Make the contract explicit** (no behaviour change): move the run schema and its helpers behind a small versioned boundary, generate `frontend/src/api/types.ts` from `docs/api/openapi.json`, make `schema_version` real.
2. **RBAC backend:** migrations, auth, roles, invitations, tokens, audit, server-side masking, with permission tests over every route and role.
3. **RBAC frontend:** the screens in the approved design, with per-role tests and a Playwright flow (register, verify, invite, accept).
4. **Later, separate specs:** SSO, multi-tenancy, billing.

## Success metrics

- No route is reachable without a session after setup (a route-by-role test matrix, enforced in CI).
- A person invited as Viewer reaches the dashboard in two steps: open the link, enter name and password.
- Every recorded run and every role change has an audit event (checked in tests).
- 100% line and branch coverage and the existing frontend and Playwright gates keep passing.

## Decisions taken, and to confirm

Taken with the approved design (improvements are welcome in later phases): the four roles and their capabilities above; one Owner who can transfer; default role Viewer; audit export as CSV and JSON; billing entry reserved.

Proposed in the design and not yet confirmed; the first two are the likeliest to change:

1. Personal API tokens replace the shared token for recording runs.
2. A Developer does not see Members or the Audit log.
3. One workspace per install now, with `org_id` in the schema.
4. SMTP as the first mailer.
5. Typed-email confirmation for removing a person (a plain confirm would also work).
6. A one-time setup code (from the server log) for the first registration, and per-(account, source IP) throttling plus a per-account delay instead of a hard per-account lock.

## Risks

- The run history holds other people's API traffic; the server-side masking and the "reads need sign-in" rule are the main protection, and a leak is a security incident.
- Hosted use needs email deliverability, abuse limits and a security review that this spec does not cover.
- Until the Owner registers, an upgraded server's read API stays open (setup mode), as it is today; the setup code only stops a stranger from taking ownership. Register soon after upgrading.
- The shared token and open reads are a breaking change for existing installs; the setup mode and the deprecation window are the mitigation.
