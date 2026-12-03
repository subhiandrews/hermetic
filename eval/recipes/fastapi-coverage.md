# Recipe: code coverage of a FastAPI service for `hermetic run`

Goal: while a suite runs against a FastAPI service in a container, have the service write a
Cobertura XML report that `hermetic run --coverage cobertura=PATH` records with the run.

This is a recipe, not a tested part of Hermetic: nothing in CI starts it. What Hermetic does with
the file is in [`docs/writing-coverage-sources.md`](../../docs/writing-coverage-sources.md); read
its "Limits to know" first, because they shape every step below.

## What Hermetic does and does not do

- It starts nothing in the service and does not ask it for a report. It reads the file named in
  `PATH` once, after the last test (`collect`).
- It notes the file's size and modification time before the first test and refuses a report that
  has not changed since, so a file left by an earlier run is not mistaken for this one's. Delete
  the old file before the run.
- coverage.py normally writes its data when the process exits, which is after `hermetic run` has
  finished reading. So the service must write the XML *during* the run. The wrapper below does
  that on `SIGUSR1`, and a loop on the host sends the signal.
- The number is for the whole process since it started (startup and any earlier traffic
  included) and says only that lines ran, not that a test checked them.

## 1. A wrapper that dumps a report on demand

`cov_serve.py`, copied into the image next to the app (the package is `app` in this sketch, and
`coverage` must be installed in the image):

```python
import signal

import coverage
import uvicorn

cov = coverage.Coverage(data_file="/cov/.coverage", branch=True, source=["app"])
cov.start()


def dump(signum, frame):
    cov.stop()
    cov.save()
    cov.xml_report(outfile="/cov/coverage.xml")
    cov.start()


signal.signal(signal.SIGUSR1, dump)
uvicorn.run("app.main:app", host="0.0.0.0", port=8000)
```

Start the container with `python cov_serve.py` as its command and a host directory mounted at
`/cov`, for example `-v "$PWD/cov:/cov"`. The report then appears on the host at
`./cov/coverage.xml`.

## 2. Run the suite

```bash
rm -f cov/coverage.xml
( while true; do docker kill -s USR1 api >/dev/null; sleep 1; done ) &
dumper=$!

hermetic run --target http://localhost:8000 \
  --coverage cobertura=./cov/coverage.xml

kill "$dumper"
```

(`api` is the container's name; the other options of `hermetic run` are as for any run.)

## What to expect, and where this falls short

- The report is as fresh as the last signal. Lines run by the final tests may be missing if the
  last dump came before them; send one more `docker kill -s USR1 api` and wait a moment before the
  suite ends if that matters.
- If `collect` finds no file, an unchanged file, or one it cannot read, the run still finishes
  and records the reason in `code_coverage.error`; the reports show "Not collected".
- Whether stopping and restarting coverage inside a signal handler is safe for your server
  (threads, workers) is not checked here. With several worker processes only one writes the file.
- The figures are recorded on the run as `code_coverage`. `eval/phase0.py` does not report them.
