"""Volume: reading the lists a service already holds, page by page, and writing nothing.

`hermetic load --profile volume` sends the spec's safe reads one at a time. A read whose spec
gives it a paging parameter (an integer query parameter named like `page`, `offset` or `skip`,
with one named like `limit` or `per_page` for the size) is followed from its first page until a
page comes back empty or shorter than the first, the service says there is no such page, or its
share of the time box runs out. Every other read is sent once, to see how much one answer holds.

What is looked for: a page that fails, pages that get slower the deeper they are, a page over the
latency limit, a parameter that changes nothing, items that come back on more than one page, a
page larger than was asked for, and a list with no paging that answers with a great deal. A cursor
or a `Link` header is not followed: only what the spec's parameters say can be asked is asked.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import statistics
from collections.abc import Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal, Protocol

from hermetic.contract.load import MAX_EXEMPLARS, MAX_TEXT, MAX_TITLE, LoadFinding, LoadSLO
from hermetic.contract.record import MAX_CANARY_TEXT
from hermetic.execute.canary import CanaryOperation
from hermetic.ingest import ServiceModel
from hermetic.ingest.models import Operation, Parameter
from hermetic.load.engine import Clock, Kept
from hermetic.load.sender import Fetched
from hermetic.load.series import Recorder, error_class
from hermetic.text import printable

_logger = logging.getLogger(__name__)

VOLUME = "volume"  # the profile's shape, and the kind of its record
MAX_PAGE_BYTES = 16 * 1024 * 1024  # of one answer that is read; a larger one is only measured
MAX_SEEN = 200_000  # items remembered, to know one that comes back
UNPAGED_ITEMS = 1000  # in one answer of a list with no paging: worth a finding
UNPAGED_BYTES = 1024 * 1024
MIN_DEPTH = 6  # pages, before the first third is compared with the last
SLOWER = 2.0  # times the first pages' latency, and
SLOWER_MS = 100.0  # this much more: the last pages are slower
_NOTED = 20  # paged operations named one by one
_LIST_DEPTH = 2  # how far inside an answer its list is looked for: `{"data": {"items": [...]}}`

# Names are compared in lower case, letters and digits only: `per_page`, `perPage`, `per-page`.
_WORD = re.compile(r"[^a-z0-9]")
OFFSETS = frozenset({"offset", "skip"})
PAGES = frozenset({"page", "pagenumber", "pageno", "pagenum", "pageindex"})
SIZES = frozenset({"limit", "pagesize", "perpage", "size", "take", "top", "count", "maxresults"})

# How a walk ended. Only what shows the end of a list is END; `UNFINISHED` makes a run partial.
END = "end"  # an empty or short page, no such page, or a 4xx after one short page
CUT = "cut"  # its time ran out, or the run was stopped
ERROR = "error"
IGNORED = "ignored"  # the next page was the same page
REFUSED = "refused"  # the first page was not answered with success
NO_LIST = "no_list"  # the answer holds no list that could be read
STOPPED = "stopped"  # a later page was refused with a status that does not say the list ended
UNREAD = "unread"  # an answer was not held, or a later one is not JSON
UNFINISHED = frozenset({CUT, STOPPED, UNREAD})
PAST_THE_END = frozenset({404, 410, 416})  # statuses that say there is no such page
_HOW = {
    END: "read to the end",
    CUT: "not read to its end: the time ran out",
    ERROR: "stopped at a page that failed",
    IGNORED: "stopped: the paging parameter changed nothing",
    NO_LIST: "not paged: its answer holds no list that could be read",
    UNREAD: "not read to its end: an answer was too large, compressed or not JSON",
}


class Fetch(Protocol):
    """`Sender.fetch`."""

    def __call__(self, operation: CanaryOperation, *, keep: int) -> Awaitable[Fetched]: ...


@dataclass(frozen=True)
class Paging:
    """How the spec lets a list be paged."""

    position: str  # the query parameter that moves through the list
    by: Literal["page", "offset"]
    start: int
    size_name: str | None = None
    size: int | None = None  # what is asked for; None: the service's own


@dataclass
class Walk:
    """What reading one operation showed."""

    operation: str
    paging: Paging | None
    pages: int = 0  # read with a list in them
    items: int = 0
    largest: int = 0  # bytes of the largest answer
    ended: str = CUT
    latencies: list[float] = field(default_factory=list)  # of each page, in ms
    repeated: int = 0  # items seen on an earlier page
    failed: tuple[int, str, int] | None = None  # (position, error class, second of the run)
    same: tuple[int, int] | None = None  # two positions that gave one page
    oversized: tuple[int, int] | None = None  # (asked for, came back)
    refused: tuple[int, int | None] | None = None  # (position, the status that was no success)


@dataclass
class Outcome:
    walks: list[Walk] = field(default_factory=list)
    recorder: Recorder = field(default_factory=Recorder)
    kept: list[Kept] = field(default_factory=list)
    stopped_because: str = "completed"
    partial: bool = False
    elapsed_s: float = 0


def _integer(schema: object) -> bool:
    kind = schema.get("type") if isinstance(schema, dict) else None
    return kind == "integer" or (isinstance(kind, list) and "integer" in kind)


def _stated(parameter: Parameter, sent: CanaryOperation, keys: Sequence[str]) -> int | None:
    """The whole number the run's own request, or the spec under one of `keys`, gives it."""
    text = sent.query.get(parameter.name, "")
    if text.isascii() and text.isdigit():
        return int(text)
    schema = parameter.json_schema
    assert isinstance(schema, dict)  # `_integer` saw its type
    for key in keys:
        value = schema.get(key)
        if isinstance(value, int) and value >= 0:  # the spec's reader refuses a boolean here
            return value
    return None


