"""What the service under load uses while it runs: memory, CPU and processes.

A source is a plugin of the `hermetic.metrics` group, named on the command line as `KIND=WHERE`,
as log sources are. `docker=NAME` reads one container with `docker stats`, which changes nothing
but needs the same access to the Docker daemon that `hermetic up` does. A reading that fails is
left out of the samples and counted; it never ends a load run.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from importlib.metadata import entry_points
from typing import Protocol

from hermetic.logs.docker import READ_TIMEOUT_SECONDS, OutputReader, read_output
from hermetic.logs.sources import MAX_WHERE_CHARS, LogSourceError
from hermetic.provision.validate import printable

GROUP = "hermetic.metrics"
MEMORY, CPU, PROCESSES = "memory_bytes", "cpu_percent", "processes"
_CONTAINER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,254}$")  # never an option of `docker`
_LIMIT = 4096  # of what `docker stats` prints for one container
_MAX_SAID_CHARS = 300
_UNITS = {
    "B": 1,
    "kB": 1000,
    "KB": 1000,
    "MB": 1000**2,
    "GB": 1000**3,
    "TB": 1000**4,
    "KiB": 1024,
    "MiB": 1024**2,
    "GiB": 1024**3,
    "TiB": 1024**4,
}
_AMOUNT = re.compile(r"\s*([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]+)")


class MetricSourceError(ValueError):
    """A source cannot be used or read."""


class MetricSource(Protocol):
    def sample(self) -> dict[str, float]:
        """The values now, by name; `MetricSourceError` when they cannot be read."""
        ...


MetricSourceFactory = Callable[[str], MetricSource]


class DockerStats:
    """One container, by name or id. It must be running when the load starts."""

    def __init__(self, container: str, reader: OutputReader = read_output) -> None:
        if not _CONTAINER.fullmatch(container):
            raise MetricSourceError(
                "a container name or id is letters, digits, `_`, `.` and `-`, and starts with "
                "a letter or digit"
            )
        self._container = container
        self._reader = reader
        self.sample()  # found out before the load, not after

    def sample(self) -> dict[str, float]:
        command = ["docker", "stats", "--no-stream", "--format"]
        command += ["{{.MemUsage}}|{{.CPUPerc}}|{{.PIDs}}", self._container]
        try:
            output = self._reader(command, limit=_LIMIT, timeout=READ_TIMEOUT_SECONDS)
        except LogSourceError as exc:  # the reader's own words: no docker, or it hung
            raise MetricSourceError(str(exc)) from None
        said = output.text.strip().splitlines()
        last = printable(said[-1])[:_MAX_SAID_CHARS] if said else f"exit code {output.returncode}"
        if output.returncode != 0:
            raise MetricSourceError(f"docker stats failed: {last}")
        try:
            memory, cpu, processes = last.split("|")
            amount = _AMOUNT.match(memory)
            if amount is None:
                raise ValueError(memory)
            values = {
                MEMORY: float(amount[1]) * _UNITS[amount[2]],
                CPU: float(cpu.strip().rstrip("%")),
                PROCESSES: float(processes),
            }
        except (ValueError, KeyError):
            raise MetricSourceError(f"docker stats printed what cannot be read: {last}") from None
        if values[MEMORY] <= 0:  # what a stopped container reads as
            raise MetricSourceError(f"the container {self._container!r} is not running")
        return values


BUILTIN: dict[str, MetricSourceFactory] = {"docker": DockerStats}


def _said(fault: Exception) -> str:
    return printable(str(fault))[:_MAX_SAID_CHARS]


def load_metric_source(value: str) -> MetricSource:
    """The source `KIND=WHERE` names. Only the plugin asked for is loaded, and whatever it does
    wrong is a `MetricSourceError`, as for a log source."""
    kind, separator, where = value.partition("=")
    if not separator or not kind or not where:
        raise MetricSourceError("--metrics is KIND=WHERE, for example docker=api")
    # The record shows it, so it is kept short and on one line.
    if len(where) > MAX_WHERE_CHARS or not where.isprintable():
        raise MetricSourceError(
            f"--metrics: what follows `=` must be printable and at most {MAX_WHERE_CHARS} "
            "characters"
        )
    third_party = {entry.name: entry for entry in entry_points(group=GROUP)}
    if kind in BUILTIN:
        factory = BUILTIN[kind]
    elif kind in third_party:
        try:
            factory = third_party[kind].load()
        except Exception as fault:  # a plugin can fail in any way at import time
            raise MetricSourceError(
                f"metrics source {kind!r} failed to load: {_said(fault)}"
            ) from fault
    else:
        known = ", ".join(sorted({*BUILTIN, *third_party}))
        raise MetricSourceError(f"no metrics source {kind[:100]!r}; there are: {known}")
    try:
        return factory(where)
    except MetricSourceError:
        raise
    except Exception as fault:  # a third-party factory can fail in any way
        raise MetricSourceError(
            f"metrics source {kind!r} could not be created: {_said(fault)}"
        ) from fault
