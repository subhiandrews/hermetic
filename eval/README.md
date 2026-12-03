# eval

Evaluation of Hermetic's test generation, with recall (does the suite find what is wrong) as the
priority. This directory is outside `src/hermetic`, so nothing in it ships in the package, the
100% coverage gate does not count it, and nothing service-specific may move into `src/hermetic`.

Phase 0 reads run histories that already exist. It makes no model call, starts no service and
costs nothing. The scripts read a copy of the history, so the original is never changed.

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