def paging_of(operation: Operation, sent: CanaryOperation) -> Paging | None:
    """The paging the spec declares for `operation`, or None. An offset is preferred to a page
    number: where it starts is not in doubt."""
    found: dict[str, Parameter] = {}
    for parameter in operation.parameters:
        if parameter.location != "query" or not _integer(parameter.json_schema):
            continue
        word = _WORD.sub("", parameter.name.lower())
        for role, names in (("offset", OFFSETS), ("page", PAGES), ("size", SIZES)):
            if word in names:
                found.setdefault(role, parameter)
    by: Literal["page", "offset"] = "offset" if "offset" in found else "page"
    position = found.get(by)
    if position is None:
        return None
    start = 0 if by == "offset" else _stated(position, sent, ("default", "minimum"))
    size = found.get("size")
    asked = _stated(size, sent, ("default",)) if size else None
    return Paging(
        position=position.name,
        by=by,
        start=1 if start is None else start,
        size_name=size.name if size else None,
        size=asked or None,  # a size of 0 is not asked for
    )


def _lists(body: object, depth: int = _LIST_DEPTH) -> Iterator[tuple[tuple[str, ...], list[Any]]]:
    if isinstance(body, list):
        yield (), body
    elif isinstance(body, dict) and depth:
        for key, value in body.items():
            for path, found in _lists(value, depth - 1):
                yield (key, *path), found


def _at(body: object, path: tuple[str, ...]) -> list[Any] | None:
    for key in path:
        body = body.get(key) if isinstance(body, dict) else None
    return body if isinstance(body, list) else None


_NOT_JSON = object()


def _json(content: bytes | None) -> object:
    """The answer as JSON: None when it is empty, `_NOT_JSON` when it is something else."""
    try:
        return json.loads(content) if content else None
    except (ValueError, RecursionError):
        return _NOT_JSON


def _digest(item: object) -> bytes:
    text = json.dumps(item, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).digest()[:16]


