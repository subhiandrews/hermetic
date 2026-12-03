# Dashboard frontend: design

Status: shipped (PR #117). The code in `frontend/src` is authoritative; this document records why the dashboard looks and behaves as it does. Product requirements are in [prd-dashboard.md](../prd-dashboard.md), the API in [api/README.md](../api/README.md), installation in [dashboard.md](../dashboard.md).

The visual design was made in Claude Design and approved before the build (private artifact: https://claude.ai/artifact/VFoH1PAEXebRvuRfaX1ZrB; do not rely on the link). Its source is kept in [dashboard-frontend/](dashboard-frontend/): `Main.dc.html`, `History.dc.html`, `Run.dc.html`, `Test.dc.html` and `canvas.json`. These `.dc.html` files are **historical design source**: they use sample data and are not kept in step with the code. Where they differ from the app, the code wins (see "Mockup versus shipped").

## Goals and principles

1. **Fewest clicks to a failure.** From the home screen a failing test is three clicks away: service, run (it opens on its failures), test. Every row is a link and the whole row is the target.
2. **Attractive and simple.** One accent colour, status colours only for status, generous spacing, no chart library. A trend is a row of small bars.
3. **Nothing from another origin.** No CDN, web font, analytics or remote image. The page works on a machine with no internet.
4. **Text only.** Everything that came from a test run (names, messages, request and response bodies, logs) is shown as text, never as markup.
5. **Copy is a first-class action.** The next thing a developer does with a failure is reproduce it, so curl commands are one click from every level.

## Information architecture

```
/                                                   Services (home)
/services/:service                                  History: one service's runs
/services/:service/runs/:runId                      Run, with ?tab=failed|skipped|passed|all
/services/:service/runs/:runId/test?id=<test id>    Test
```

Every address is a real URL, so a link to a failure can be pasted into a ticket. The test id is a query parameter because it contains `::` and may contain `/`. Breadcrumbs (Services / service / run / test) go back up; the Test page also has a "Back to all failures in this run" link (or "Back to this run" for a test that did not fail).

**The 3-click path.** Services: click a failing service. History: click the run, or the "Open failures in latest run" tile. Run: it opens on the Failed tab when the run has failures; click a test. Test: the message, the curl and the exchange. The service row says "Failing" before the first click.

**Why tabs, not a new page, for Failed / Skipped / Passed / All.** They are views of one run: the title, the counts and the Copy action are shared, switching needs no navigation, and the selection lives in the address (`?tab=`), so reload, back and paste all work. A page per list would add a click and lose the run's context. Switching tabs replaces the history entry, so it does not fill the back stack.

## Screens

Screenshots are of the shipped app at 1280 px, in `dashboard-frontend/screens/` (light and dark of each).

### 1. Services (home)

![Services, light](dashboard-frontend/screens/light-1-services.png)

- **Purpose:** which services are healthy, at a glance.
- **Content:** a table with name, version, the latest run's state pill ("Failing" or "Passing") and its age, a results bar with passed / failed / skipped counts, and a trend of the service's last 20 runs (tall red failed, medium green passed, short amber only skipped; oldest on the left, explained by a line below the table). A segmented filter (All / Failing / Passing, with counts) and a search box filter in the browser.
- **States:** loading ("Loading services..."); error (a card, "Could not load the services.", with Try again); empty ("No runs have been recorded yet." with the commands that fill it); a filter with no match ("No service matches.").
- **Interactions:** the whole row opens the service. One request (`GET /api/services`) draws every row and trend.

### 2. Service history

![History, light](dashboard-frontend/screens/light-2-history.png)

- **Purpose:** is the service getting better or worse, and which run to open.
- **Content:** breadcrumb, name, version chip and state pill; three tiles (latest pass rate, passing runs among those listed, open failures in the latest run); a table of runs with time, run id, version, status, passed, failed, errors, skipped and an action ("View failures" or "View results").
- **States:** loading; error with retry; "This service has no runs."; a 404 reads "this service was not found" with no retry button, since asking again will not help.
- **Interactions:** the failures tile goes to the latest run's Failed tab (to All when nothing failed). The API caps the list at the newest 200 runs, and the tiles say they cover "the runs listed".

### 3. Run

![Run, failed tab, light](dashboard-frontend/screens/light-3-run-failed.png)
![Run, all results, light](dashboard-frontend/screens/light-3b-run-all.png)

- **Purpose:** what failed, grouped by why, with the means to reproduce it.
- **Content:** title with state pill; tabs Failed, Skipped, Passed and All results, each with its count (from one request); on Failed, failures grouped by cause with a plain-words title and description (security findings first, then the largest group, failures with no known cause last); each row has a status dot, the test id, the operation id and the first line of the message, a cause tag and the test's duration. All results shows Failed, Skipped and Passed sections.
- **States:** loading per list; error with retry; "No failures in this run."; "This run recorded no results."; results load 100 at a time with "Showing N of M" and Load more. Cause groups count only the pages loaded so far and say "so far" while more remain.
- **Copy actions:** "Copy N failed curls" at the right of the tab row (Failed and All tabs, only when something failed) copies every failed test's curl; "Copy curls" at the right of each cause group copies that cause's. The button reads "Copied N curls", "Copy failed" or "Nothing to copy" for two seconds. When the server cut the list (more than 500 commands) it reads "Copied the first N of M curls".

### 4. Test

![Test, light](dashboard-frontend/screens/light-4-test.png)

- **Purpose:** everything needed to understand and reproduce one failure.
- **Content:** test id, status and cause tag; "What went wrong" (the cause in words and the message, in red for failures); "Reproduce with curl" with a Copy button at its right; warnings; the request and response of each exchange; service log excerpts, with the lines carrying the test's trace id marked; a Details panel (operation, cause, status code, duration, start, trace id, link to the run).
- **States:** loading; error with retry; "This test sent no request."; a log source that could not be read says so. On narrow screens the Details panel wraps below the main column.
- **Interactions:** code blocks scroll and are keyboard focusable (labelled regions).

Dark theme, same screens: `dashboard-frontend/screens/dark-*.png`.

## Design tokens

Defined as CSS custom properties in `frontend/src/styles.css`. Light is the default, dark follows the system, and either can be forced with the toggle in the top bar (stored in `localStorage` as `hermetic-theme`; if storage refuses, the choice still applies to the page).

| Token | Light | Dark | Use |
|---|---|---|---|
| `--bg` | `#f7f8fa` | `#0c111d` | page |
| `--surface` / `--surface-2` | `#ffffff` / `#f9fafb` | `#161b26` / `#1b2130` | cards, hover |
| `--border` / `--border-strong` | `#e4e7ec` / `#d0d5dd` | `#2b3345` / `#3a4459` | lines |
| `--text` / `--text-2` | `#101828` / `#344054` | `#f2f4f7` / `#d0d5dd` | text |
| `--muted` / `--muted-2` | `#667085` / `#475467` | `#98a2b3` / `#b0b8c8` | secondary text |
| `--primary` | `#4f46e5` | `#6366f1` | active tab, brand |
| `--primary-text` | `#3730a3` | `#a5b4fc` | links |
| `--pass-fg` / `--pass-bar` | `#067647` / `#12b76a` | `#6ce9a6` / `#17b26a` | passed |
| `--fail-fg` / `--fail-bar` | `#b42318` / `#b42318` | `#fda29b` / `#f04438` | failed, errors |
| `--skip-fg` / `--skip-bar` | `#b54708` / `#f79009` | `#fec84b` / `#f79009` | skipped |
| `--code-bg` / `--code-fg` | `#101828` / `#e4e7ec` | `#0a0e17` / `#e4e7ec` | code blocks |

Status colours come with a tinted background and border (`--pass-bg`, `--fail-bg`, `--skip-bg` and their borders) for pills and callouts. Status is never colour alone: pills and dots carry words or icons, and the trend has an `aria-label` ("Last 20 runs: 18 passed, 2 failed") and a legend line.

- **Type:** the system font stack (`system-ui, -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif`) and `ui-monospace, SFMono-Regular, Menlo, Consolas, monospace` for ids, code and messages. Body 15 px with 1.5 line height; h1 28 px (24 px under 640 px); test title 22 px; h2 15 to 16 px; small text 13 px; table headers 12 px uppercase; tile values 32 px bold. Numbers use tabular figures.
- **Spacing and shape:** the page is at most 1200 px wide with 32 px side padding (16 px under 640 px) and 24 px between blocks; cards have a 14 px radius, controls 10 px, pills fully round; inner gaps of 6, 8, 10, 12, 16 and 20 px. Controls are at least 44 px high.

## Accessibility

- A skip link to the content; one `h1` per page; the page title follows the screen; breadcrumbs are a `nav` with `aria-current`.
- Tables use `th scope`. A row's link covers the whole row, and the row shows a focus outline when its link has focus.
- Filters and tabs are button groups with `aria-pressed`; loading uses `role="status"` and errors `role="alert"`.
- A visible `:focus-visible` outline (2 px); 44 px touch targets; `prefers-reduced-motion` turns animation off; `color-scheme` is set so form controls match the theme.
- Not done: a formal contrast measurement and a screen-reader pass.

## Security constraints

- **Text only.** React renders every value as text. The source uses no `dangerouslySetInnerHTML`, `innerHTML`, `srcDoc`, `eval` or `Function()`; `frontend/src/test/safety.test.ts` scans it for these and fails when one appears. Error notes never quote the server's reply.
- **CSP.** The API and the nginx that serves the UI send `default-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'`, plus `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer` and `X-Frame-Options: DENY`. The app needs nothing more: no inline script, no remote asset.
- **System font**, so no font file is fetched; the built bundle is the only script.
- **Same-origin API.** nginx proxies `/api/` and `/healthz`, so the browser makes no cross-origin request and the API needs no CORS.
- **Clipboard.** Over plain http on a host other than localhost `navigator.clipboard` is missing; the copy button then falls back to a hidden textarea and `execCommand`.

## Mockup versus shipped

| Mockup | Shipped | Why |
|---|---|---|
| Inter font | System font stack | Inter needs a font file or a CDN; the system font keeps "nothing from another origin" and works offline. |
| Dark theme | Tuned by the builder (lighter muted text, borders and status colours, a darker code block) | The mockup's muted text and borders were too faint on the dark surfaces. |
| Outages and suite changes (added, modified, dropped) on a run | Not drawn | The run list does not carry them; the data is in `GET .../runs/{run_id}` and in the reports. See Known limits in `docs/architecture.md`. |
| A duration column on History and in the Run header | No run duration | `RunSummary` has no duration. Per-test duration is shown. |
| Cause groups over the whole run | Groups over the pages loaded so far, marked "so far" | Results are paged (100 at a time) to keep large runs fast. |
| Sample data only | Real data, with loading, empty and error states | The mockups drew the full case. |

The four screens, the flow, the tabs on the Run, the copy actions, the trend bars and the tile row follow the mockups.

## Open design questions

1. **Run duration.** Add it to the run summary and show it on History and Run?
2. **Outages and suite changes.** Draw them on the Run page: a strip above the tabs, or their own tab?
3. **Cause groups over the whole run.** Needs a server-side count per cause; until then groups reflect the pages loaded.
4. **Many services.** The home screen filters in the browser over an unpaginated list; at hundreds of services it needs server-side search and paging.
5. **Roles.** When sign-in lands, how do the top bar, a user menu and admin screens fit without crowding the four-screen flow?
6. **Tickets and the improvement agent.** Where does "create a ticket from this failure" sit on the Test page without competing with Copy?
7. **Verification.** There is no visual-regression check and no contrast audit yet.
