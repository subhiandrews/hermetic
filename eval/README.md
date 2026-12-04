# eval

Evaluation of Hermetic's test generation, with recall (does the suite find what is wrong) as the
priority. This directory is outside `src/hermetic`, so nothing in it ships in the package, the
100% coverage gate does not count it, and nothing service-specific may move into `src/hermetic`.

Phase 0 reads run histories that already exist. It makes no model call, starts no service and
costs nothing. Phase 1 (below) runs an existing suite against a service you start. The scripts read a copy of the history, so the original is never changed.

Run everything from the repository root.

## Phase 0

```bash
uv run python -m eval.phase0 --history-dir ~/hermetic-test-petstore/runs \
    --spec ~/hermetic-test-petstore/openapi.json
```

For the latest run of each service in the history (`--service` and `--run-id` narrow it) it
reports:

- **Spec recall** per axis (operations, documented responses, parameters, body fields,
  security), as covered/total. A run that recorded its coverage (`RunRecord.spec_coverage`) is
  read as recorded; an older one is worked out from its results with
  `hermetic.coverage.spec.spec_coverage` and needs `--spec`. The `source` column says which.
  "Documented seen by passing tests" counts documented (operation, status) pairs a passing test
  saw; it is a ceiling on "asserted", since a passing test need not check the status.
- **Cost** of generation per operation of the spec, and tokens. The cost is per run: it is what
  the run that generated the suite spent, so a run that reused a suite shows none.
- **Outcomes**: counts by status, and what did not pass by `cause`.
- **Known divergences** from `divergences.json`: places a service is known to depart from its
  spec, each matched against the failing tests (by test id, operation, cause, status or message)
  and shown with the tests that caught it and their cause, or "not caught".

`--spec` takes `PATH`, or `SERVICE=PATH` when the history holds several services (repeatable).
The Markdown summary goes to stdout; the figures go to `eval/results/phase0.json`
(`--out` changes it). The same history and arguments give the same output.

To add a divergence, add an entry to `divergences.json`; the file explains the matcher keys, and
a malformed table stops the script rather than matching nothing.

## Precision of the failures

```bash
uv run python -m eval.sample_failures --history-dir ~/hermetic-test-petstore/runs --seed 1
# label the `label` column of eval/results/failures.csv: real-bug, bad-test or unclear
uv run python -m eval.precision eval/results/failures.csv
```

`sample_failures` refuses to overwrite an existing sheet (it may hold your labels); pass
`--force` to replace it. It writes up to 30 failed or errored tests per service (`--per-service`), chosen
by `--seed` from the latest run, with the cause and the repro curl. Precision is the share of
labelled rows that are `real-bug`, per service and per cause; empty labels are counted as not yet
labelled, and any other label is an error. What a run recorded is already masked when it is
written; the sheet adds escaping of control characters and quotes a cell that would read as a
spreadsheet formula.

## Fault recall by mutation (Phase 1)

How many injected faults does an existing suite catch? A thin proxy sits between the suite and the
real service, and changes the response of one operation the spec describes. No suite is generated
and no model is called, so it costs nothing; a suite from an earlier `hermetic generate` is reused.
The proxy needs `uvicorn` (`uv sync --all-extras`).

```bash
export PETSTORE_API_KEY=special-key
uv run python -m eval.mutation.run --suite ~/hermetic-test-petstore/suite \
    --spec ~/hermetic-test-petstore/openapi.json --target http://localhost:8083/api/v3 \
    --service petstore3 --auth header:api_key=PETSTORE_API_KEY \
    --mutants 20 --per-operation 2 --seed 1 --control-runs 3 --sanity
```

`--target` is the real service with the base path the spec's servers are under (a target without
a path keeps the spec's, as in `hermetic run`). `--auth`, `--no-auth` and `--identity` go to
`hermetic run` as given; the secrets stay in the environment. `--history-root` is where the
scratch directories are made (removed afterwards). The Markdown summary goes to stdout and beside
the JSON (`eval/results/mutation-<service>.json` by default, `--out` changes it). The exit code is
0, 1 when a sanity check failed or no test passes in the control, or 2 for a usage error.

How it works:

1. **Control.** The suite is run `--control-runs` times (default 3) through the proxy with no
   mutation, each as `hermetic run` into a throwaway history. The tests that passed every time are
   the ones that may kill; the ones that failed every time are the baseline failures (real services
   have failing tests) and are subtracted; the ones whose status differs between runs are flaky and
   are left out of every kill decision.
