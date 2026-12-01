# Writing a log source

A **log source** is where the service under test prints its logs: a container, a pod, a log service.
Hermetic ships one (`docker`). Anyone can add another as a separate Python package; Hermetic finds it
through an entry point and uses it with `hermetic run --logs KIND=WHERE`.

A source answers one question: which lines were printed between two instants. Hermetic does the rest
for every source: it asks once the tests are over, for each failing test's own time, and it masks,
bounds and reports what comes back. A source only reads.

## The interface

```python
from datetime import datetime

from hermetic.logs import LogLine, LogRead  # also: LogSource, LogSourceFactory, LogSourceError


class MySource:
    def __init__(self, where: str) -> None: ...  # the factory: given the text after `KIND=`

    def read(self, since: datetime, until: datetime) -> LogRead: ...
```

- The **factory** is any callable `(str) -> LogSource`. It is given what the user wrote after `KIND=`
  and is called before any test runs. Check there that the place exists and can be read, and raise if
  not: the run then stops with your message, before it costs anything.
- `read` is given two timezone-aware instants and returns a `LogRead`: the `lines` printed between
  them, oldest first, and `truncated`, true when the source left out earlier lines to stay within a
  limit of its own (a source that must cut keeps the end). It is called once per failing test, after
  the whole suite has run, for at most 200 tests of a run.
- A `LogLine` is `at` (a timezone-aware `datetime`, or `None` when the source has no time for the line,
  such as the continuation of a stack trace) and `text` (one line, without its line ending).

## An example

A source for one Kubernetes pod, read with `kubectl`:

```python
# my_logs/__init__.py
import subprocess
from datetime import UTC, datetime

from hermetic.logs import LogLine, LogRead, LogSourceError


class PodLogs:
    """`--logs kube=NAMESPACE/POD`"""

    def __init__(self, where: str) -> None:
        self._namespace, _, self._pod = where.partition("/")
        if not self._pod or self._pod.startswith("-") or self._namespace.startswith("-"):
            raise LogSourceError("expected NAMESPACE/POD")
        self._kubectl("get", "pod", self._pod, "--output", "name")  # fails now, not after the run

    def _kubectl(self, *args: str) -> str:
        done = subprocess.run(
            ["kubectl", "--namespace", self._namespace, *args],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=20,
            check=False,
        )
        if done.returncode != 0:
            raise LogSourceError(done.stderr.strip()[-300:] or "kubectl failed")
        return done.stdout

    def read(self, since: datetime, until: datetime) -> LogRead:
        stamp = since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        lines = []
        # kubectl has no "until": lines after it are returned too, and Hermetic drops them
        printed = self._kubectl("logs", self._pod, "--timestamps", f"--since-time={stamp}")
        # not splitlines(): a line may hold a carriage return of its own
        for raw in printed.rstrip("\n").split("\n"):
            time, _, text = raw.partition(" ")
            try:
                lines.append(LogLine(datetime.fromisoformat(time), text))
            except ValueError:
                lines.append(LogLine(None, raw))
        return LogRead(lines)
```

The example reads the whole window into memory to stay short; a source meant for real use bounds what
it reads (see Limits to know).

Register it in the package's `pyproject.toml`, under the `hermetic.logs` group. The name on the left is
the `KIND` users pass to `--logs`:

```toml
[project.entry-points."hermetic.logs"]
kube = "my_logs:PodLogs"
```

Install the package in the same environment as Hermetic, then:

```bash
hermetic run --target https://staging.example --logs kube=shop/api-7d9f
```

`--logs` is repeatable, so a service made of several containers or pods names each one.

## What Hermetic does for you

- **Names.** A built-in kind cannot be replaced by a plugin. An unknown kind is an error that lists the
  kinds available. `KIND:WHERE` is how the source is named in the record and the reports, so `WHERE`
  must be printable, at most 200 characters, and must not hold a secret: read a credential from the
  environment instead.
- **The window.** A test's lines are those from the start of its setup to one second after the end
  of its body, or to the start of the next test when that comes sooner; a teardown that passes is
  outside it, and one that fails moves the end. Lines whose `at` is outside that are dropped, so a source may return more than it was asked
  for; a line with no `at` is kept.
- **Masking and limits.** The run's credentials, and every one a test sent or received, are masked in
  each excerpt; control characters are escaped, except the tab; an excerpt keeps the last 200 lines and 32 KiB and
  says when lines were left out. Nothing else is masked: a log can hold secrets Hermetic has never seen.
- **Trace ids.** Every request a test sends carries a W3C `traceparent` header with the test's trace
  id. A line whose text holds the id of a test of the run (32 hex digits, in any case) is marked with
  that test in the excerpt; the marks are made after masking and cutting, by Hermetic, so a source
  only returns the lines as printed. Marks choose nothing: the lines are those of the window either
  way.
- **Failing.** If `read` raises, the run goes on: that test carries the first 300 characters of the
  error in place of the lines, the source is not asked again for the tests after it (so one that
  hangs costs its timeout once), and the exit code is what the tests decided. The error is masked
  like a line before it is cut, so do not shorten a message that quotes the service yourself.

## Testing a source

Call the factory and `read` directly with two `datetime`s; no Hermetic process is needed. Hermetic's own
tests for the Docker source (`tests/unit/test_logs.py`) put a fake in place of the command, and
`tests/integration/test_logs_docker.py` reads a real container.

## Limits to know

- **Bound what you read.** `read` is synchronous and Hermetic sets no timeout or size limit on it: a
  source that calls a command or a network service should set both, or one chatty service delays the
  end of `hermetic run` or fills memory. The Docker source keeps the last 1 MiB of a window and stops after 10 seconds per read.
- **Clocks.** The window is taken from the clock of the machine that runs Hermetic. If the lines are
  stamped by another machine, a difference between the two shifts every window.
- **Time decides, a trace id only marks.** A line is given to a test because of when it was stamped.
  Output the service wrote late, or that a background job wrote meanwhile, can land on a neighbouring
  test; where the service logs the trace id, such a line is at least marked with the test it belongs
  to.
