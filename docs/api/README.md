# Dashboard API

The HTTP API behind the dashboard, served by `hermetic serve`. The machine-readable spec is [openapi.json](openapi.json) (OpenAPI 3.1), generated from the app by `scripts/export-openapi.py`; a unit test fails when it is stale. A running server also serves it at `/api/openapi.json`. Interactive docs are off because they load script from a CDN, which the server's policy forbids; open the file in any OpenAPI viewer. Product context: [prd-dashboard.md](../prd-dashboard.md).

Reading needs no credential. Ingest needs `Authorization: Bearer <token>`, the value of `HERMETIC_API_TOKEN` the server was started with; without one the endpoint answers 403. Errors are `{"detail": "...", "code": "..."}`: `detail` is for a person and may be reworded, so match on `code` (a closed set, `ErrorCode` in the spec). A `Host` header the server does not allow gets a plain-text 421 with no code. A `POST` body over 10 MiB gets 413.

| Method | Path | Purpose | Auth |
|---|---|---|---|
| GET | `/api/services` | Every service with its run count, latest run and newest 20 runs | none |
| GET | `/api/runs` | Newest runs across all services (`limit`, default 200, max 10000) | none |
| GET | `/api/services/{service}/runs` | A service's runs, newest first (`limit`) | none |
| POST | `/api/services/{service}/runs` | Send a run record; answers 201 with its summary | bearer |
| GET | `/api/services/{service}/runs/{run_id}` | The whole run record | none |
| GET | `/api/services/{service}/runs/{run_id}/results` | A page of results without payloads (`status` repeatable, `cause`, `limit` 1 to 500, default 100, `offset`) | none |
| GET | `/api/services/{service}/runs/{run_id}/results/{test_id}` | One test's full result; `test_id` may contain `/` and `::` | none |
| GET | `/api/services/{service}/runs/{run_id}/curls` | Curl commands of failed and errored tests (`cause`), at most 500 | none |
| GET | `/api/services/{service}/runs/{run_id}/coverage` | What the run covered: `{"spec": ..., "code": ...}`, the run's `spec_coverage` and `code_coverage` without its results (each is null when the run recorded none) | none |
| GET | `/api/services/{service}/runs/{run_id}/canary` | What the run's service canaries saw: `{"canary": ...}`, the run's `canary` report without its results (null when the run recorded none: `--no-canary`, or an older run). Per canary: the `operation`, `state` (`watched` or `unavailable` with its `reason`), `probes` sent, `breaks` (the test after which it first stopped answering, what it answered before and after), `transient` (failures that answered again on the confirming request: not breaks), and `fails_run` on the report | none |
| GET | `/healthz` | Liveness only (not in the spec) | none |

`status` is one of `passed`, `failed`, `error`, `skipped`. `cause` is one of `unprotected`, `test`, `service`, `undocumented`, `schema`, `expectation`. A run id is unique only within its service.

A run record and its summaries carry what the run covered of the spec. The record has `spec_coverage` (null without a spec, and in older records): for `operations`, `responses`, `parameters` (and `parameters_by_location`), `body_fields` and `security`, `covered` of `total` plus `unknown` and a capped `uncovered` list, and the statuses answered that the spec does not declare. Each summary (the list endpoints, the services page and the answer to a POST) has the headlines `operations_percent` and `responses_percent`, 0 to 100, or null when the run has no spec coverage or the spec declares none of that kind. A run given `--coverage` also has `code_coverage` (null without it, and in older records): the report's `source`, `tool`, `lines_covered` of `lines_total`, `branches_covered` of `branches_total` (null when the report has no branches), the files with the most lines left unexecuted (`files`, capped, and `files_omitted`), and `error`, the reason when the report could not be read (the counts are then zero). Its summaries carry `lines_percent`, 0 to 100, or null without it, when the report could not be read, and when it counted no line. The ingest route refuses (`422`, code `validation`, nothing stored) a record whose spec axis breaks the counts, with the location of the axis (`spec_coverage`, the axis name, and a `*` for an entry of `parameters_by_location`): a negative count (including `undocumented_omitted`), `covered` above `total`, more than 50 listed uncovered items or `undocumented` statuses, or `covered`, `unknown`, the listed uncovered items and `uncovered_omitted` together above `total`. A producer that never wrote such a record (the CLI makes them equal to `total`) is unaffected, so `SCHEMA_VERSION` and `API_VERSION` are unchanged. Reading is lenient: a run stored before this check is still served, and the percentages are clamped to 0 to 100. All of these are additive: a client that ignores them keeps working. The dashboard reads the coverage endpoint instead of the whole run; its answer is an object with one field per kind of coverage (`spec` and `code`), so more kinds can be added next to it.

A run record also carries `canary` (null when the run was started with `--no-canary`, and in older records): `canaries`, one entry for the `strict` and one for the `tolerant` safe read the run sent after every test. Each has `kind`, `state` (`watched` or `unavailable`, with a `reason`), the `operation`, the `probes` sent, and the `breaks`, each naming the test (`test_id`) after which the service stopped answering it, with what it answered `before` and `after` (null: no answer), a short `detail`, when (`at`), the tests that ran after it while it still failed (`tests_after`) and the test after which it answered again (`recovered_after`); `breaks_omitted`, `transient` (failures that answered healthily on the confirming request, so no break), `tests_after_break` and a `note` complete it. `canary.fails_run` is true when `--fail-on-break` was on (it is by default; `--no-fail-on-break` turns it off) and a canary recorded a break, which makes `hermetic run` exit 1 (older records: false). It is additive: a client that ignores it keeps working, and the dashboard draws it from `GET ./api/services/{service}/runs/{run_id}/canary`, which answers `{"canary": ...}` without the results.

```bash
BASE=http://127.0.0.1:8000

# services and their trends
curl -s "$BASE/api/services"

# a service's newest five runs
curl -s "$BASE/api/services/petstore/runs?limit=5"

# the failed and errored results of a run, 50 at a time
curl -s -G "$BASE/api/services/petstore/runs/RUN_ID/results" \
  --data-urlencode status=failed --data-urlencode status=error --data-urlencode limit=50

# one test (its id is the rest of the path)
curl -s "$BASE/api/services/petstore/runs/RUN_ID/results/tests/test_pets.py::test_get_pet"

# the curl commands of the security findings
curl -s "$BASE/api/services/petstore/runs/RUN_ID/curls?cause=unprotected"

# send a run (what `hermetic run --history-dir <server address>` does)
curl -s -X POST "$BASE/api/services/petstore/runs" \
  -H "Authorization: Bearer $HERMETIC_API_TOKEN" \
  -H "Content-Type: application/json" --data-binary @run.json
```

Regenerate the spec after changing `src/hermetic/web/app.py` or the run contract (`src/hermetic/contract/`) with `uv run python scripts/export-openapi.py`, then the dashboard's types with `cd frontend && npm run gen:api` (a frontend test fails when `src/api/schema.gen.ts` is stale). Changes are additive within a version (see Versioning the run record in `docs/architecture.md`).

**Versions.** Every run record has a `schema_version`. Within a version changes are additive and new fields have defaults, so older records still read; a breaking change bumps the version. Posting a record whose `schema_version` is newer than the server's is a 422 whose `detail` names both versions; older records are accepted. The API's own version is `info.version` of the spec.
