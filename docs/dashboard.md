# Installing the dashboard

The dashboard is a separate product from the Hermetic command line. You can run either without the other.

| | Hermetic CLI | Dashboard |
|---|---|---|
| What it does | `discover`, `generate`, `run` and the rest: writes and runs tests, records each run | Shows the recorded runs: services, history, failures and the `curl` for each |
| Where it runs | A laptop or a CI job | One server, for a team |
| Installed with | `pip install hermetic-agent`, or the `ghcr.io/subhiandrews/hermetic` image | Docker Compose with the published images (below); `pip install "hermetic-agent[dashboard]"` only for a host without Docker |
| Needs | Python 3.12+, and Docker only for the mock stack | Docker Compose; it brings its own PostgreSQL |
| Stores | Run history in `.hermetic/runs/` (JSON files) | Run history in PostgreSQL |

Neither needs the other. A machine that only runs tests never installs the dashboard, and a machine that hosts the dashboard never installs the CLI. They meet at one point: a run is recorded either to a local directory or to a dashboard (see [Connect the CLI](#connect-the-cli-to-a-dashboard)).

## What you install

Four containers, defined in `docker/docker-compose.dashboard.yml`:

| Container | Image | Job |
|---|---|---|
| `postgres` | `postgres:16-alpine` | Keeps the history in a named volume, so it survives restarts |
| `migrate` | `ghcr.io/subhiandrews/hermetic-dashboard-api` | Runs `hermetic db upgrade` once, then exits |
| `backend` | `ghcr.io/subhiandrews/hermetic-dashboard-api` | `hermetic serve`: the API, at `/api` and `/healthz` |
| `frontend` | `ghcr.io/subhiandrews/hermetic-dashboard-web` | nginx: the React app, and a proxy for `/api` and `/healthz` |

Only `frontend` publishes a port, on loopback. The compose file never mounts the Docker socket; that is what the laptop file (`docker/docker-compose.yml`) does for the mock stack, and it is a different file for a different job.

The release workflow (`.github/workflows/release.yml`) publishes the images to GitHub Container Registry when a release tag (`v*`) is pushed, tagged `1.2.3`, `1.2` and (for a release that is not a pre-release) `latest`. Set `HERMETIC_VERSION` to choose one; the default is `latest`. The API image is the CLI plus the `dashboard` extra (`docker build --target dashboard -f docker/Dockerfile .` builds it); the dashboard only runs its `serve` and `db` commands. The plain CLI image, `ghcr.io/subhiandrews/hermetic`, does not carry the server libraries.

## Install

Requires Docker with Compose v2. Pick one.

**Without cloning**, from the published images: download the compose file and make a `.env` next to it.

```bash
mkdir hermetic-dashboard && cd hermetic-dashboard
curl -fsSLO https://raw.githubusercontent.com/subhiandrews/hermetic/v0.19.1/docker/docker-compose.dashboard.yml
echo "HERMETIC_DB_PASSWORD=$(openssl rand -hex 16)" > .env     # once; letters and digits only
echo "HERMETIC_VERSION=0.19.1" >> .env                        # the release you downloaded the file at
docker compose -f docker-compose.dashboard.yml up -d --wait
```

Use the tag of a release that has published images in place of `v0.19.1`, and the same number (without the `v`) as `HERMETIC_VERSION`, so the file and the images match. Images exist only for releases made after the images began to be published. For production, pin by digest instead (`ghcr.io/subhiandrews/hermetic-dashboard-api@sha256:...`), so a pull never changes what runs.

**From a clone**, building the images yourself:

```bash
git clone https://github.com/subhiandrews/hermetic.git
cd hermetic
echo "HERMETIC_DB_PASSWORD=$(openssl rand -hex 16)" > docker/.env    # once; letters and digits only
docker compose -f docker/docker-compose.dashboard.yml up --build -d --wait
```

Open <http://localhost:8080>. It is empty until a run is recorded to it or history is imported.

The clone keeps its `.env` at `docker/.env`; the download keeps it beside the compose file. `docker/.env` is ignored by git. Keep it: the password is also stored in the database volume, so a new password in a later file does not change the one the database already has.

## Load existing history

`hermetic db import` copies a history directory of JSON runs, test and load runs both, into the database. It is safe to run again: a run that is already there is replaced, never duplicated. With the stack up, from a clone (with the downloaded file, use its path after `-f`):

```bash
docker compose -f docker/docker-compose.dashboard.yml run --rm --no-deps \
  -v "$PWD/.hermetic/runs:/runs:ro" migrate db import /runs
```

Change the left side of `-v` to the directory you are importing. Import each directory in turn.

## Connect the CLI to a dashboard

By default `hermetic run` records to `.hermetic/runs/` on the machine that ran it. To record to a dashboard instead, give `run` a token and point it at the dashboard. Once the dashboard has accounts, the token should be a **personal API token** (next section); the shared `HERMETIC_API_TOKEN` below is the older way, still accepted until the Owner turns it off.

### With a personal API token (once the dashboard has accounts)

A Developer, Admin or Owner makes a token for their own use: it can only record runs, it names who recorded each one, and it can be revoked by itself.

1. Signed in, create one on the Account page, or send `POST /api/tokens` with `{"name": "laptop"}` and the CSRF header (see `docs/api/openapi.json`). You get a secret that starts with `hm_`. **It is shown once**: only a hash is kept, so a lost token is replaced, never read back.
2. On the machine that runs tests, put it where the CLI looks for the token:

   ```bash
   export HERMETIC_API_TOKEN=hm_...        # the secret from step 1
   hermetic run --target http://localhost:8080 --spec openapi.yaml --auth bearer=API_TOKEN \
     --history-dir https://dashboard.example.com
   ```

   The server needs no `HERMETIC_API_TOKEN` of its own for this.
3. `GET /api/tokens` lists your tokens (name, prefix, when made, when last used; never the secret). `DELETE /api/tokens/{id}` revokes one; an Admin or the Owner can list everyone's with `?everyone=true` and revoke anyone's. A revoked token gets `401` and its run is not stored.

Every use checks its owner's role at that moment: a token stops working when its owner is demoted to Viewer or removed from the workspace, and it is revoked then, so promoting or inviting the person again does not bring it back. A Viewer cannot make, list or revoke tokens.

### Turning off the shared token

The shared `HERMETIC_API_TOKEN` cannot say who recorded a run, so it is deprecated. It keeps working after accounts exist until the Owner turns it off with `PUT /api/settings/legacy-token` and `{"enabled": false}` (Owner only; an Admin can read the state at `GET /api/settings/legacy-token`, which says `deprecated: true`). Switch your CI jobs to personal tokens first. Off, the shared token gets the same `401` as any wrong token; personal tokens are not affected; `{"enabled": true}` turns it back on.

### With the shared token (before accounts, or until it is turned off)

1. On the dashboard host, add a token of 32 or more characters to `docker/.env` and restart:

   ```bash
   echo "HERMETIC_API_TOKEN=$(openssl rand -hex 24)" >> docker/.env
   docker compose -f docker/docker-compose.dashboard.yml up -d
   ```

   Without a token (and without personal tokens) the API is read-only.

2. On the machine that runs tests, with the same token in its environment:

   ```bash
   export HERMETIC_API_TOKEN=...            # the same value
   hermetic run --target http://localhost:8080 --spec openapi.yaml --auth bearer=API_TOKEN \
     --history-dir https://dashboard.example.com
   ```

   (`--history-dir` can be an `http://localhost` address for a dashboard on the same machine.)

`HERMETIC_HISTORY` sets the same thing without a flag. The token is sent only over TLS, or over plain `http` to this machine; put a TLS proxy in front of any dashboard that other machines reach.

Whichever token you use, the server masks credentials in every record it receives before it stores it (headers, URL user info and secret-looking query parameters, secret-looking JSON and form fields, curl commands, log excerpts and the failure text), so one client that leaks a secret does not leak it to everyone who can read the history. A record with more distinct credentials than that can mask is refused with a `422` and not stored.

## Configuration

Set these in `docker/.env` (or the environment).

| Variable | Default | Meaning |
|---|---|---|
| `HERMETIC_DB_PASSWORD` | none, required | The database password. Letters and digits only |
| `HERMETIC_API_TOKEN` | none | The legacy shared token that lets `hermetic run --history-dir <url>` record runs; 32 or more characters. Deprecated once the dashboard has accounts: use personal API tokens, and turn this off (see "Turning off the shared token"). On the CLI side the same variable holds the personal token |
| `HERMETIC_KEEP_BODIES` | `failures` | Which request and response bodies and log lines the server stores of what is sent to it: `failures` (of what failed), `all` or `none`. They can hold personal data. Runs already stored are not rewritten |
| `HERMETIC_RECORD_RETENTION_DAYS` | `90` | Days run and load records are kept, counted from when each run began; `0` keeps them for ever. Older ones are removed at startup and then daily. See "Keeping personal data safe" |
| `HERMETIC_BIND` | `127.0.0.1` | The address the page is published on |
| `HERMETIC_PORT` | `8080` | The port it is published on |

A run record can hold request and response bodies. Until you create the first account (below) reads are open, so keep the port on loopback or a private network until then; afterwards every read needs a sign-in.

Account settings (all optional, environment variables of the `backend` service; see "Accounts and the first sign-in"):

| Variable | Meaning |
|---|---|
| `HERMETIC_PUBLIC_URL` | The address people open the dashboard at, such as `https://hermetic.example.com`; account mail links point to it; with an `https://` address the session cookies are always Secure |
| `HERMETIC_SMTP_HOST`, `HERMETIC_SMTP_PORT` (587), `HERMETIC_SMTP_USER`, `HERMETIC_SMTP_PASSWORD`, `HERMETIC_SMTP_FROM`, `HERMETIC_SMTP_SECURITY` (`starttls`, `ssl` or `none`) | The SMTP server that sends the links in account mail |
| `HERMETIC_LOG_MAIL_LINKS` | `true` prints mail, links included, to the server log instead of sending it. Development only |
| `HERMETIC_TRUSTED_PROXY` | `true` (the default in this compose file) because the bundled nginx appends `X-Forwarded-For` |
| `HERMETIC_AUDIT_RETENTION_DAYS` | Days the audit trail keeps an event, 1 to 36500 (default 400). A job at startup and then daily removes older ones; nothing else deletes an event. See "The audit trail" |
| `HERMETIC_PROXY_HOPS` | How many proxies append to `X-Forwarded-For`; the client is that many entries from the right (default 1, the bundled nginx alone). **Set `2` when a TLS proxy on the host terminates HTTPS in front of the bundled nginx** (the usual setup, since nginx is published on loopback): nginx then appends the host proxy's address, so with 1 every visitor would share the host proxy's address in the throttle and the audit trail, and anyone could pause the Owner's sign-in. With 2 the client (the entry the host proxy appended) is used. Count only proxies you run; a number too high reads an entry the client wrote. Used only with `HERMETIC_TRUSTED_PROXY` |

A host name other than `localhost` is refused with a `421` until you allow it: add `--allowed-host <name>` to the backend's `command` in the compose file.

## Accounts and the first sign-in

A server on a database (the compose stack) keeps accounts; a server on a directory of files does not and works as before. A fresh or upgraded install starts in **setup mode**: reads are open, as they have always been, and the page is told (`GET /api/auth/status` says `setup: true`) to show a banner asking someone to create the Owner. Nothing else changes until they do.

1. **Set up mail.** Registration sends a verification link, so the server needs to send email. Set `HERMETIC_PUBLIC_URL` (the address you open the dashboard at) and an SMTP server (`HERMETIC_SMTP_HOST`, `HERMETIC_SMTP_FROM`, and `HERMETIC_SMTP_USER` with `HERMETIC_SMTP_PASSWORD` if it needs a login; port 587 with STARTTLS by default, `HERMETIC_SMTP_SECURITY=ssl` for port 465). Without them registration, resend and password reset are refused with a message saying so. To try it on your own machine, `HERMETIC_LOG_MAIL_LINKS=true` prints the links to the server log instead; anyone who can read that log can use the links, so never leave it on.
2. **Read the setup code.** At startup the backend prints a one-time setup code to its log (`docker compose -f docker/docker-compose.dashboard.yml logs backend`, look for `setup mode`). It proves you control the server. It is not `HERMETIC_API_TOKEN`, which CI jobs and developers who record runs also hold. A new code is made at every start, and it is only needed while there is no account.
3. **Register.** On the dashboard's Register screen (or with `POST /api/auth/register`), give your email, a password of 12 or more characters, a workspace name and the setup code. Open the link in the email (valid 24 hours, one use); that creates the workspace with you as its Owner. Then sign in. From then on every read needs a session; the shared `HERMETIC_API_TOKEN` keeps working for `hermetic run --history-dir` until the Owner turns it off, and people can make personal tokens (see "Connect the CLI to a dashboard").

Sessions end after 12 hours idle and after 7 days in any case. Five wrong passwords from one address pause that address for 15 minutes without affecting anyone on another address (so anyone sharing the Owner's address, such as a shared NAT, can pause the Owner's sign-in from it). Guessing from many addresses at once adds a delay of up to a minute, never a lock, but only to an address that has already failed on that account, counted from its own last attempt so other addresses cannot renew it: the Owner signing in from a new address (or after a restart) is never held by it, so attackers rotating addresses cannot keep the Owner out. Guessing across many fresh addresses is bounded only by the per-address limits, the 12-character password minimum and the cost of each check; that is the accepted residual risk (on the order of a thousand guesses an hour from a routed /48). Put the dashboard behind TLS: cookies are marked Secure and a browser will not send them over plain http except to `localhost`.

### Inviting people

Once you are the Owner, you and any Admin can invite people. This needs mail, exactly like registration: `HERMETIC_PUBLIC_URL` and the SMTP settings above (with none, inviting is refused with a message saying how to set it up). No new flags or variables. Use the Members page, or the API (see `docs/api/openapi.json`), signed in as an Owner or Admin, sending the CSRF header on every change as at sign-in:

- `POST /api/invitations` with `{"emails": ["a@example.com", "b@example.com"], "role": "viewer"}` (up to 20 addresses; the role is `admin`, `developer` or `viewer`, default `viewer`; there is no way to invite an Owner). Each address gets a link valid 7 days, one use. An address that is already a member refuses the whole request.
- `GET /api/members` lists everyone (role, status, last activity) and the open invitations. A Viewer or Developer gets 403 here.
- `POST /api/invitations/{id}/resend` sends a new link and cancels the earlier one (once a minute); `DELETE /api/invitations/{id}` revokes it.
- The person opens the link, enters a name and a password (12 or more characters) and is signed in with the invited role; the email comes from the invitation and counts as verified. A link that is expired, revoked, used or made up gets the same answer: ask an admin.
- `PATCH /api/members/{user_id}` changes a role (it takes effect on the person's next request), `DELETE /api/members/{user_id}` removes a person (signed out everywhere; their history and the runs they recorded stay). The Owner cannot be changed or removed.
- `POST /api/members/transfer-ownership` (Owner only, with your own password) makes an Admin the Owner and you an Admin.

### The audit trail

An Admin or the Owner (a Viewer or Developer sees nothing) can read what happened: accounts created, sign-ins and locks, invitations, role changes, removals, ownership transfers, token created and revoked, the shared token switched, each run and load run recorded (who, which token, which service and id; never a body) and each export. Use the Audit log page, which can also export it, or the API, signed in:

- `GET /api/audit` lists events, newest first. Filter with `person` (a user id from `GET /api/members`), `action` (such as `run.recorded` or `member.role_changed`), and `since` and `until` (ISO 8601; UTC when no zone is given). Page with `limit` (up to 200) and `before` (the `next_before` of the previous page).
- `GET /api/audit/export?format=csv` (or `format=json`) downloads everything that matches the same filters. The export is itself written to the trail. In the CSV a cell that begins with `=`, `+`, `-`, `@`, a tab or a carriage return is prefixed with a single quote, so a name someone chose cannot run as a spreadsheet formula. A browser request that says it comes from another site (`Sec-Fetch-Site: cross-site` or `same-site`) is refused with 403, so a link on another page cannot start an export; opening the URL yourself, the dashboard's own link and scripts that send no such header are served.

No one can edit or delete an event. Events older than `HERMETIC_AUDIT_RETENTION_DAYS` (default 400) are removed by a job that runs at startup and then daily. An event holds the person's id, the request's source IP and small details; an invitation's event holds the email it went to. The IP and the email are personal data kept for that long, and removing a person does not remove their past events. What is kept, and why, is in [architecture.md](architecture.md) under Accounts.

## Keeping personal data safe

A run record can hold personal data a tested service returned: in the bodies and log lines of failures, and also in URLs, headers and failure messages. Hermetic masks credentials, not personal data, and does not encrypt what it stores. What protects it is how much is kept, for how long, and where.

- **Test with made-up data.** It is the only choice that keeps personal data out altogether.
- **Keep less.** `HERMETIC_KEEP_BODIES=none` stores no body or log line.
- **Keep it for less long.** `HERMETIC_RECORD_RETENTION_DAYS` (90 by default). Removed runs cannot be brought back, and a backup still holds them until it expires too. `hermetic db import` of old runs brings in records the next pass removes.
- **Encrypt the disk** the database is on, or use a managed database with encryption at rest, and **encrypt backups**: `pg_dump` output is plain text.
- **Serve over TLS.** Put a TLS proxy in front of any dashboard another machine reaches; the compose file publishes on loopback only.
- **A history kept as files** (`.hermetic/runs`) is readable by whoever can read the directory: restrict its permissions, and do not commit it. `hermetic serve` over a directory removes nothing unless a retention is set.

## Use your own PostgreSQL

The dashboard needs only a database URL. To use a server you already run, drop the `postgres` service from the compose file, and give `migrate` and `backend` your URL as `HERMETIC_DATABASE_URL` (migrate) and `HERMETIC_HISTORY` (backend), for example `postgresql://hermetic:<password>@db.example.com:5432/hermetic`. PostgreSQL is the database the dashboard is built and tested on. The same code runs on SQLite, which suits tests and trials, not a shared server.

## Upgrade

The database changes only by adding, so an upgrade never needs the old data to be rebuilt. From the clone:

```bash
git pull
docker compose -f docker/docker-compose.dashboard.yml up --build -d --wait
```

From the published images, set `HERMETIC_VERSION` to the new release and run `docker compose -f docker-compose.dashboard.yml pull && docker compose -f docker-compose.dashboard.yml up -d --wait`.

`migrate` runs again first and brings the tables up to date; running it twice does nothing. `hermetic db status` (with `--database-url` or `HERMETIC_DATABASE_URL`) says whether a database is behind, and exits `1` if it is.

To go back a release, run its images against the same database: what the newer release added is ignored, including any restriction on accounts or tokens that it introduced. Nothing lists those for you (the release notes are only the merged titles), so check what changed about access before going back. This works from the release after 0.15.0; to return to 0.15.0 or earlier, restore a backup taken before the upgrade.

## Back up and remove

```bash
# back up
docker compose -f docker/docker-compose.dashboard.yml exec -T postgres \
  pg_dump -U hermetic hermetic > hermetic-backup.sql

# stop, keeping the data
docker compose -f docker/docker-compose.dashboard.yml down

# stop and delete the data
docker compose -f docker/docker-compose.dashboard.yml down -v
```

## Without Docker

For development, or a host without Docker. `hermetic serve` and `hermetic db` are commands of the Hermetic package, and need its `dashboard` extra (the server and database libraries; the plain CLI install leaves them out and says so):

```bash
pip install "hermetic-agent[dashboard]"
export HERMETIC_DATABASE_URL=postgresql://hermetic:<password>@localhost:5432/hermetic
hermetic db upgrade                 # creates or updates the tables
hermetic serve                      # the API, at http://127.0.0.1:8000

cd frontend && npm ci && npm run dev    # the page, proxying /api to it
```

`hermetic serve` alone has no page; the React app in `frontend/` is the page. For a production build, `npm run build` writes static files for any web server that proxies `/api/` and `/healthz` to the API; `frontend/nginx/` shows the headers it expects.

## What the run page shows about the service canary

A run that recorded the service canaries (see `docs/architecture.md`, Execute and report) has a "Service canary" panel above its coverage. It opens with the verdict: "Confirmed break" with the test the service first stopped answering after (named as where it was noticed, not as proof of the cause) and, when the run was failed by `--fail-on-break`, a line saying so; "Healthy" when every canary answered after every test; or "Not run" when no canary could watch the service. Below it, each canary shows its operation, the requests sent, its breaks (what it answered before and after, how many tests ran while it still failed, and the test after which it answered again) and, apart from the breaks and in a different colour, its transient failures: ones that answered again on the next request and blame no test. A run with no canary data (`--no-canary`, or recorded before the canary) shows no panel. It reads `GET /api/services/<service>/runs/<run_id>/canary`, which does not load the results.

## What the pages show about coverage

A run recorded with a spec carries what it exercised of that spec. The run page has a "Spec coverage" panel above its results (operations, documented responses, parameters, body fields and security schemes, each as covered of total with a percent, and the items not covered under a collapsed "Not covered" line), and the service's history page shows the latest run's operations and responses percentages and one pair per run. A run without a spec, and runs recorded before coverage existed, show a dash and a note instead.

A run given `--coverage` (a report of the service's own code, see `docs/writing-coverage-sources.md`) also has a "Code coverage" panel on its page: lines and branches as covered of total with a percent, and the files with the most lines not run in a collapsed list. It says that it shows that code ran, not that a test checked what it did. When the report could not be read the panel gives the reason instead. The history page has a "Code lines run" column per run and, when the latest run has the figure, a tile; a run without it shows a dash and no panel. Every value, file names included, is drawn as text.

## Input checks on the run page

Failed input checks (see `docs/architecture.md`, Generate and diff) of one operation that ended the same way, with the same cause and logged error, are shown as one row, such as "13 bad requests answered 500", which opens onto the tests. One fault often accounts for all of them, though nothing proves it. The group headings still count tests, and only what has been loaded so far is put together.

## What the pages show about load runs

A load run (`hermetic load`: stress, soak, recovery, volume or concurrency) sent to the dashboard is listed on the service's "Load runs" page, linked from its history page: when it ran, its kind, how much of its time budget it used, why it stopped, its peak rate (the most requests completed without an error in any one second) and its findings. A service that has load runs and no test run is listed under "Services with load runs only" on the Services page, which reads the newest 500 load runs of all services.

A run's own page shows, in this order: the notes to read before the figures (including a partial record, a load generator that could not keep up, and anything left out of the record); the findings, with their evidence, probable causes, confidence and the command that reproduces each; charts over time of the request rate (asked and completed), the p50, p95 and p99 latency, the errors per second, and one chart per sampled metric (memory, CPU) when the run has samples, with numbered lines where findings began; what was asked and the command to run it again; and the kept example requests with their `curl`. A body that was not kept says so. Point at a chart, or focus the charts and use the arrow keys, to read one moment; "The same numbers as a table" lists them. A run longer than 600 seconds is drawn with several seconds to a point, each showing the worst of them (the fewest requests, the highest latency, the most errors), and the page says how many. Every value from the record is drawn as text.

## What the Trends page shows

Each service has a "Trends" page, linked from its history and load-run pages, with one point per run, oldest on the left. Functional test runs are charted as tests passed, failed or errored and skipped, and as spec and code coverage. Stress runs are charted as the peak rate without errors beside the rate asked for, the p99 latency of a typical second (the median) and of the worst, the error rate, memory at the start and end when the run sampled it, and the number of findings; soak and recovery runs the same without the rate, which they hold where they were told to (a recovery run's error rate includes the requests that failed while its container was down), and volume runs too, which read one page at a time at no rate (their latency is that of a page), and concurrency runs, which send bursts of writes at no rate. Runs that asked for different loads are different tests: pick a profile to compare like with like. Click a point, or focus the charts, use the arrow keys and press Enter, to open that run. The page charts the newest 200 test runs and 500 load runs, and only what record retention has kept.

Load runs recorded before these figures existed are filled in by `hermetic db upgrade`, which the compose stack runs at each start.

## Troubleshooting

- **The page is empty.** No run has been recorded or imported yet. `curl http://localhost:8080/api/services` shows what the API holds.
- **`set HERMETIC_DB_PASSWORD`.** `docker/.env` is missing; run the `echo` line in Install from the repository root.
- **`421` from another host name.** Add `--allowed-host <name>` to the backend `command`.
- **The backend cannot connect after a password change.** The database keeps the password it was created with. Put the old one back, or `down -v` to start empty.
- **`hermetic db status` exits 1.** The database is behind this version; `hermetic db upgrade` (or `up --build`) brings it up to date.

How it is built, and what it does not do yet, is in [`docs/architecture.md`](architecture.md) (Database, Dashboard, Known limits).
