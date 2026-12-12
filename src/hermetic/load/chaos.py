"""Taking a container away while the service is loaded, and bringing it back.

`--chaos docker=NAME` names the one container a `restart` run may touch: the service's own, or
one it depends on. It is killed with `docker kill` (the process gets no warning, as in a crash)
before the `down` step and started with `docker start` before the first step after it. This needs
the same access to the Docker daemon that `hermetic up` does, and nothing else is ever killed.

Whatever ends the run (the budget, Ctrl-C, a fault), a container this run killed is started again
before the command returns; when that fails the error says the container is still down.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from typing import Protocol

from hermetic.load.profile import AFTER, DOWN, Step
from hermetic.logs.docker import READ_TIMEOUT_SECONDS, OutputReader, read_output
from hermetic.logs.sources import MAX_WHERE_CHARS, LogSourceError
from hermetic.text import printable

_CONTAINER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,254}$")  # never an option of `docker`
_LIMIT = 4096  # of what one `docker` command prints
_MAX_SAID_CHARS = 300
ACT_TIMEOUT_S = 15.0  # for a kill or a start, which wait for the container


class ChaosError(ValueError):
    """The container cannot be used, killed or started."""


class ChaosTarget(Protocol):
    def kill(self) -> None:
        """Stop it at once; `ChaosError` when that fails."""
        ...

    def start(self) -> None:
        """Start it again (no fault if it already runs); `ChaosError` when that fails."""
        ...


class DockerContainer:
    """One container, by name or id. It must be running, and not one Docker removes when it
    stops (`--rm`): that one could not be started again."""

    def __init__(self, container: str, reader: OutputReader = read_output) -> None:
        if not _CONTAINER.fullmatch(container):
            raise ChaosError(
                "a container name or id is letters, digits, `_`, `.` and `-`, and starts with "
                "a letter or digit"
            )
        self._container = container
        self._reader = reader
        state = self._docker(
            ["inspect", "--format", "{{.State.Running}}|{{.HostConfig.AutoRemove}}"],
            READ_TIMEOUT_SECONDS,
        )
        if state == "true|true":
            raise ChaosError(
                f"the container {container!r} is removed when it stops (--rm), so it could not "
                "be started again"
            )
        if state != "true|false":
            raise ChaosError(f"the container {container!r} is not running")

    def kill(self) -> None:
        self._docker(["kill"], ACT_TIMEOUT_S)

    def start(self) -> None:
        self._docker(["start"], ACT_TIMEOUT_S)

    def _docker(self, words: list[str], timeout: float) -> str:
        """The last line `docker <words> <container>` printed, or `ChaosError` when it failed."""
        try:
            command = ["docker", *words, self._container]
            output = self._reader(command, limit=_LIMIT, timeout=timeout)
        except LogSourceError as exc:  # the reader's own words: no docker, or it hung
            raise ChaosError(str(exc)) from None
        said = output.text.strip().splitlines()
        last = printable(said[-1])[:_MAX_SAID_CHARS] if said else f"exit code {output.returncode}"
        if output.returncode != 0:
            raise ChaosError(f"docker {words[0]} failed: {last}")
        return last.strip()


BUILTIN: dict[str, Callable[[str], ChaosTarget]] = {"docker": DockerContainer}


def load_chaos_target(value: str) -> ChaosTarget:
    """What `KIND=WHERE` names. Only `docker=NAME` exists."""
    kind, separator, where = value.partition("=")
    if not separator or not kind or not where:
        raise ChaosError("--chaos is KIND=WHERE, for example docker=api")
    if len(where) > MAX_WHERE_CHARS or not where.isprintable():  # the record shows it
        raise ChaosError(
            f"--chaos: what follows `=` must be printable and at most {MAX_WHERE_CHARS} characters"
        )
    if kind not in BUILTIN:
        raise ChaosError(f"--chaos {kind[:100]!r} is not known; there is: {', '.join(BUILTIN)}")
    return BUILTIN[kind](where)


class Chaos:
    """Kills the target before the `down` step and starts it before the first step after it.
    Times are seconds of the run, as the engine counts them."""

    def __init__(self, target: ChaosTarget, label: str, say: Callable[[str], None]) -> None:
        self._target = target
        self._label = label
        self._say = say
        self._kill: asyncio.Future[None] | None = None  # kept: a start waits for it to end
        self.kill_asked = False  # true from before the kill: one cut short may have happened
        self._start_asked = False
        self.killed_at: float | None = None
        self.started_at: float | None = None

    async def before(self, step: Step, elapsed: Callable[[], float]) -> None:
        """The engine's hook (`engine.Before`)."""
        if step.phase == DOWN:
            self.kill_asked = True  # first: a kill cut short may still have happened
            self._kill = asyncio.ensure_future(asyncio.to_thread(self._target.kill))
            await asyncio.shield(self._kill)  # cut short, it still runs to its end
            self.killed_at = elapsed()
            self._say(f"killed {self._label}")
        elif step.phase == AFTER and not self._start_asked:
            await self._start()
            self.started_at = elapsed()
            self._say(f"started {self._label} again")

    async def restore(self) -> None:
        """Start the target if this run killed it and has not started it since."""
        if self.kill_asked and self.started_at is None:
            await self._start()

    async def _start(self) -> None:
        self._start_asked = True
        assert self._kill is not None  # a start only ever follows a kill
        await asyncio.wait([self._kill])  # never overtaken by the kill it undoes
        try:
            await asyncio.to_thread(self._target.start)
        except ChaosError as exc:
            raise ChaosError(
                f"{self._label} was killed by this run and could not be started again, so it "
                f"is still down: {exc}"
            ) from None