2. **Mutants.** `--mutants` caps the total, `--per-operation` the number per operation, `--seed`
   makes the choice (the same spec and seed give the same list). The operators are `flip_status`
   (to another documented status, or an undocumented one), `drop_field` (a required field of the
   documented 2xx body), `retype_field`, `remove_auth_check` (a 401 or 403 from a protected
   operation becomes the documented success), `server_error` (a 2xx becomes a 500), `empty_body`,
   and `wrong_content_type` (a JSON 2xx becomes `text/plain`). They act on the response the service
   really sent, since the true response is only known at run time.
3. **Verdict.** A mutant is **killed** when it changed at least one response and a test that
   passed in every control run fails (or errors); **survived** when it changed one and no such
   test fails; **not exercised** when it never changed a response (no request reached the
   operation, or no response suited the operator), even if a test failed, since the mutant cannot
   be blamed; **errored** when the proxy itself failed during the run (an unreachable or slow
   target, a body over the cap, a mutant that could not be applied), with the error shown. Not
   exercised and errored mutants are listed and left out of the recall.
   **Fault recall** = killed / (killed + survived), overall, per operator and per operation.

`--sanity` also runs `all_500`, which makes every response a 500. A suite that passes anything must
kill it; if it does not the run says so and exits 1. `python -m eval.mutation.proxy --target URL
--spec PATH --plan result.json --mutant ID` serves one mutant by hand and prints its counters when
interrupted.

The proxy listens on 127.0.0.1 and sends requests to the one `--target` only (the upstream URL is
the target's origin plus the request's path and query, so `Host` and absolute-form request lines
decide nothing). It never changes a request, apart from the hop-by-hop headers and `Host`, which a
proxy owns. It does not follow redirects.

A suite that logs in with `--auth login=FILE` (or `--identity NAME=login=FILE`) works: `hermetic
run` fetches its token from `--target`, which here is the proxy, so the proxy forwards that one
request (the file's `POST` and path, under the base path) and answers it unchanged whatever the
mutant, and `all_500` included. The operation that request is gets no mutant (the run prints
`not mutated, the run's own login: ...`), so a login is never scored.

Limits, so a number is not read as more than it is:

- Only responses are mutated, so a fault in how the service handles a request is not simulated.
- A mutant changes every response of its operation that suits it. A test that creates a resource
  and then reads it back may see the two answers disagree; that kills the mutant, and is a kill by
  inconsistency of the mutation, not necessarily by a check the test meant to make.
- Tests that fail in the control are subtracted, and flaky ones are left out, so they can never
  count for or against a suite. A control of one run cannot find flakiness (a warning says so).
- A survivor can be an equivalent mutant (a test cannot tell it from the real answer), and a test
  that never reaches the mutated operation cannot kill it. Read survivors as places to look.
- `remove_auth_check` fires only if the real service answers 401 or 403 to something the suite
  sends. A service that does not enforce its security (as the petstore does not) leaves it not
  exercised.
- The response checks Hermetic adds with a spec (`--security`, on by default) are results too, and
  can kill a mutant; they count as tests here.
- A request or response body over 16 MiB is refused with a 502 or 413 and recorded in the proxy's
  errors rather than passed through.
- The login operation is not scored (unless its path has parameters: then it is still mutated,
  and only the login's own path is passed through), and a test that calls that same method and path itself is
  answered unmodified too (the proxy cannot tell the run's login from the suite's). A token
  refresh during a long run is covered the same way. An OAuth2 `--auth` login is not handled
  here: its token request goes to the spec's token URL, through the proxy like any other.
- A kill is as strong as the mutation is realistic: the mutants are generic, not faults a real
  change would introduce.

## Code coverage

`recipes/fastapi-coverage.md` shows how to feed a FastAPI service's coverage report to
`hermetic run --coverage cobertura=PATH`.

## Tests

`testpaths` in `pyproject.toml` is `tests`, so a plain `uv run pytest` does not run these. Run

```bash
uv run pytest eval/tests
```

CI runs them as a step of the `test` job. `eval` is linted and type-checked with the rest of the
repository (`ruff` `src` and `mypy` `files` in `pyproject.toml`).

## Results

Outputs go to `eval/results/`, which is gitignored except `eval/results/baselines/`. Do not
commit run histories or sheets with recorded request text.
