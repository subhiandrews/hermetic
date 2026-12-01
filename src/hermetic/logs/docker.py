"""The `docker` log source: what a container printed, read with `docker logs`.

Docker is reached through `OutputReader`, so tests use a fake and never need a daemon. Reading
logs changes nothing, but it needs the same access to the Docker daemon that `hermetic up` does.
"""

from __future__ import annotations

import re
import subprocess
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import IO, Protocol, cast

from hermetic.logs.sources import LogLine, LogRead, LogSourceError
from hermetic.provision.validate import printable

READ_TIMEOUT_SECONDS = 10.0
MAX_READ_BYTES = 1024 * 1024  # the end of one window that is kept, whatever the service printed
_CHUNK_BYTES = 64 * 1024
_MAX_SAID_CHARS = 300  # of Docker's own words, where nothing a container printed is among them
# A name or an id, as Docker allows them. It never starts with `-`, so it cannot be an option.
_CONTAINER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,254}$")


@dataclass(frozen=True)
class Output:
    returncode: int
    text: str  # standard output and standard error, in the order they were written
    truncated: bool  # more was printed than the limit: `text` is the end of it


class OutputReader(Protocol):
    def __call__(self, argv: Sequence[str], *, limit: int, timeout: float) -> Output: ...


def read_output(argv: Sequence[str], *, limit: int, timeout: float) -> Output:
    """Run a fixed argument list, never through a shell, and keep its last `limit` bytes.

    The end is kept because what went wrong is usually printed last. Memory is bounded by the
    limit however much is printed, and the command is stopped at the timeout, so neither a
    container that printed gigabytes nor a daemon that hangs can hold the run.
    """
    try:
        process = subprocess.Popen(
            list(argv),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
    except FileNotFoundError as exc:
        raise LogSourceError("docker is not installed or not on PATH") from exc
    except OSError as exc:  # not executable, and the like
        raise LogSourceError(f"cannot run docker: {exc.strerror or exc}") from exc
    expired = threading.Event()

    def expire() -> None:
        expired.set()
        process.kill()

    timer = threading.Timer(timeout, expire)
    timer.start()
    try:
        with process:
            stream = cast(IO[bytes], process.stdout)  # a pipe was asked for
            tail = bytearray()
            truncated = False
            while chunk := stream.read(_CHUNK_BYTES):
                tail += chunk
                if len(tail) > limit:
                    truncated = True
                    del tail[
                        :-limit
                    ]  # in place: a copy per chunk would cost far more than the read
    finally:
        timer.cancel()
    if expired.is_set():
        raise LogSourceError(f"docker did not finish within {timeout:.0f} seconds")
    return Output(process.returncode, tail.decode("utf-8", errors="replace"), truncated)


def _said(output: Output) -> str:
    """The last line Docker printed, whole: where it says what went wrong.

    Not cut and not made printable here. After a failed `docker logs` it can be a line of the
    container's own, so whoever shows it masks the run's credentials first and cuts after; a
    cut made here could leave half a credential that no longer matches.
    """
    lines = output.text.strip().splitlines()
    return lines[-1].strip() if lines else f"exit code {output.returncode}"


def _stamp(instant: datetime) -> str:
    return instant.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _line(raw: str) -> LogLine:
    """Split the time `docker logs --timestamps` puts first from what the container printed."""
    stamp, _, text = raw.partition(" ")
    try:
        at = datetime.fromisoformat(stamp)
    except ValueError:
        return LogLine(None, raw)
    if at.tzinfo is None:  # a line that only starts with something like a date
        return LogLine(None, raw)
    return LogLine(at, text)


class DockerLogs:
    """Reads one container, by name or id. The container must exist when the run starts."""

    def __init__(self, container: str, reader: OutputReader = read_output) -> None:
        if not _CONTAINER.fullmatch(container):
            raise LogSourceError(
                "a container name or id is letters, digits, `_`, `.` and `-`, and starts with "
                "a letter or digit"
            )
        self._container = container
        self._reader = reader
        found = reader(
            ["docker", "container", "inspect", "--format", "{{.Id}}", container],
            limit=MAX_READ_BYTES,
            timeout=READ_TIMEOUT_SECONDS,
        )
        if found.returncode != 0:
            # `inspect` printed only Docker's words, and this goes to the terminal as it is.
            said = printable(_said(found))[:_MAX_SAID_CHARS]
            raise LogSourceError(f"docker has no container {container!r}: {said}")

    def read(self, since: datetime, until: datetime) -> LogRead:
        # No `--tail`: the read is bounded by time and size instead. Docker 24 with the
        # json-file driver takes the last lines of the whole log before it looks at the times
        # (an early window read with `--tail 2` came back empty), so a test that failed early
        # in a long run would get nothing.
        output = self._reader(
            [
                "docker",
                "logs",
                "--timestamps",
                "--since",
                _stamp(since),
                "--until",
                _stamp(until),
                self._container,
            ],
            limit=MAX_READ_BYTES,
            timeout=READ_TIMEOUT_SECONDS,
        )
        if output.returncode != 0:
            raise LogSourceError(f"docker logs failed: {_said(output)}")
        # Docker ends every line with a line feed. `splitlines` would also break a line at a
        # carriage return or a form feed the container printed (a progress bar), and the pieces
        # would lose their time.
        raw = output.text.removesuffix("\n").split("\n") if output.text else []
        if output.truncated:
            raw = raw[1:]  # the first line kept starts in its middle
        return LogRead([_line(line) for line in raw], truncated=output.truncated)