class Reader:
    """Sends the requests of a run, counts them and keeps the ones worth showing: the first
    failure of each class and the slowest answer. A volume run sends one at a time; `races.py`
    sends its bursts through it at once."""

    def __init__(
        self,
        fetch: Fetch,
        recorder: Recorder,
        elapsed: Callable[[], float],
        *,
        keep: int | None = None,  # bytes of an answer held; None: `MAX_PAGE_BYTES`
    ) -> None:
        self._fetch = fetch
        self._recorder = recorder
        self._elapsed = elapsed
        self._keep = MAX_PAGE_BYTES if keep is None else keep
        self._failures: dict[str, Kept] = {}
        self._slowest: Kept | None = None

    async def send(
        self, index: int, operation: CanaryOperation
    ) -> tuple[Fetched | None, str | None, int, float]:
        """(the answer, its error class, the second it was sent in, how long it took in ms)."""
        started = self._elapsed()
        token = self._recorder.sent(index, started, target_rps=0)
        try:
            fetched = await self._fetch(operation, keep=self._keep)
        except Exception as fault:  # as in `engine`: counted, and the record is still written
            _logger.warning("a request could not be sent: %s", type(fault).__name__)
            ended = self._elapsed()
            self._recorder.done(token, ended, "other")
            return None, "other", int(started), (ended - started) * 1000
        ended = self._elapsed()
        error = error_class(fetched.reply.status, fetched.reply.no_response)
        self._recorder.done(token, ended, error)
        kept = Kept("slowest", int(started), fetched.reply, ended - started)
        if error is not None and len(self._failures) < MAX_EXEMPLARS - 1:
            self._failures.setdefault(error, kept._replace(reason=f"first {error}"))
        elif error is None and (
            self._slowest is None or kept.duration_s > self._slowest.duration_s
        ):
            self._slowest = kept
        return fetched, error, int(started), (ended - started) * 1000

    def kept(self) -> list[Kept]:
        return [*self._failures.values(), *([self._slowest] if self._slowest else [])]


async def _walk(
    reader: Reader,
    index: int,
    operation: CanaryOperation,
    walk: Walk,
    elapsed: Callable[[], float],
    deadline: float,
) -> None:
    """Read `operation` from its first page on, until `walk.ended` says why it stopped."""
    paging = walk.paging
    position = paging.start if paging else 0
    before = position
    path: tuple[str, ...] | None = None
    expected: int | None = None  # items in a full page
    previous: list[bytes] = []
    seen: set[bytes] = set()
    while elapsed() < deadline:
        query = dict(operation.query)
        if paging:
            query[paging.position] = str(position)
        if paging and paging.size_name and paging.size:
            query[paging.size_name] = str(paging.size)
        fetched, error, second, took = await reader.send(index, replace(operation, query=query))
        if fetched is None or error is not None:
            walk.failed, walk.ended = (position, error or "other", second), ERROR
            return
        status = fetched.reply.status
        if status is None or not 200 <= status < 300:
            walk.refused = (position, status)
            # After one page shorter than was asked for, any 4xx is taken to say that was all.
            short = paging and paging.size and walk.pages == 1 and walk.items < paging.size
            if not walk.pages:
                walk.ended = REFUSED
            else:
                refusal = status is not None and status >= 400  # not a redirect
                walk.ended = END if (short and refusal) or status in PAST_THE_END else STOPPED
            return
        walk.largest = max(walk.largest, fetched.size)
        body = _json(fetched.content)
        if paging and (fetched.content is None or (walk.pages and body is _NOT_JSON)):
            walk.ended = UNREAD
            return
        if path is None:
            path = max(_lists(body), key=lambda found: len(found[1]), default=((), []))[0]
        items = _at(body, path)
        if items is None:  # a list that is null once it is empty ends it as an empty one does
            walk.ended = END if walk.pages else NO_LIST
            return
        if paging is None:
            walk.pages, walk.items, walk.latencies, walk.ended = 1, len(items), [took], END
            return
        if not items:
            walk.ended = END
            return
        digests = [_digest(item) for item in items]
        if digests == previous:
            walk.same, walk.ended = (before, position), IGNORED
            return
        # Only records are told apart: two pages of plain values may hold the same value.
        records = {d for d, item in zip(digests, items, strict=True) if isinstance(item, dict)}
        walk.repeated += len(records & seen)
        if len(seen) < MAX_SEEN:
            seen |= records
        previous = digests
        if paging.size and len(items) > paging.size and walk.oversized is None:
            walk.oversized = (paging.size, len(items))
        walk.pages += 1
        walk.items += len(items)
        walk.latencies.append(took)
        if expected is None:  # a service may cap a page below the size asked for
            expected = min(len(items), paging.size or len(items))
        if len(items) < expected:
            walk.ended = END
            return
        before = position
        position += len(items) if paging.by == "offset" else 1


