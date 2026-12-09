# Hermetic

Hermetic is an open-source, agentic tester for REST microservices. Give it an OpenAPI spec and any design or architecture docs. It works out the service's external dependencies (databases, caches, downstream HTTP services), stands them up as mocks, generates a runnable test suite, runs it, and reports failures with a `curl` command you can paste to reproduce each one.

Each run is kept in a local history. An optional web dashboard, installed separately, shows past runs, which tests failed and why, and each failing test's request, response and logs with a `curl` to reproduce it. The reports also list which tests were added, modified, or dropped since the last run, and why.

> **Status:** early. Every stage in the pipeline works end to end: ingest, discover, provision, generate, run, report and history. It is young, so read [`docs/architecture.md`](https://github.com/subhiandrews/hermetic/blob/main/docs/architecture.md) (Known limits) before you rely on it. To add your own report destination, see [`docs/writing-sinks.md`](https://github.com/subhiandrews/hermetic/blob/main/docs/writing-sinks.md).

## Install

Hermetic is two separate pieces. Install the one you need; neither requires the other.

**The CLI** writes and runs the tests (`discover`, `generate`, `run` and the rest). It runs on a laptop or in CI.

```bash
pip install hermetic-agent    # the command it installs is `hermetic`
# or run the container
docker run --rm ghcr.io/subhiandrews/hermetic --help
```

`pip install hermetic-agent` is the CLI alone, without the server and database libraries. `hermetic serve` and `hermetic db` need `pip install "hermetic-agent[dashboard]"`, and say so if they are run without it.

**The dashboard** shows the recorded runs, for a team. It is its own set of containers (a web page, an API and a PostgreSQL database) and is installed on a server, not with the CLI. Its images are published on release tags as `ghcr.io/subhiandrews/hermetic-dashboard-api` and `ghcr.io/subhiandrews/hermetic-dashboard-web`. See [Dashboard](#dashboard) below and [`docs/dashboard.md`](https://github.com/subhiandrews/hermetic/blob/main/docs/dashboard.md).

By default a run is recorded in `.hermetic/runs/` on the machine that ran it, so the CLI is complete without a dashboard.

## Use

```bash
hermetic discover openapi.yaml --docs docs/       # finds the databases, caches and services it depends on
hermetic compose --service <service>             # writes the mock stack (compose file) for those dependencies
hermetic stubs --service <service> --name <dep> --spec dep.yaml   # WireMock stubs for an HTTP dependency, from its OpenAPI file
hermetic up --service <service>                   # starts it and prints NAME=URL lines; `hermetic down` removes it
hermetic generate openapi.yaml --docs docs/      # writes tests/<service>/ from the spec
                                                  # ...and input checks: bad parameters and bodies that must be refused, written by code
                                                  #    (they send real writes; --no-input-checks leaves them out)
                                                  # ...and idempotency checks: each PUT, DELETE and POST with an idempotency key is sent
                                                  #    twice, written by code (--no-idempotency-checks leaves them out)
                                                  # ...including security tests: each protected operation must refuse
                                                  # a request with no credential or a junk one (--no-security leaves them out and removes earlier ones)
hermetic generate openapi.yaml --docs docs/ --check   # CI: lists what is out of date, writes nothing, exits 1 if anything is
hermetic run --target http://localhost:8080 --spec openapi.yaml --auth bearer=API_TOKEN   # runs it and records the run
hermetic serve                                   # only for the dashboard: its API, at http://127.0.0.1:8000 (see Dashboard)
hermetic export --service <service>              # packs the tests into hermetic-tests-<service>.zip
hermetic publish --service <service>             # hands the tests to a publisher (local, or --publisher github-pr)
```

`<service>` is a slug of the spec's title unless you pass `--service`. Each command has `--help`.

A committed `hermetic.toml` can record a service's spec, documents and suite folder, so the commands need no options and the suite can live either in the service's repository or in one kept for tests; see [Where a suite lives](docs/architecture.md#where-a-suite-lives). [examples/ci](examples/ci/README.md) has workflows for running it in CI.

`hermetic run` also checks health and telemetry beside the tests: the health probes the spec lists (`/healthz`, `/livez`, `/readyz`, `/health`, or paths you name with `--health`) must answer with success before and after the tests (one that answers 401 or 403 both times only warns), a listed `/metrics` should be readable, and with `--logs` the trace ids sent should show up. `--no-service-checks` turns it off.

On an `https` target the same option checks TLS: a certificate the test client rejects (expired, wrong host, unknown issuer) and a server that accepts TLS 1.0 or 1.1 fail (a rejected certificate is the whole run: no test or probe is sent, as each would be refused the same way); a certificate within 14 days of expiring and a missing `Strict-Transport-Security` header warn. For a private CA, set `SSL_CERT_FILE` to its certificate. What could not be checked is reported as skipped. An `http` target has no TLS results.

With `--spec`, `hermetic run` also checks the fields in the responses your tests receive. A `writeOnly` field that comes back, or a field that `additionalProperties: false` does not allow, fails; any other field the spec does not list is a warning. Each checked operation gets its own `security_response_fields::` result, which shows field names and never values. `--no-security` turns the check off.

`discover`, `generate` and `run --generate` use the `sonnet` model alias. `--model` picks another: an alias such as `opus`, or a full model id to stay on one version. Hermetic always names a model, so `ANTHROPIC_MODEL` does not choose it; where your provider needs its own model id, pass it with `--model`. Changing the model rewrites no test by itself; to rewrite them, run `hermetic generate` with `--force` and the new `--model`.

`--target` is where the service is. If the spec's `servers` put it under a base path (`http://localhost:9966/petclinic/api`) and the target names none (`--target http://localhost:9966`), the run keeps the spec's path and says so; give the target a path of its own, a bare `/` included, to call it somewhere else.

If the spec declares security, `hermetic run` needs `--auth` or `--no-auth`. `--auth` names an environment variable that holds the credential (`bearer=VAR`, `basic=USER_VAR:PASS_VAR`, `header:NAME=VAR`, where NAME is any HTTP header name such as `api_key`, or `query:NAME=VAR`), so no secret is typed on the command line or kept in a file, and it is hidden in reports and history. If the spec declares an OAuth2 password or client-credentials flow, Hermetic can log in for you: `--auth oauth2-password=USER_VAR:PASS_VAR` or `--auth oauth2-client=ID_VAR:SECRET_VAR` (and `--scope` for specific scopes) fetches a token from the spec's token URL before the run and replaces it when it expires. A login goes only to the target; if the spec's token URL is on another origin, such as a company identity provider, name that origin with `--token-origin https://idp.example` (https, or http on this machine), and the run record shows it. A service that logs in through its own endpoint (a POST that returns a token) is described in a small JSON file with no secrets in it (a literal value under a key such as `password`, `secret` or `token` is refused unless it is a `${VAR}`), `--auth login=login.json`: `{"request": "POST /users/login", "body": {"user": {"email": "${APP_USER}", "password": "${APP_PASS}"}}, "token": "/user/token", "header": "Authorization: Token {token}"}` (`${NAME}` is read from the environment; an optional `"expires_in": "/pointer"` refreshes the token). A service that logs in with a form or sets a cookie is described the same way, with `"format": "form"` (a flat body, sent URL-encoded), `"capture"` (names for what the reply gives: a JSON pointer, `header:NAME` or `cookie:NAME`) and `"headers"` (templates that use them) in place of `token` and `header`, and `"ok": [302]` for a login that answers with a redirect: `{"request": "POST /login", "format": "form", "body": {"user": "${APP_USER}", "password": "${APP_PASS}"}, "ok": [302], "capture": {"sid": "cookie:sessionid", "csrf": "cookie:csrftoken"}, "headers": ["Cookie: sessionid={sid}; csrftoken={csrf}", "X-CSRFToken: {csrf}"]}`. A login that needs a request first (a CSRF cookie or crumb to fetch, as Django's admin does) lists `"steps"` instead: each has a `request` (`GET /admin/login/` or `POST /admin/login/`), an optional `body`, `format`, `ok` and `headers`, and a `capture`; a later step may use an earlier capture as `{csrf}` in its body or headers, the steps share their cookies, and the top-level `headers` are what every request after the login carries. A login that gives a refresh token may add `"refresh"`: one more step (a `request`, a `body` that uses `{rt}`, and a `capture` that replaces the names it gives), sent when the token is about to expire; if the service refuses it, the run logs in again. `--no-auth` runs without one and the run is recorded as unauthenticated. A run can also act as other named identities: `--identity admin=bearer=ADMIN_TOKEN` (the same forms as `--auth`, a login included; `--auth` stays the default identity). A test picks one with `hermetic_as("admin")`, and a suite that names an identity the run was not given stops before any test (a run with no credentials at all, as with `--no-auth`, skips those tests instead). To have tests that check who is refused, list in `<suite>/.hermetic/access.json` which identities may call each operation (`{"version": 1, "operations": {"deletePet": {"allow": ["admin"]}}}`), then generate with `--identity NAME` (`hermetic generate`) or `--identity NAME=...` (`hermetic run --generate`); changing either needs `--force`. An operation with no entry gets no refusal test. If every identity logs in with OAuth2, `hermetic run --generate --seed-access` fills in the entries the spec's scopes and each login's granted scopes decide (marked `"origin": "found"`; entries you wrote are never changed); a fixed token says nothing of its scopes, so with one in the run nothing is seeded. A test user the service does not have yet can be made by the run: `--setup setup.json` (or `--setup admin=setup.json` for an identity) names a JSON file like the login file, `{"request": "POST /users", "body": {"user": {"username": "u1", "email": "${APP_USER}", "password": "${APP_PASS}"}}}`, and the request is sent once, only when that login is refused with a 4xx other than 408 or 429; the login is then tried again. A run whose user exists sends nothing. The user is created in the service and stays there, and the run says so on the terminal and in its record; if the service refuses the setup and the login is refused again, the error holds what it answered. In a pipeline, set the variable from your CI secret store.

If the service stops answering during a run (a test crashed it, or it went down), the reports say so before the failures: which test and request it happened on, with a `curl` for it, which tests failed because of it, and when it answered again. With `--logs` (next paragraph) the service's own output around that moment is there too.

With `--spec`, `hermetic run` also sends two `GET`s of the spec that it presents as safe before the first test and after every test, with the run's credential, and names the first test after which the service stopped answering each: a strict one (a read the spec gives all the values for, healthy on a documented 2xx) and a tolerant one (a read of an id that cannot exist, healthy on any answer below 500, so it sees a service that a test left answering 500 to everything else too). A test that leaves the service broken is otherwise seen only as failures of the tests after it. It is a "Service health between tests" section in the reports and `canary` in the run record, and it changes no test's result. A failing probe is sent once more after 0.5 s and counts as a break only if that fails too. A break also fails the run: `hermetic run` exits 1 (the code of failing tests) with one line on stderr naming the first test it followed, and no test's status changes. That is on by default whenever the canary runs; `--no-fail-on-break` restores the exit codes of earlier versions (the tests' results alone). Without `--spec`, or with `--no-canary`, it is inactive and not an error; only an explicit `--fail-on-break` there is a usage error (exit 2). It names the test by timing, not as proven cause. It skips a `GET` whose name suggests an effect (logout, login, reset, token and the like), by name only, so one with an effect and an innocent name can still be chosen. It costs up to two extra requests per test (four when a failing probe is confirmed), so `--no-canary` turns it off for a service where that is too much, or that a rate limit counts.

To see what the service printed when a test fails, tell the run where its logs are: `hermetic run --logs docker=<container>` (a container name or id; repeatable) puts the lines printed while each failing test ran under that test in the reports and the web UI. The run's credentials are masked in them and nothing else is, so leave it off for a service that logs other secrets. Every result also records when the test ran, for logs kept elsewhere; to read them from another place (Kubernetes, a log service), see [`docs/writing-log-sources.md`](https://github.com/subhiandrews/hermetic/blob/main/docs/writing-log-sources.md).

To record how much of the service's own code the tests ran, have the service write a coverage report and name it: `hermetic run --coverage lcov=<path>` (or `cobertura=<path>`, which coverage.py and c8 write, or `jacoco=<path>`) reads it once the tests are over and puts a "Code coverage" section in the reports and the web UI. The service has to write the report itself, before the run ends; one that cannot be read is noted on the run and never fails it. It shows that code ran, not that a test checked what it did. To read a report from somewhere else (a container, a pod), see [`docs/writing-coverage-sources.md`](https://github.com/subhiandrews/hermetic/blob/main/docs/writing-coverage-sources.md).

To find the request rate at which a running service breaks, use `hermetic load --target http://localhost:8080 --spec openapi.yaml`. It sends only the spec's safe `GET`s, climbs from 5 to 50 requests a second inside a five-minute time box, and reports where latency or errors went over the limit (`--slo p99=500ms,errors=1%`), with a command to see it again. To look for what changes with time, such as a memory leak, soak it: `--profile soak --max-rps 100 --metrics docker=NAME`. It never runs as part of `hermetic run`, and it refuses a target on another machine unless you name it with `--allow-remote-load`. See Load runs in [`docs/architecture.md`](https://github.com/subhiandrews/hermetic/blob/main/docs/architecture.md).

Request and response bodies and service log lines are kept only for what failed, because they can hold personal data. `--keep-bodies all` keeps every one, `--keep-bodies none` keeps none; see Safety in [`docs/architecture.md`](https://github.com/subhiandrews/hermetic/blob/main/docs/architecture.md).

## Dashboard

The dashboard lists the services (version, latest run, a trend of their last 20 runs), each service's runs, the failures of a run grouped by cause with a `curl` to reproduce each, and every test's request, response and logs. It is optional and installed separately from the CLI: a React app (`frontend/`) served by nginx, over the API that `hermetic serve` provides, over a PostgreSQL database. The page loads nothing from another origin and is served with a strict content security policy.

```bash
git clone https://github.com/subhiandrews/hermetic.git && cd hermetic
echo "HERMETIC_DB_PASSWORD=$(openssl rand -hex 16)" > docker/.env      # once; letters and digits only
docker compose -f docker/docker-compose.dashboard.yml up --build -d --wait   # then open http://localhost:8080
```

That builds the images from the clone. On a server, `docs/dashboard.md` shows how to install from the published images with only the compose file and a `.env`, no clone. Either way it needs only Docker Compose, not the CLI. The page is empty until runs arrive: record them from the CLI with `hermetic run --history-dir <dashboard url>`, or copy in existing ones with `hermetic db import`. The install guide, [`docs/dashboard.md`](https://github.com/subhiandrews/hermetic/blob/main/docs/dashboard.md), also covers connecting the CLI, configuration, using your own PostgreSQL, upgrades, backups and running without Docker.

Product requirements are in [`docs/prd-dashboard.md`](https://github.com/subhiandrews/hermetic/blob/main/docs/prd-dashboard.md), the UI design in [`docs/design/dashboard-frontend.md`](https://github.com/subhiandrews/hermetic/blob/main/docs/design/dashboard-frontend.md), and the API specification (OpenAPI) in [`docs/api/`](https://github.com/subhiandrews/hermetic/tree/main/docs/api).

The port is published on loopback only and reads are open until you create the first account (see `docs/dashboard.md`), so keep it off a shared network until then. How it is built is in [`docs/architecture.md`](https://github.com/subhiandrews/hermetic/blob/main/docs/architecture.md) (Database, Dashboard, Central history).

`hermetic serve` and `hermetic run` read where history lives from `--history-dir`, else `HERMETIC_HISTORY`, else `HERMETIC_DATABASE_URL` (the variable `hermetic db` reads), else `.hermetic/runs`, so a database password never has to be on a command line.

## Examples

[`examples/petclinic`](https://github.com/subhiandrews/hermetic/tree/main/examples/petclinic): a real OpenAPI spec (Spring PetClinic REST) with a design note and the files Hermetic produces from them.

[`examples/sockshop`](https://github.com/subhiandrews/hermetic/tree/main/examples/sockshop): the Sock Shop orders service, which has a database and calls three other services, all described by Swagger 2.0 files.

How the examples are checked is in [`docs/architecture.md`](https://github.com/subhiandrews/hermetic/blob/main/docs/architecture.md) (Examples).

## Develop

Requires [uv](https://docs.astral.sh/uv/) and Python 3.12+.

```bash
uv sync --group dev --all-extras
uv run pytest -n auto --cov
uv run ruff check . && uv run ruff format --check . && uv run mypy
uv run hermetic version
```

See [CONTRIBUTING.md](https://github.com/subhiandrews/hermetic/blob/main/CONTRIBUTING.md).

## License

MIT. Contributions are welcome; improvements are shared back through pull requests.
