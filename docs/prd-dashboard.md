# PRD: Hermetic dashboard

Status: v1 delivered. Design: [design/dashboard-frontend.md](design/dashboard-frontend.md). API: [api/README.md](api/README.md). Install and run: [dashboard.md](dashboard.md). Next iteration (accounts, roles, audit trail): [prd-dashboard-accounts.md](prd-dashboard-accounts.md).

## Problem

`hermetic run` records every test run, but reading that history meant opening report files or using the CLI. A team that runs the suite on every build cannot see, in one place, which services are failing, whether they are getting better, and what a failure looked like, and a developer cannot reproduce a failure without hunting for the request.

## Users

- **Today:** one team, one open dashboard. Whoever can reach the server can read; whoever holds the API token can send runs.
- **Later:** accounts with roles, now specified in [prd-dashboard-accounts.md](prd-dashboard-accounts.md) (Owner, Admin, Developer, Viewer). The role sketch that stood here (owner as a service's owner, tickets) is superseded.

## Goals

1. Show which services pass or fail now, and the trend of the last 20 runs.
2. Get from the home screen to a failure's evidence in three clicks.
3. Let a developer reproduce any failure by pasting one curl command.
4. Run beside the CLI as a separately installable service on PostgreSQL, with the laptop workflow unchanged.

## Non-goals (v1)

- Sign-in, users and roles (next iteration: [prd-dashboard-accounts.md](prd-dashboard-accounts.md)).
- Starting or scheduling runs from the UI.
- Editing tests, specs or the manifest.
- Live updates (the page refetches on focus; there is no push).
- Charts beyond the trend bars.

## User stories and acceptance criteria

**Services.** As a developer I see every service's latest state.
- A row shows the version, Failing or Passing, the run's age, the pass, fail and skip counts and a trend of up to 20 runs, from one request.
- I can filter by All, Failing or Passing and search by name; the counts match the rows.
- With no history, the page says how to record a run.

**History.** As a developer I see one service's runs and open the latest failures.
- Tiles show the latest pass rate, passing runs of those listed and open failures in the latest run.
- Each run row shows time, id, version, status and the four counts and opens the run.
- The failures tile opens the latest run on its Failed tab.

**Run.** As a developer I see what failed and why.
- A run with failures opens on Failed; one without opens on All results. The tab is in the address.
- Failures are grouped by cause, security findings first; each row shows the test, operation, first message line, cause and duration.
- Results load 100 at a time and say "Showing N of M"; a run with thousands of results stays responsive.

**Test.** As a developer I see the evidence for one test.
- The message and cause in words, a curl command, every request and response, and service log lines (the lines for this test's trace marked) appear when recorded.
- Nothing from a test is rendered as markup.

**Copy curl.** As a developer I reproduce failures.
- One click copies the curl of one test, of one cause group or of every failure in the run, and the button confirms the count.
- When more than 500 commands match, the copy says it took the first N of M.
- Copy works over plain http (fallback) as well as https.

## Requirements

**Functional.** The four screens and copy actions above; light and dark themes following the system with a toggle; loading, empty and error states on every screen; a read API and a token-protected ingest (`docs/api/openapi.json`).

**Non-functional.**
- *Performance on large runs:* the run list is capped (newest 200); results are paged with a 500 maximum page; payloads (exchanges, logs) are fetched only for one test; counts come from one request; the ingest body is capped at 10 MiB.
- *Portability:* the SQL store works on SQLite and PostgreSQL through one schema; the UI and CLI depend only on the `RunStore` protocol.
- *Additive-only schema:* migrations add tables or nullable or defaulted columns; nothing is dropped, renamed or retyped in a release (enforced by a test).
- *Security:* nothing from another origin and a strict CSP; text-only rendering; constant-time token comparison; errors and logs never quote stored data; hosts checked against an allowlist; the container runs unprivileged.
- *Separately installable:* its own images (frontend on nginx, backend on the existing image) and a compose file; the CLI and laptop compose file are unchanged.
- *Accessibility:* keyboard use, visible focus, 44 px targets, status never by colour alone.

## Success metrics

- A failing test reached from the home screen in at most three clicks (checked by the Playwright smoke test).
- A run of several thousand results shows its first page without loading every result (checked in tests on page size and counts).
- Gate: 100% line and branch coverage on the backend, frontend tests, lint and types in CI, and the compose stack built and exercised in CI.
- After release: the team opens a failure from the dashboard instead of the report files (to be asked; no usage telemetry is collected).

## Scope delivered

- PR #115: the SQL run store, migrations (`hermetic db upgrade`, `hermetic db import`) and PostgreSQL support.
- PR #116: the results API over the run store (`hermetic serve`): paged results, failure curls and ingest with a bearer token.
- PR #117: the React frontend, nginx image and the dashboard compose stack.
- Install docs: `docs/dashboard.md` and the README split between the CLI and the dashboard.
- This PR: the design document, the OpenAPI spec and this PRD.

## Roadmap

1. **Authentication and user management:** specified in [prd-dashboard-accounts.md](prd-dashboard-accounts.md) (four roles, invitations, audit trail; personal tokens for ingest). Per-service permissions stay out of that iteration, and its schema leaves room for them.
2. **An agent that improves the product, and ticketing:** a failure becomes a ticket (Jira, GitHub issues) with the curl and evidence attached, and an agent can propose fixes to the tests or the service. The schema and the API must not block this: stable ids for runs, results and failure signatures (`cause_signature`), additive fields for ticket links, and room for new endpoints.
3. **Pagination of `/api/services`** with server-side search.
4. **Run duration** in the run summary and on History and Run.
5. **Draw outages and suite changes** on the Run page.
6. Known follow-ups: #118 (the copy button can fail in Safari after an async fetch), #119 (an unlisted failure cause should not blank the page) and #120 (`formatMs` can print "1m 60s" at rounding boundaries).

## Risks and open questions

- **Open read access.** Anyone who can reach the server can read results, which can include request and response bodies. Mitigation today: bind to loopback by default, a host allowlist, and a deployment behind the team's network or proxy. Roadmap item 1 closes this.
- **One writer token** is shared by every sender and has no scopes or rotation.
- **Unpaginated services** will slow the home screen at hundreds of services.
- **Cause groups cover loaded pages only,** so on a large run a group's count can understate until more is loaded.
- **Run history only grows;** there is no retention or deletion yet. What retention does a team need?
- **Contrast and screen-reader review** has not been done.
- Open: who owns tickets when roles exist (service owner, or whoever ran the suite)? Should viewers be able to copy curls that carry credentials from the recorded request?