def line(walk: Walk) -> str:
    """One line of progress, and of the record's notes."""
    how = _HOW.get(walk.ended, "")
    if walk.refused and walk.paging and not how:
        position, status = walk.refused
        how = (
            f"not read to its end: {walk.paging.position}={position} was answered with {status}"
            if walk.ended == STOPPED
            else f"not paged: the first page was answered with {status}"
        )
    text = f"{walk.operation}: {walk.pages} page(s), {walk.items} item(s), {how}"
    return printable(text)[:MAX_TEXT]  # the parameter's name is the spec's own text


async def run(
    operations: Sequence[CanaryOperation],
    model: ServiceModel,
    fetch: Fetch,
    *,
    budget_s: float,
    clock: Clock,
    say: Callable[[str], None],
) -> Outcome:
    """Read every operation inside `budget_s`: those with no paging once, then each paged one for
    an equal share of the time that is left. Cut short, interrupted or with a list not read to its
    end, the outcome is `partial`."""
    outcome = Outcome()
    origin = clock.now()

    def elapsed() -> float:
        return clock.now() - origin

    spec = {
        (o.method.upper(), printable(o.path)[:MAX_CANARY_TEXT]): o
        for o in reversed(model.operations)
    }
    todo = [(o, Walk(o.name, paging_of(spec[o.method, o.template], o))) for o in operations]
    todo.sort(key=lambda pair: pair[1].paging is not None)  # the single reads first: they are short
    outcome.walks = [walk for _, walk in todo]
    reader = Reader(fetch, outcome.recorder, elapsed)

    async def read() -> None:
        for index, (operation, walk) in enumerate(todo):
            deadline = elapsed() + (budget_s - elapsed()) / (len(todo) - index)
            await _walk(reader, index, operation, walk, elapsed, deadline)
            if walk.paging:
                say(line(walk))

    try:
        async with asyncio.timeout(max(0.0, budget_s)):
            await read()
    except TimeoutError:
        pass  # a request that outlasted the time box: its walk stays cut
    except asyncio.CancelledError:  # Ctrl-C: asyncio cancels the run, which keeps what it saw
        task = asyncio.current_task()
        assert task is not None
        task.uncancel()
        outcome.stopped_because = "interrupted"
    if outcome.stopped_because == "completed" and any(w.ended == CUT for w in outcome.walks):
        outcome.stopped_because = "budget"
    outcome.partial = outcome.stopped_because != "completed" or any(
        walk.ended in UNFINISHED for walk in outcome.walks
    )
    outcome.kept = reader.kept()
    outcome.elapsed_s = elapsed()
    return outcome


def _megabytes(size: int) -> str:
    return f"{size / 1024 / 1024:.1f} MB"


def _slope(latencies: Sequence[float]) -> tuple[float, float] | None:
    """(the first third's median, the last third's) when the last pages are clearly slower."""
    if len(latencies) < MIN_DEPTH:
        return None
    third = len(latencies) // 3
    first = statistics.median(latencies[:third])
    last = statistics.median(latencies[-third:])
    return (first, last) if last >= SLOWER * first and last - first >= SLOWER_MS else None


