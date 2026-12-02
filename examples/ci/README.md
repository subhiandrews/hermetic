# Running Hermetic in CI

Two GitHub Actions workflows to copy into the repository that holds your suites. Which one
depends on where a suite lives (see "Where a suite lives" and "Running in CI" in
[docs/architecture.md](../../docs/architecture.md)).

| File | The suite lives | What it does |
| --- | --- | --- |
| [`colocated.yml`](colocated.yml) | in the service's own repository | On every pull request: checks the suite against the spec and runs it. When the suite is out of date: writes the tests and opens a pull request into that pull request's branch. |
| [`central.yml`](central.yml) | in a repository kept for tests | When a service's CI says its spec changed: checks the service out beside the suites, writes the tests and opens a pull request in the tests repository. |

These are templates. Hermetic's own CI does not run them, so read each line marked "yours"
before relying on one.

What they need:

- A committed `hermetic.toml` at the repository root, so no command needs options.
- For the job that writes tests: `ANTHROPIC_API_KEY` as a secret, and the repository setting
  that lets GitHub Actions create pull requests. A pull request opened with the workflow's own
  token does not start other workflows; use a fine-grained token in `HERMETIC_GITHUB_TOKEN` if
  the proposed tests should be checked by CI before a person reads them.
- For the job that runs tests: a way to start the service on the runner, and a test credential
  when the spec declares security.
