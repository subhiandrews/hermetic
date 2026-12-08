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
from hermetic.logs.sources import LogSourceError
from hermetic.provision.validate import printable

GROUP = "hermetic.metrics"
MEMORY, CPU, PROCESSES = "memory_bytes", "cpu_percent", "processes"
_CONTAINER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,254}$")  # never an option of `docker`
_LIMIT = 4096  # of what `docker stats` prints for one container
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
        last = printable(said[-1])[:300] if said else f"exit code {output.returncode}"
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


def load_metric_source(value: str) -> MetricSource:
    """The source `KIND=WHERE` names."""
    kind, separator, where = value.partition("=")
    if not separator or not kind or not where:
        raise MetricSourceError(f"--metrics is KIND=WHERE, for example docker=api: {value!r}")
    factories = dict(BUILTIN)
    for entry in entry_points(group=GROUP):
        if entry.name not in factories:
            factories[entry.name] = entry.load()
    if kind not in factories:
        raise MetricSourceError(
            f"no metrics source {kind!r}; there are: {', '.join(sorted(factories))}"
        )
    return factories[kind](where)
