# Writing a coverage source

A **coverage source** is where Hermetic reads how much of the service's own code ran while the tests
did. Hermetic ships readers for three standard report files (`lcov`, `cobertura`, `jacoco`). Anyone can
add another as a separate Python package, for example one that copies a report out of a container;
Hermetic finds it through an entry point and uses it with `hermetic run --coverage KIND=WHERE`.

What a source reports is **that code ran, not that anything checked what it did**. Hermetic shows it
that way in every report and does not use it to judge a test.

A source answers one question: how many lines (and, if it can say, branches) of the service were
executed during the run. Hermetic does the rest for every source: it calls it at the right moments,
bounds and escapes what comes back, records it with the run and shows it. A source only reads.

## The interface

```python
from hermetic.coverage import (
    CodeCoverage,
    FileCoverage,
)  # also: CoverageSource, CoverageSourceFactory, CoverageSourceError


class MySource:
    def __init__(self, where: str) -> None: ...  # the factory: given the text after `KIND=`

    def begin(self) -> None: ...

    def collect(self) -> CodeCoverage: ...
```

- The **factory** is any callable `(str) -> CoverageSource`. It is given what the user wrote after
  `KIND=` and is called before any test runs, before the history is opened and before any paid step.
  Check there that the place makes sense, and raise if not: the run then stops with your message
  (exit code 2). Do not require the report to exist yet: the service usually writes it at the end.
- `begin()` is called once, before the first test. Use it to reset what the service counts if you
  can, or to note the state of the place so `collect` can tell a fresh report from an old one.
- `collect()` is called once, after the last test, and returns a `CodeCoverage`: `lines_covered` of
  `lines_total`, `branches_covered` of `branches_total` (both `None` when the report has no branches),
  `tool` (what wrote the report, as it names itself), and optionally `files`, a list of `FileCoverage`
  (`path`, `lines_covered`, `lines_total`). Set `source` to anything; Hermetic replaces it with
  `KIND:WHERE`. Counts that cannot be (more covered than total, a negative) are refused when you build
  the model.

## An example

A source that copies an lcov file out of a container with `docker cp`, then reads it with Hermetic's own
reader:

```python
# my_coverage/__init__.py
import subprocess
import tempfile
from pathlib import Path

from hermetic.coverage import CodeCoverage, CoverageSourceError
from hermetic.coverage.reports import LcovReport


class ContainerLcov:
    """`--coverage docker-lcov=CONTAINER:/path/in/container/lcov.info`"""

    def __init__(self, where: str) -> None:
        self._container, _, self._path = where.partition(":")
        if not self._container or self._container.startswith("-") or not self._path.startswith("/"):
            raise CoverageSourceError("expected CONTAINER:/ABSOLUTE/PATH")
        self._dir = Path(tempfile.mkdtemp(prefix="hermetic-cov-"))
        self._reader = LcovReport(str(self._dir / "lcov.info"))

    def begin(self) -> None:
        self._reader.begin()

    def collect(self) -> CodeCoverage:
        done = subprocess.run(
            ["docker", "cp", f"{self._container}:{self._path}", str(self._dir / "lcov.info")],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=30,
            check=False,
        )
        if done.returncode != 0:
            raise CoverageSourceError(done.stderr.strip()[-300:] or "docker cp failed")
        return self._reader.collect()
```

Register it in the package's `pyproject.toml`, under the `hermetic.coverage` group. The name on the left
is the `KIND` users pass to `--coverage`:

```toml
[project.entry-points."hermetic.coverage"]
docker-lcov = "my_coverage:ContainerLcov"
```

Install the package in the same environment as Hermetic, then:

```bash
hermetic run --target https://staging.example --coverage docker-lcov=api:/app/coverage/lcov.info
```

The built-in kinds, for a report in a file on the machine that runs Hermetic:

| Kind | Reads | Typical way to get one |
| --- | --- | --- |
| `lcov=PATH` | an lcov tracefile | `c8 report --reporter=lcovonly`, `nyc`, `coverage lcov` |
| `cobertura=PATH` | Cobertura XML | `coverage xml` (coverage.py), `c8 report --reporter=cobertura` |
| `jacoco=PATH` | JaCoCo XML | the JaCoCo agent's report task (Gradle `jacocoTestReport`, Maven `jacoco:report`) |

They are in `hermetic.coverage.reports` if you want to reuse one, as above.

## What Hermetic does for you

- **Names.** A built-in kind cannot be replaced by a plugin. An unknown kind is an error that lists the
  kinds available. `KIND:WHERE` is how the source is named in the record and the reports, so `WHERE`
  must be printable, at most 200 characters, and must not hold a secret: read a credential from the
  environment instead. A run has one source.
- **Never losing the run.** Coverage is informational. If `begin` or `collect` raises, whatever it
  raises (it need not be a `CoverageSourceError`), the run goes on: the exception is logged as a warning,
  its text is masked with the run's credentials, escaped and cut to 300 characters, and recorded on the
  run (`code_coverage.error`), and the reports say "Not collected". A source that failed in `begin` is
  not asked to `collect`. The exit code is what the tests decided. Masking covers the run's configured
  credentials and every token a login received, as of the moment the source speaks; it does not cover
  values a test only learned from a response, which log sources do mask. A source must not quote
  service output into its `error`, `tool` or file names.
- **Bounds.** What `collect` returns must be a `CodeCoverage` (anything else is recorded as a failure).
  The run names the source itself, escapes the tool name and file names, cuts them (100 and 200
  characters), orders the files by lines left unexecuted and keeps 50 of them, counting the rest in
  `files_omitted`.

## Testing a source

Call the factory, `begin()` and `collect()` directly; no Hermetic process is needed. Hermetic's own tests
for the built-in readers are in `tests/unit/test_coverage_reports.py`, and `tests/unit/test_coverage_sources.py`
and `tests/unit/test_code_coverage_in_a_run.py` show a fake source in place of a real one.

## Limits to know

- **The service must write the report.** Hermetic starts nothing in the service. Many coverage tools
  write their report only when the process exits or is signalled, so a report may not exist when
  `collect` is called; the source (or whatever starts the service) has to ask for it, or the run records
  "Not collected".
- **A source runs in the Hermetic process** with its permissions, and nothing bounds the time `begin` or
  `collect` takes. A source that calls a command or a network service should set a timeout and a size
  limit, or it delays the end of `hermetic run` or fills memory. The built-in readers refuse a file over
  32 MiB, and refuse an XML report that declares an entity or a DOCTYPE with an internal subset (a bare DOCTYPE naming an
  external DTD, as JaCoCo and Cobertura write, is read, and the DTD is never fetched); a source that parses XML itself
  should do the same, or use a parser that cannot expand entities.
- **A whole-process total.** A report does not say which test ran a line, and it counts everything since
  the service started unless `begin` could reset it. The built-in readers cannot reset a file, so
  startup and earlier traffic are in the numbers.
- **Stale files.** The built-in readers refuse a report whose size and modification time are the same at
  `collect` as at `begin`, so one left by an earlier run is not mistaken for this run's. They open the
  file once, refusing a symbolic link as the last part of the path and not waiting on a pipe, and check
  and read that one descriptor, so a link or pipe put at the path is refused, never read. A symbolic
  link in a parent directory of the path is followed, as it is for any path you give Hermetic. A source of
  your own should do something comparable.
