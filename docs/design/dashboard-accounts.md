# Dashboard accounts: design

Status: approved, not built. Requirements are in [prd-dashboard-accounts.md](../prd-dashboard-accounts.md). The v1 screens and their principles are in [dashboard-frontend.md](dashboard-frontend.md); this iteration keeps that look (the tokens in `frontend/src/styles.css`: indigo accent, light and dark, system font, 44 px targets) and adds screens, a logo and a few rules.

The design was made in Claude Design and approved before any build (private artifact: https://claude.ai/artifact/HCrmnoXkpaYC1jAFazTaaW; do not rely on the link). Its source is kept in [dashboard-accounts/](dashboard-accounts/): one `.dc.html` per board, `canvas.json` (board positions) and `hermetic.css` (the shared tokens and parts). Like the v1 sources, these files need the canvas runtime (`support.js`, not committed) to render; the approved screens may change in later phases, and the code will then be authoritative. No screenshots are committed yet.

## Principles added for accounts

1. **Absent, not greyed out.** A control a role can never use is not drawn. A control the role normally has but cannot use now (for example changing the Owner's role) is disabled, with the reason written beside it.
2. **Nothing destructive happens on one click.** Changing a role, removing a person, revoking an invitation or token, and transferring ownership each open a confirmation. Removing a person asks for their email to be typed (proposed, see the PRD); Cancel has focus on open so Enter cannot confirm.
3. **Status is a word.** Roles and states are badges with text (Owner, Admin, Developer, Viewer; Active, Invited, Expired), never colour alone.
4. **No hint about who exists.** Sign-in, reset and resend pages give the same answer for every address.
5. **Reserve, don't build.** The "Continue with SSO" slot on sign-in and the Owner-only Billing entry are drawn now (disabled, "Not available yet") so later work does not move the layout.

## Screens

| Board (source file) | What it shows |
|---|---|
| Logo (`Main.dc.html`) | The mark (a hexagon, as a sealed vessel, with a white H) and the lowercase wordmark, on light and dark, at 64, 32 and 16 px (favicon), in one colour and at header size. The hexagon is `#4f46e5` on light and `#6366f1` on dark. |
| Flows (`Flows.dc.html`) | Register, invite and accept, role change and ownership transfer, sign-in (with SSO later), a Developer recording a run. |
| Register (`Register.dc.html`) | Email, password and workspace name; the "check your email" state. |
| Verify email (`Verify.dc.html`) | Link valid, link expired or used, new link sent (with a resend countdown). |
| Sign in (`SignIn.dc.html`) | Sign in; wrong credentials, unverified and locked states; password reset; the disabled SSO slot. |
| Accept invitation (`Invite.dc.html`) | Workspace and role shown, email fixed, name and password only; expired, cancelled and already-used states. |
| Members (`Members.dc.html`) | People with role, status and last activity; an open role menu; pending invitations with Resend and Revoke. |
| Dialogs (`Dialogs.dc.html`) | Invite, change role, transfer ownership, a refused change, remove a person (typed email), revoke an invitation. |
| Audit log (`Audit.dc.html`) | Filters by person, action and date; the event table; CSV and JSON export. |
| Account (`Account.dc.html`) | Profile, password, personal API tokens (shown once), the Owner-only Billing placeholder, transfer ownership. |
| Roles (`Roles.dc.html`) | The capability matrix, and the header each role sees. |

Navigation: Services for everyone; Members and Audit log for Admins and Owners; the account menu (name, workspace, role badge) opens Account. A Developer sees Services and Account only (to be confirmed, see the PRD).

## Logo

A hexagon holds a white H: the sealed vessel is the "hermetic" idea (a test runs against the service and nothing leaks in or out), and the bar of the H is the seal. It is drawn as inline SVG so one source serves the app header, the favicon and the README. Wordmark: `hermetic`, lowercase, bold, slightly tight tracking, in the text colour.

## Accessibility

Every control is a real `button`, `a` or `input` with a visible `label`; icon-only controls carry an `aria-label`; dialogs use `role="dialog"` or `alertdialog` and return focus to the control that opened them; targets are at least 44 px; per-row table actions too; text meets 4.5:1 in both themes.

## Where the boards differ from the PRD

The PRD wins where they differ; the board sources are not edited for these:

- The Owner role is granted only by transfer, and there is no "last Admin" rule: the board copy about a last Admin (Dialogs, Roles, Members, Flows) applies to the Owner instead ("The Owner cannot be changed or removed; transfer ownership first").
- "Create an account" on the sign-in page appears only while the install has no accounts, and the first registration also asks for a setup code.
- Sign-in throttling is per (account, source IP) and gives the same reply for unknown addresses; the "Too many attempts" board shows that reply.
- The Audit board shows source IPs and emails; failed sign-ins for unknown addresses store the IP only, and the PRD lists what is kept and for how long.
- With no mailer, links are refused unless the log-printing flag is on.

## Later changes

Improvements to these screens are expected in later phases. When a screen ships, its code in `frontend/src` becomes the reference and this document is updated to say what changed.

### Shipped in Phase 3a (signed-out screens and the shell)

The logo, the role-aware header, and the Register, Verify email, Sign in and Reset password screens are in `frontend/src` and are now the reference for them. Where they differ from the boards:

- Routes are `/register`, `/verify-email`, `/sign-in` and `/reset-password`. The emailed links carry their token after `#token=` (the server writes them so); the page reads it once and removes it from the address bar. `/reset-password` without a token asks for a link, with one it chooses the new password.
- Verification does not sign anyone in, so the "You are all set" screen offers "Continue to sign in" (the board said "Continue to the dashboard"), and says only that the address is confirmed: the server's reply names no workspace.
- The throttled sign-in message shows the time from the server's `Retry-After`, not a fixed "15 minutes after 5 attempts", and is the same for every address.
- Setup mode adds a banner to the dashboard ("Anyone can see and record until the Owner registers", with a Register link); Register also asks for the setup code and is disabled, with the reason beside it, when the server cannot send mail.
- The header draws only the links a role may use. Audit log and the Account entry arrive with their screens (Members is in Phase 3b); the one place that lists header links is `frontend/src/lib/nav.ts`.

### Shipped in Phase 3b (accept invitation, Members and its dialogs)

`frontend/src` is now the reference for these screens. Where they differ from the boards:

- Routes: `/accept-invitation` (signed out; the emailed link carries `#token=`, read once, kept in memory, removed from the address bar) and `/members` (Admin and Owner; anyone else meets the 403 page, and the header draws no Members link for them).
- Accepting an invitation signs the person in, as the server does (it opens a session), and opens the dashboard; there is no detour through sign-in. The server answers one 400 for an unknown, expired, cancelled and used link, so the page has one "This invitation cannot be used" state that lists the three causes, not three screens. The preview has no inviter name, so the board's "Priya Nair invited you to" reads "You have been invited to".
- Members shows Active people in one table and the pending invitations in another (Invited, or Expired once past 7 days), each with Resend and Revoke. The Owner's role is a disabled control with the reason beside it, for the Owner and for an Admin; the Owner row and your own row have no Remove. "Transfer ownership" is a button on this page, drawn only for the Owner (the Account screen will reuse the same dialog).
- The role menu offers Admin, Developer and Viewer to both an Admin and the Owner; Owner is never offered, and the invite dialog offers the same three (Viewer by default).
- Dialogs are real modal dialogs (`role="dialog"` for the invite form, `alertdialog` for the rest). Cancel has focus on open for every confirmation, Escape closes, Tab stays inside, focus returns to the opener (or to the page heading when the opener is gone, as after a removal). A change the server refuses (the Owner rules, a person already gone, a role that no longer allows it) closes the confirmation and opens "That change is not allowed" with the reason in our own words; a throttle or a lost connection stays inside the confirmation so it can be retried.
- A role change that affects the signed-in person, and a transfer of ownership, re-read the session, so the header, the page guards and the Transfer button follow at once.

### Shipped in Phase 3c (Account, Audit log, the shared token setting)

`frontend/src` is now the reference for these screens. Where they differ from the boards:

- Routes: `/account` (every signed-in role; in setup mode nobody has a role, so the 403 page answers) and `/audit` (Admin and Owner, a header link from `lib/nav.ts`). Account is not a header link: it is the entry in the account menu (`ACCOUNT_ITEM` in `lib/nav.ts`).
- Account shows the profile, the password form and, only for a Developer and above, the personal API tokens; the Owner also gets two sections the boards put elsewhere or not at all: the shared-token switch and Ownership (the Members page's Transfer dialog, reused, plus the reserved "Billing and account information: Not available yet" line). A section a role can never use is not drawn; the token calls are never made for a Viewer.
- Changing the password shows the 12-character rule before asking the server, answers a wrong current password on that field, empties both fields only when the change succeeds or the current password is wrong (a validation, network, throttle or server failure keeps them so the form can be sent again), and says the other sessions were signed out (this one stays).
- A new token's secret is shown once, in the same dialog that took its name, with a copy button and "You will not see this again". It lives only in that dialog's state: never in the address, storage or the query cache, and it is gone when the dialog closes. Escape does not close it (the dialog counts as busy), so an unsaved secret is not dropped by accident; "I have saved the token" ends it. The list shows the prefix, the created time and the last use ("Never" until used). Revoking asks first with Cancel focused. "Personal API tokens" lists only your own; an Admin or the Owner also gets "Everyone's tokens" (see "Shipped in the dashboard-gaps change").
- The Audit log shows when, person, action, target, details (the event's small facts as `key: value`), and source IP. Filters are person, action (free text, with the known actions suggested; the server takes lower-case letters, digits, dots and underscores), and a first and last day in the viewer's time zone. The person list is the current members; a former member is reached from a row (see "Shipped in the dashboard-gaps change"). The table pages with "Load older events" (50 at a time, by the API's `next_before`), not numbered pages. Export CSV and Export JSON fetch the export route from the page (the server refuses a browser request from another origin) and save the reply as `hermetic-audit.csv` or `.json`: the export covers everything matching the applied filters, not just the pages loaded, and is itself an audit event.
- The shared token (the legacy `HERMETIC_API_TOKEN`) is an Owner-only section on Account: On or Off with a confirmation that says what changes in each direction (off: the jobs still using it get a 401 and their runs are not stored; on: runs recorded with it have no person). With no shared token configured on the server the section says so and offers no switch. An Admin gets a read-only notice instead (see "Shipped in the dashboard-gaps change").
- The Playwright flow `frontend/e2e/team.spec.ts` (register, verify, sign in, invite, accept, create a token, see the events in the audit log) reads the setup code and the emailed links from the backend's log, so it needs a stack started with `HERMETIC_LOG_MAIL_LINKS=true` and `HERMETIC_PUBLIC_URL`, and `E2E_COMPOSE_FILE` to read that log; CI sets all three on its throwaway stack. It changes the install for good, so the config runs one worker in file-name order and the smoke test comes first.

### Shipped: leaving the workspace

`POST /api/members/leave` (any signed-in member, with their current password) removes the caller the way an Admin's removal would and writes `member.left`; the Owner is refused with `owner_protected` and must transfer ownership first. `DELETE /api/members/{id}` still refuses removing yourself. Account has a "Leave workspace" section for every role but the Owner (whose Ownership section says they cannot leave until they transfer ownership). Its confirmation dialog follows the others (Cancel has focus), takes the password, and on success the person lands on Sign in with a "You left the workspace" notice.


### Shipped in the dashboard-gaps change

- **Audit log, "Only this person".** Each row that has a person (`actor_user_id` not null) has an "Only this person" button in its person cell (a row with no person, such as the shared token, has none). It sets and applies the person filter at once, keeping the other applied filters. A person who is no longer a member is not in the picker, so the filter shows as a read-only chip beside it ("Only <name or address>", taken from the row) with a Remove button; a current member just selects in the picker. The filter rides on paging ("Load older events") and on Export CSV/JSON. Picking someone in the list, Remove and Clear all drop the chip. A person picked from the list who is removed while the page is open stays selected in the picker (not "Anyone") as a disabled option under the name or address they were picked with, and the chip appears, until another pick, Remove or Clear.
- **Account, "Everyone's tokens" (Admin and Owner only; absent for a Developer or Viewer, who never trigger the call).** One table from `GET /api/tokens?everyone=true`: person (email), name, prefix, created, last used and a Revoke button per row that opens the same confirmation as your own tokens (Cancel focused), now saying whose token it is and that a job of theirs gets a 401. The caller's own tokens are filtered out of this list (matched by user id) because "Personal API tokens" above already has them, with Create; so the two lists never show one token twice. Empty is "Nobody else has a token.". The server lets an Admin revoke anyone's token (`test_an_admin_and_the_owner_revoke_anyones_token`) and writes `token.revoked` with the owner; the UI adds no audit event of its own. A revoke refresh invalidates both token lists.
- **Account, shared token notice (Admin only).** `GET /api/settings/legacy-token` is readable by an Admin. While it says `configured` and `enabled` (the server has the shared token and the Owner left it on), the Admin sees "Shared API token in use": runs recorded with it have no person, it is deprecated in favour of personal tokens, and only the Owner can turn it off. No switch, no write. Nothing is drawn when it is not configured, is turned off, is still loading or cannot be read. `deprecated` is a constant true in the API and `accepted` is `configured and enabled`, so the notice reads those two fields. The Owner keeps the Shared API token section and gets no notice. Developers and Viewers do not call the route.
- **Touch targets and the picker.** The per-row buttons in Members, "Personal API tokens" and "Everyone's tokens" are 44 px like every other button (the 36 px `btn-sm` is gone). The audit Person picker keeps a disabled selected option for any chosen person who is not a member, so it never reads "Anyone" while the filter holds someone.
