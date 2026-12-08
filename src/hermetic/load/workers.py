"""Sending from several processes, because one Python process cannot send very fast.

The workers only send. Each takes a share of every step's rate and of the concurrency, and gives
back its raw figures; the parent adds them up and decides what to run next. They talk over a pipe,
one message each way per step. The parent alone hears Ctrl-C and its budget, and tells them to
stop; a worker whose parent has gone stops by itself. What a worker needs, the credentials
included, goes to it over that pipe and is never on a command line.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import multiprocessing
import signal
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from multiprocessing.connection import Connection
from typing import Any, NamedTuple, Protocol

import httpx

from hermetic.contract.load import LoadSLO
from hermetic.contract.record import Exchange
from hermetic.execute.auth import Auth, AuthError
from hermetic.execute.canary import CanaryOperation
from hermetic.load.engine import Collected, Kept, MonotonicClock, Shard
from hermetic.load.profile import Step
from hermetic.load.sender import Sender
from hermetic.load.series import Tally

PER_WORKER_RPS = 800  # well under what one process has sent, so each keeps its schedule
AUTO_MAX = 8  # workers chosen without being asked
MAX_WORKERS = 32
STARTUP_S = 5.0  # left in the budget for the workers to start
READY_LIMIT_S = 60.0
GRACE_S = 15.0  # how long past what it was asked to do a worker is waited for
EXIT_S = 5.0  # how long a worker that has answered, or never will, has to end by itself
POLL_S = 0.005


class WorkerError(ValueError):
    """A worker could not start, or stopped answering. Holds no credential value."""


def workers_for(max_rps: float, max_concurrency: int, cpus: int) -> int:
    """How many processes a run uses when none is asked for: one, until the top rate needs more,
    and never so many that there is no CPU left or a worker has no request of its own."""
    wanted = math.ceil(max_rps / PER_WORKER_RPS)
    return max(1, min(wanted, AUTO_MAX, cpus - 1, max_concurrency))


@dataclass(frozen=True)
class Job:
    """What one worker is to send."""

    operations: list[CanaryOperation]
    target: str
    auth: Auth
    slo: LoadSLO
    max_concurrency: int
    shares: int
    part: int


def jobs_for(
    operations: list[CanaryOperation],
    target: str,
    auth: Auth,
    slo: LoadSLO,
    max_concurrency: int,
    workers: int,
) -> list[Job]:
    """One job a worker; the concurrency is divided among them exactly."""
    each, over = divmod(max_concurrency, workers)
    return [
        Job(operations, target, auth, slo, each + (part < over), workers, part)
        for part in range(workers)
    ]


@dataclass(frozen=True)
class _Held:
    """An exchange already built, where `Reply` wants something that builds one: what builds it
    cannot be sent between processes."""

    exchange: Exchange

    def __call__(self) -> Exchange:
        return self.exchange


def _portable(collected: Collected, sender: Sender) -> Collected:
    def ready(kept: Kept) -> Kept:
        exchange = sender.remask(kept.reply.exchange())  # with every credential this one saw
        return kept._replace(reply=kept.reply._replace(exchange=_Held(exchange)))

    return Collected(
        collected.seconds,
        [ready(kept) for kept in collected.failures],
        None if collected.slowest is None else ready(collected.slowest),
        sender.login_problem,
    )


async def _receive(pipe: Connection) -> tuple[str, Any]:
    while not pipe.poll(0):  # looked at, not waited on, so that it can be cancelled
        await asyncio.sleep(POLL_S)
    kind, value = pipe.recv()
    return kind, value


async def _serve(pipe: Connection, job: Job, transport: httpx.AsyncBaseTransport | None) -> None:
    async with Sender(
        job.operations,
        job.target,
        job.auth,
        max_concurrency=job.max_concurrency,
        transport=transport,
    ) as sender:
        pipe.send(("ready", None))
        kind, origin = await _receive(pipe)
        if kind != "go":
            return
        shard = Shard(
            sender,
            slo=job.slo,
            max_concurrency=job.max_concurrency,
            clock=MonotonicClock(),  # one clock for every process of the machine
            shares=job.shares,
            part=job.part,
            origin=origin,
        )
        kind, value = await _receive(pipe)
        while kind != "stop":
            running: asyncio.Future[Any] = asyncio.ensure_future(
                shard.run_step(*value) if kind == "step" else shard.drain(value)
            )
            word = asyncio.create_task(_receive(pipe))  # only "stop" comes while working
            done, _ = await asyncio.wait({running, word}, return_when=asyncio.FIRST_COMPLETED)
            if running in done:
                pipe.send((kind, running.result()))
            else:
                running.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await running
            kind, value = await word
        pipe.send(("closed", _portable(await shard.close(), sender)))


def work(pipe: Connection, job: Job, transport: httpx.AsyncBaseTransport | None = None) -> None:
    """One worker, from start to end."""
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGINT, signal.SIG_IGN)  # the parent says when to stop
    try:
        asyncio.run(_serve(pipe, job, transport))
    except (EOFError, BrokenPipeError):  # the parent has gone
        pass
    except Exception as fault:
        why = str(fault) if isinstance(fault, AuthError) else type(fault).__name__
        with contextlib.suppress(OSError):
            pipe.send(("failed", why))
    finally:
        pipe.close()


class Process(Protocol):
    def join(self, timeout: float | None = None) -> None: ...

    def is_alive(self) -> bool: ...

    def terminate(self) -> None: ...


class Link(NamedTuple):
    pipe: Connection
    process: Process


Launch = Callable[[Job], Link]


def launch_process(job: Job) -> Link:
    """A worker as a new process: spawned, so it inherits no thread or connection."""
    context = multiprocessing.get_context("spawn")
    here, there = context.Pipe()
    process = context.Process(target=work, args=(there, job), daemon=True)
    process.start()
    there.close()
    return Link(here, process)


class Workers:
    """The `engine.Fleet` of several workers."""

    def __init__(self, launch: Launch = launch_process) -> None:
        self._launch = launch
        self._links: list[Link] = []

    async def open(self, jobs: Sequence[Job], limit_s: float = READY_LIMIT_S) -> None:
        """Start a worker for each job and wait until all can send, `limit_s` for all of them
        together; `WorkerError` if one cannot."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + min(limit_s, READY_LIMIT_S)
        try:
            for job in jobs:
                self._links.append(self._launch(job))
            for link in self._links:
                await self._expect(link, "ready", max(0.0, deadline - loop.time()))
        except BaseException:
            await self.close()
            raise

    def go(self, origin: float) -> None:
        """The clock reading every worker counts its seconds from."""
        self._tell("go", origin)

    async def run_step(self, index: int, step: Step) -> list[Tally]:
        self._tell("step", (index, step))
        return [await self._expect(link, "step", step.seconds + GRACE_S) for link in self._links]

    async def drain(self, left_s: float) -> None:
        self._tell("drain", left_s)
        for link in self._links:
            await self._expect(link, "drain", max(0.0, left_s) + GRACE_S)

    async def close(self) -> list[Collected]:
        """Stop the workers and take what they saw; one that has died gives nothing. They are
        waited for together, and one that will not end is ended."""
        links, self._links = self._links, []
        for link in links:
            with contextlib.suppress(OSError):
                link.pipe.send(("stop", None))
        answers = await asyncio.gather(*(self._finish(link) for link in links))
        return [answer for answer in answers if answer is not None]

    async def _finish(self, link: Link) -> Collected | None:
        collected: Collected | None = None
        # A worker that never started closes the pipe without a word.
        with contextlib.suppress(TimeoutError, EOFError, OSError):
            async with asyncio.timeout(GRACE_S):
                kind, value = await _receive(link.pipe)
                while kind not in ("closed", "failed"):  # an answer that came too late
                    kind, value = await _receive(link.pipe)
            if kind == "closed":
                collected = value
        link.pipe.close()
        await asyncio.to_thread(link.process.join, EXIT_S)  # not to hold up the others
        if link.process.is_alive():
            link.process.terminate()
        return collected

    def _tell(self, kind: str, value: object) -> None:
        for link in self._links:
            try:
                link.pipe.send((kind, value))
            except OSError:
                raise WorkerError("a load worker stopped unexpectedly") from None

    async def _expect(self, link: Link, kind: str, limit_s: float) -> Any:
        try:
            async with asyncio.timeout(limit_s):
                got, value = await _receive(link.pipe)
        except TimeoutError:
            why = "could not start in time" if kind == "ready" else "stopped answering"
            raise WorkerError(f"a load worker {why}") from None
        except (EOFError, OSError):  # not slow but gone: a crash
            raise WorkerError("a load worker exited unexpectedly") from None
        if got != kind:
            raise WorkerError(f"a load worker failed: {value}")
        return value