def _position(walk: Walk, page: int) -> str:
    """Where the page read `page`th was asked for; with an offset, only which page it was."""
    if walk.paging is None:
        return ""
    if walk.paging.by == "page":
        return f" ({walk.paging.position}={walk.paging.start + page})"
    return f" (page {page + 1})"


def findings(walks: Sequence[Walk], slo: LoadSLO, repro: str | None) -> list[LoadFinding]:
    """What the walks show, the failures first."""
    found: list[tuple[int, LoadFinding]] = []

    def add(rank: int, kind: str, walk: Walk, title: str, **more: Any) -> None:
        title = f"{walk.operation}: {title}"[:MAX_TITLE]
        found.append((rank, LoadFinding(kind=kind, title=title, repro=repro, **more)))

    for walk in walks:
        name = walk.paging.position if walk.paging else ""
        if walk.failed:
            position, error, second = walk.failed
            add(
                0,
                "page_error",
                walk,
                f"{name}={position} answered {error}" if name else f"answered {error}",
                detail=f"{walk.pages} page(s) with {walk.items} item(s) were read before it",
                at_second=second,
                probable_causes=[
                    "a query that fails or runs out of time the deeper it reads",
                    "a time limit in the service or in a proxy before it",
                ],
            )
        if walk.same:
            add(
                1,
                "paging_ignored",
                walk,
                f"{name}={walk.same[1]} returned the same items as {name}={walk.same[0]}",
                detail="the service does not page this list, or does not read the parameter",
            )
        if walk.repeated:
            add(
                2,
                "repeated_items",
                walk,
                f"{walk.repeated} item(s) came back on more than one page",
                evidence=[f"{walk.items} item(s) on {walk.pages} page(s) were read"],
                probable_causes=[
                    "the list has no stable order",
                    "records were added or removed while it was read",
                ],
                confidence="the data may have changed during the read",
            )
        if walk.oversized:
            asked, came = walk.oversized
            add(3, "oversized_page", walk, f"asked for {asked} items a page and got {came}")
        slope = _slope(walk.latencies)
        if slope:
            add(
                4,
                "slow_deep_pages",
                walk,
                "pages get slower the deeper they are",
                evidence=[
                    f"the first pages took {slope[0]:.0f} ms (median)",
                    f"the last pages took {slope[1]:.0f} ms (median)",
                    f"{walk.pages} pages were read",
                ],
                probable_causes=[
                    "an offset that makes the database read every row it skips",
                    "no index on the column the list is ordered by",
                ],
            )
        slowest = max(walk.latencies, default=0.0)
        if slo.p99_ms is not None and slowest > slo.p99_ms:
            where = _position(walk, walk.latencies.index(slowest))
            add(
                5,
                "slow_page",
                walk,
                f"one answer took {slowest:.0f} ms, over the {slo.p99_ms:.0f} ms limit{where}",
            )
        many = walk.items >= UNPAGED_ITEMS or walk.largest >= UNPAGED_BYTES
        if walk.paging is None and many:
            holds = f"{walk.items} items, " if walk.pages else ""
            add(
                6,
                "unpaged_list",
                walk,
                f"one answer holds {holds}{_megabytes(walk.largest)}, and the spec gives it no "
                "paging parameter",
                detail="every caller reads all of it, and it grows with the data",
            )
    return [finding for _, finding in sorted(found, key=lambda pair: pair[0])]


def notes(walks: Sequence[Walk]) -> list[str]:
    paged = [walk for walk in walks if walk.paging]
    said = [line(walk) for walk in paged[:_NOTED]]
    if len(paged) > _NOTED:
        said.append(f"{len(paged) - _NOTED} more paged operations were read")
    if not paged:
        said.append(
            "the spec gives no safe read a paging parameter (such as page, offset or skip), so "
            "no list was paged"
        )
    if len(walks) > len(paged):
        said.append(
            f"{len(walks) - len(paged)} operation(s) with no paging parameter were read once"
        )
    return said
