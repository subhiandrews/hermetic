"""The service canaries: reads the spec presents as safe, sent after every test to name a break.

A generated test can leave the service in a state where it still answers, but wrongly (one
`POST /user` with an empty body made every later write and every read of an unknown user answer
500). The damage then shows up as failures of the tests that follow, never of the test that
caused it. The canaries are cheap health checks that code, not the generator, decides on, each a
`GET` of the spec that needs no request body, sent once before the first test and again after
each test. There are two, each with its own health rule:

- the strict one needs every value to come from the spec (an example, default, const or enum),
  and is healthy on a documented 2xx answer;
- the tolerant one is sent an id that cannot exist (the one value the spec does not give, a
  required path parameter), and is healthy on any answer below 500, since a 404 or 400 is what a
  working service says to a missing id. It sees a store a test corrupted, which a read of data
  that exists can miss.

The first test after which a canary stops being healthy is named; if it recovers and fails
again, that is recorded as a new break. A failing probe after a test is sent once more after a
short delay (`CONFIRM_DELAY`): only if that one fails too is it a break, and one that answers
healthily again is counted as a transient failure and blamed on no test.

What this cannot tell: a canary that answers does not prove the other operations do, and a
break after a test may have a cause that is not the test (a crash, a timer). It is a finding
about the order of events, not a verdict, and it changes no test's status.
"""

from __future__ import annotations

import itertools
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, NamedTuple
from urllib.parse import quote

import httpx

from hermetic.contract.record import (
    MAX_CANARY_BREAKS,
    MAX_CANARY_TEXT,
    CanaryBreak,
    CanaryProbeReport,
)
from hermetic.execute.auth import NO_PROXY, Auth, AuthError
from hermetic.ingest import ServiceModel
from hermetic.ingest.models import Operation, Parameter
from hermetic.net import is_header_token, origin_of
from hermetic.text import printable

_logger = logging.getLogger(__name__)

CANARY_TIMEOUT = 5.0  # seconds a probe waits: a hung service must not add 30 s to every test
MAX_PROBES = 10_000  # requests the canary sends in one run
SLOW_AFTER = 3  # no answers in a row after which the canary is sent only now and then
SLOW_EVERY = 10  # ... that is, after every tenth test
CONFIRM_DELAY = 0.5  # seconds between a failing probe and the one that confirms it
MAX_VALUE_CHARS = 200  # the longest example or default a canary request carries

# What a canary request may be made of: plain segments, and nothing that could move the path.
# One segment, then more after a `/`, and a last `/` at most: no empty segment, and nothing nested
# that could backtrack (the path is matched before any probe, for every candidate).
_SAFE_PATH = re.compile(r"/(?:[A-Za-z0-9._~%-]+(?:/[A-Za-z0-9._~%-]+)*/?)?")
_TEMPLATE = re.compile(r"\{([^{}/]+)\}")
# Headers a spec may declare as parameters that the transport or the credential owns.
_RESERVED_HEADERS = frozenset(
    {"authorization", "cookie", "host", "content-length", "content-type", "accept-encoding"}
)

NoAnswer = Literal["timeout", "unreachable", "dropped", "login", "other"]


class Answer(NamedTuple):
    """What one canary request got: a status, or the reason there was none."""

    status: int | None
    failure: NoAnswer | None = None


@dataclass(frozen=True)
class CanaryOperation:
    """The operation chosen as the canary, with the request that is sent to it."""

    method: str
    template: str  # the spec's path, `/pets/{id}`
    path: str  # the request's path, parameters filled in
    query: dict[str, str]
    headers: dict[str, str]
    statuses: frozenset[int]  # the 2xx codes the spec declares for it
    any_2xx: bool  # it declares `2XX`
    needs_credential: bool
    # `strict`: a documented 2xx is healthy. `tolerant`: it asks for an id that cannot exist, and
    # any answer below 500 is healthy (a 404 or 400 is what a service that works answers).
    kind: Literal["strict", "tolerant"] = "strict"
    body: bytes | None = None  # sent as it is; only a load's writes (`load/races.py`) have one
    secrets: frozenset[str] = frozenset()  # values in `body` made up as secrets: masked when kept

    @property
    def name(self) -> str:
        return f"{self.method} {self.template}"

    def accepts(self, status: int | None) -> bool:
        """Whether `status` is a healthy answer: a documented 2xx, or below 500 when tolerant."""
        if status is None:
            return False
        if self.kind == "tolerant":
            return status < 500
        if not 200 <= status < 300:
            return False
        return self.any_2xx or status in self.statuses


# A GET whose operation id or path has one of these as a whole word looks like it has an effect (it
# ends a session, clears a cache, mints a credential) and is never chosen: the canary is sent after
# every test with the run's credential. A guess from names only; a GET with an effect and an
# innocent name can still be chosen.
SIDE_EFFECT_WORDS = frozenset(
    {
        "logout", "signout", "revoke", "reset", "clear", "flush", "invalidate", "expire", "purge",
        "destroy", "terminate", "shutdown", "restart", "kill", "stop", "delete", "remove",
        "login", "signin", "token", "authorize", "refresh",
    }
)  # fmt: skip
_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")


def name_words(text: str) -> set[str]:
    """The lower-cased words of an id or a path: split on anything that is not a letter or a
    digit, and at camelCase boundaries (`getUserByName` is get, user, by, name). Two words next
    to each other also count as one (`logOut`, `signIn`), so a camelCase spelling is caught."""
    words = [word.lower() for word in _WORD.findall(text)]
    return {*words, *(a + b for a, b in itertools.pairwise(words))}


def looks_like_it_has_an_effect(operation: Operation) -> bool:
    """Whether the operation's id or path names a side effect or a credential mint."""
    words = name_words(operation.operation_id) | name_words(operation.path)
    return bool(words & SIDE_EFFECT_WORDS)


def _skipped_note(model: ServiceModel) -> str:
    """What to add to a reason when GETs were left out by name, or nothing."""
    if any(
        op.method.upper() == "GET" and looks_like_it_has_an_effect(op) for op in model.operations
    ):
        return "; GETs whose name suggests an effect (logout, login, reset, token, ...) are skipped"
    return ""


def has_default_credential(auth: Auth | None) -> bool:
    """Whether the run's default identity sends a credential (what `hermetic_client` carries)."""
    return auth is not None and bool(auth.headers or auth.params or auth.login)


def choose_canary(model: ServiceModel, *, has_credential: bool) -> CanaryOperation | str:
    """The strict canary operation for `model`, or the reason there is none.

    The first operation in spec order that is a `GET` with no request body, no parameter that
    needs a value the spec does not give (a required one must have an `example`, a `default`, a
    `const`, a non-empty `examples` or an `enum`), and a documented 2xx answer. One that needs
    no credential comes before any that does; one that does is used only when the run has a
    default credential to send.
    A GET whose name suggests an effect is skipped (`SIDE_EFFECT_WORDS`).
    A pure function of the spec.
    """
    candidates = [c for c in map(_candidate, model.operations) if c is not None]
    if not candidates:
        return (
            "the spec has no GET operation without a request body that documents a 2xx answer "
            "and needs no parameter value the spec does not give" + _skipped_note(model)
        )
    for candidate in candidates:
        if not candidate.needs_credential:
            return candidate
    if has_credential:
        return candidates[0]
    return "every safe read in the spec needs a credential and the run has none"


def safe_reads(model: ServiceModel, *, has_credential: bool) -> list[CanaryOperation]:
    """Every operation a strict canary could be (see `choose_canary`), in spec order: the reads a
    load run sends. One that needs a credential is left out when the run has none."""
    candidates = (c for c in map(_candidate, model.operations) if c is not None)
    return [c for c in candidates if has_credential or not c.needs_credential]


_WRITES = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _family(path: str) -> str:
    return path.strip("/").split("/", 1)[0]


def choose_tolerant(model: ServiceModel, *, has_credential: bool) -> CanaryOperation | str:
    """The tolerant canary operation for `model`, or the reason there is none.

    A `GET` with no request body whose one value the spec does not give is a required path
    parameter of type string or integer (every other required parameter has a stated value).
    It is sent an id that cannot exist, so a healthy service answers 404 or 400, and one whose
    store a test has corrupted answers 5xx, which the strict canary (a read of data that exists)
    can miss. One that needs no credential comes before any that does. Of those, the one in the
    path family (its first segment) that the spec lets tests write to most, by `POST`, `PUT`,
    `PATCH` and `DELETE` operations, is chosen, as that is where a test is most likely to leave
    something broken; a tie goes to the first in spec order. A GET whose name suggests an effect
    is skipped (`SIDE_EFFECT_WORDS`). A pure function of the spec.
    """
    found = [c for c in (_candidate(op, tolerant=True) for op in model.operations) if c]
    open_ones = [c for c in found if not c.needs_credential]
    eligible = open_ones or (found if has_credential else [])
    if not eligible:
        return (
            "the spec has no GET operation with one required path parameter (a string or an "
            "integer) and no other value it does not state" + _skipped_note(model)
            if not found
            else "every such read in the spec needs a credential and the run has none"
        )
    writes: dict[str, int] = {}
    for op in model.operations:
        if op.method.upper() in _WRITES:
            writes[_family(op.path)] = writes.get(_family(op.path), 0) + 1
    return max(eligible, key=lambda c: writes.get(_family(c.template), 0))


MISSING_STRING = "hermetic-canary-missing"
MISSING_INTEGER = "2147483646"


def _missing_id(parameter: Parameter) -> str | None:
    """An id that cannot exist, for a path parameter the spec gives no value for."""
    schema = parameter.json_schema
    if parameter.location != "path" or not isinstance(schema, dict) or _stated(schema):
        return None
    return {"string": MISSING_STRING, "integer": MISSING_INTEGER}.get(str(schema.get("type")))


def _candidate(operation: Operation, *, tolerant: bool = False) -> CanaryOperation | None:
    if operation.method.upper() != "GET" or operation.request_body is not None:
        return None
    if operation.deprecated or looks_like_it_has_an_effect(operation):
        return None
    statuses: set[int] = set()
    any_2xx = False
    for response in operation.responses:
        code = response.status.upper()
        if code == "2XX":
            any_2xx = True
        elif code.isascii() and code.isdigit() and len(code) == 3 and code.startswith("2"):
            statuses.add(int(code))
    if not tolerant and not statuses and not any_2xx:
        return None
    by_location: dict[str, dict[str, str]] = {"path": {}, "query": {}, "header": {}}
    invented = 0
    for parameter in operation.parameters:
        if not parameter.required and parameter.location != "path":
            continue  # optional: left out, so the service's own default applies
        if parameter.location == "cookie":
            return None  # a cookie is state: the canary never sends one
        text = _value(parameter)
        if text is None and tolerant and not invented:
            text = _missing_id(parameter)
            invented += text is not None
        if text is None:
            return None
        by_location[parameter.location][parameter.name] = text
    if tolerant and not invented:
        return None  # nothing to make up: this one is a strict canary's
    path = _fill(operation.path, by_location["path"])
    if path is None:
        return None
    query, headers = by_location["query"], by_location["header"]
    if any(not is_header_token(name) or name.lower() in _RESERVED_HEADERS for name in headers):
        return None
    return CanaryOperation(
        method="GET",
        template=printable(operation.path)[:MAX_CANARY_TEXT],
        path=path,
        query=query,
        headers=headers,
        statuses=frozenset(statuses),
        any_2xx=any_2xx,
        needs_credential=bool(operation.required_security()),
        kind="tolerant" if tolerant else "strict",
    )


def _value(parameter: Parameter) -> str | None:
    """The value the spec gives a parameter, as the text a request carries; None if it gives none.

    Only what the spec states counts (never one invented from the type): an
    invented id would answer 404 and the canary would look broken before the first test.
    """
    schema = parameter.json_schema
    if not isinstance(schema, dict) or not _stated(schema):
        return None
    value = _stated_value(schema)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value) if value == value and abs(value) != float("inf") else None
    if isinstance(value, str) and value and len(value) <= MAX_VALUE_CHARS and value.isprintable():
        return value
    return None  # none, empty, an array or object, or text a request line could not carry


_NONE: Any = object()  # no value stated (None is a value a spec can state)


def _stated_value(schema: dict[str, Any]) -> Any:
    """The value a schema states: `example`, `default`, `const`, then the first of a non-empty
    `examples` or `enum`; `_NONE` when it states none."""
    for key in ("example", "default", "const"):
        if key in schema:
            return schema[key]
    for key in ("examples", "enum"):
        values = schema.get(key)
        if isinstance(values, list) and values:
            return values[0]
    return _NONE


def _stated(schema: dict[str, Any]) -> bool:
    return _stated_value(schema) is not _NONE


def _fill(template: str, values: dict[str, str]) -> str | None:
    """The path with each `{name}` replaced by its value, or None when one has none or the
    result is not made of plain segments."""
    missing = False

    def put(match: re.Match[str]) -> str:
        nonlocal missing
        value = values.get(match.group(1))
        if value is None:
            missing = True
            return ""
        return quote(value, safe="")

    path = _TEMPLATE.sub(put, template)
    if missing or not _SAFE_PATH.fullmatch(path) or ".." in path.split("/"):
        return None
    return path


def no_answer_kind(error: Exception) -> NoAnswer:
    """Why a request got no answer, in the words the exchanges of a test use."""
    if isinstance(error, httpx.TimeoutException):
        return "timeout"
    if isinstance(error, httpx.ConnectError):
        return "unreachable"
    if isinstance(error, httpx.RemoteProtocolError | httpx.NetworkError):
        return "dropped"
    return "other"


class CanaryProbe:
    """Sends the canary request. It never raises: a fault is an `Answer` with no status.

    Each request has its own client, so a token a login has just replaced is the one it carries,
    and whether a proxy may see the credential is decided as the test clients decide it. The
    credential, the redirect rule and the origin check are those of `hermetic_client`: only the
    target is ever called, and a redirect is not followed. Nothing is recorded as an exchange,
    and the body of the answer is never read. A fresh connection per probe is deliberate: a
    kept-alive one to a crashed or restarted service could report a stale or spurious no
    answer, which is what the canary must see accurately; it costs at most two handshakes per
    test.
    """

    def __init__(
        self,
        operation: CanaryOperation,
        target: str,
        auth: Auth,
        *,
        no_proxy: Callable[[], bool],
        timeout: float = CANARY_TIMEOUT,
    ) -> None:
        self._operation = operation
        self._target = target
        self._auth = auth
        self._no_proxy = no_proxy
        self._timeout = timeout
        self._allowed = origin_of(target)
        self._faulted = False

    def _guard(self, request: httpx.Request) -> None:
        if origin_of(str(request.url)) != self._allowed:
            raise httpx.UnsupportedProtocol("not the target")

    def __call__(self) -> Answer:
        try:
            self._auth.ensure()  # a token about to expire is replaced, as before a test
            return Answer(self._send())
        except AuthError:
            return Answer(None, "login")
        except httpx.TransportError as error:
            return Answer(None, no_answer_kind(error))
        except Exception as error:  # informational: nothing here may lose the run
            if not self._faulted:  # once: a fault that repeats would flood the log
                self._faulted = True
                _logger.warning("service canary request failed: %s", type(error).__name__)
            return Answer(None, "other")

    def _send(self) -> int:
        operation = self._operation
        headers = httpx.Headers(operation.headers)
        headers.update({"Accept-Encoding": "identity", **self._auth.request_headers()})
        with (
            httpx.Client(
                base_url=self._target,
                timeout=self._timeout,
                follow_redirects=False,
                mounts=NO_PROXY if self._no_proxy() else None,
                event_hooks={"request": [self._guard]},
            ) as client,
            client.stream(
                "GET",
                operation.path,
                params={**operation.query, **self._auth.params},
                headers=headers,
            ) as response,
        ):
            return int(response.status_code)  # the body is never read


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _same(text: str) -> str:
    return text


def _clean(text: str, mask: Callable[[str], str] = _same) -> str:
    """Recorded text: masked with what the run knows now, made printable, and cut."""
    return printable(mask(text))[:MAX_CANARY_TEXT]


class ProbeBudget:
    """The requests all of a run's canaries have sent, so the bound counts them together."""

    def __init__(self) -> None:
        self.used = 0


class CanaryWatch:
    """The canary's state: healthy, then broken by one test, then perhaps healthy again.

    Before the first test the canary must answer healthily, or it is `unavailable` for
    the run (a service that was not healthy to begin with proves nothing). After that, the
    transition from healthy to failing is recorded once, naming the test that had just run.
    While it keeps failing, later tests are counted and not blamed; when it answers again that
    is recorded and the next break is a new one. A failing probe is confirmed first: it is sent
    again after `CONFIRM_DELAY`, and a break is recorded only when that fails too (and names the
    test the first failing probe followed); one that is healthy again is counted as transient and
    blamed on no test. The confirmation applies to the change from healthy to failing, never
    while the canary is already broken. The probes are bounded: at most `MAX_PROBES`
    for all of a run's canaries together (a confirmation is one of them),
    and after `SLOW_AFTER` unanswered probes in a row only every `SLOW_EVERY`th test is probed,
    so a hung service does not add a timeout to every test.
    """

    def __init__(
        self,
        operation: CanaryOperation,
        probe: Callable[[], Answer],
        *,
        clock: Callable[[], str] = _now,
        budget: ProbeBudget | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self._sleep = sleep
        self._transient = 0
        self._budget = budget or ProbeBudget()
        self._operation = operation
        self._probe = probe
        self._clock = clock
        self._available = False
        self._reason: str | None = None
        self._note: str | None = None
        self._broken = False
        self._last_healthy: int | None = None
        self._probes = 0
        self._silent = 0  # unanswered probes in a row
        self._waited = 0  # tests since the last probe, while probes are spaced out
        self._breaks: list[CanaryBreak] = []
        self._open: int | None = None  # the recorded break the canary is still failing after
        self._omitted = 0
        self._after = 0
        self._stopped = False

    def _ask(self) -> tuple[Answer, bool]:
        self._probes += 1
        self._budget.used += 1
        answer = self._probe()
        return answer, self._operation.accepts(answer.status)

    def start(self) -> None:
        """Send the canary before the first test."""
        answer, healthy = self._ask()
        if healthy:
            self._available = True
            self._last_healthy = answer.status
        else:
            self._reason = (
                "the service did not pass its own canary before the first test "
                f"({self._operation.name}: {_describe(answer)})"
            )

    def after_test(self, test_id: str) -> None:
        """Send the canary after `test_id`, which has just ended, and note what changed."""
        if not self._available or self._stopped:
            return
        if self._broken:
            self._after += 1
            if self._open is not None:
                self._set(self._open, tests_after=self._breaks[self._open].tests_after + 1)
            if self._silent >= SLOW_AFTER:
                self._waited += 1
                if self._waited < SLOW_EVERY:
                    return
                self._waited = 0
        if self._budget.used >= MAX_PROBES:
            self._stopped = True
            self._note = f"the canary was not sent again after {MAX_PROBES} requests"
            return
        answer, healthy = self._ask()
        self._silent = 0 if answer.status is not None else self._silent + 1
        if healthy and self._broken:
            self._broken = False
            self._last_healthy = answer.status  # the next break answers for this, not an older one
            self._silent = 0
            self._waited = 0
            if self._open is not None:
                self._set(self._open, recovered_after=test_id)
                self._open = None
        elif healthy:
            self._last_healthy = answer.status
        elif not self._broken:
            self._confirm(test_id, answer)

    def _confirm(self, test_id: str, first: Answer) -> None:
        """A probe failed after a healthy one: send it once more before blaming `test_id`."""
        if self._budget.used >= MAX_PROBES:  # no request left to confirm with: no finding
            self._stopped = True
            self._note = f"the canary was not sent again after {MAX_PROBES} requests"
            return
        (self._sleep or time.sleep)(CONFIRM_DELAY)
        again, healthy = self._ask()
        self._silent = 0 if again.status is not None else self._silent + 1
        if healthy:  # it answered again at once: a hiccup, not a break
            self._transient += 1
            self._last_healthy = again.status
        else:
            self._break(test_id, first)

    def _break(self, test_id: str, answer: Answer) -> None:
        self._broken = True
        if len(self._breaks) >= MAX_CANARY_BREAKS:
            self._omitted += 1
            self._open = None
            return
        self._open = len(self._breaks)
        self._breaks.append(
            CanaryBreak(
                test_id=test_id,
                before=self._last_healthy,
                after=answer.status,
                detail=_describe(answer),
                at=self._clock(),
            )
        )

    def _set(self, index: int, **changes: Any) -> None:
        self._breaks[index] = self._breaks[index].model_copy(update=changes)

    def report(self, mask: Callable[[str], str] = _same) -> CanaryProbeReport:
        """The record. `mask` hides what the run knows to be secret at the time it is called."""
        name = _clean(self._operation.name, mask)
        if not self._available:
            return CanaryProbeReport(
                kind=self._operation.kind,
                operation=name,
                state="unavailable",
                reason=_clean(self._reason or "the canary did not run", mask),
                probes=self._probes,
            )
        return CanaryProbeReport(
            kind=self._operation.kind,
            operation=name,
            state="watched",
            probes=self._probes,
            breaks=[
                b.model_copy(
                    update={
                        "detail": _clean(b.detail, mask),
                    }
                )
                for b in self._breaks
            ],
            breaks_omitted=self._omitted,
            transient=self._transient,
            tests_after_break=self._after,
            note=None if self._note is None else _clean(self._note, mask),
        )


def _describe(answer: Answer) -> str:
    """One short line on an answer that was not a documented 2xx."""
    if answer.status is None:
        return f"no answer: {answer.failure or 'other'}"
    if answer.status >= 500:
        return f"answered {answer.status}"
    return f"answered {answer.status}, not a documented 2xx"


def unavailable(
    reason: str, operation: str | None = None, kind: Literal["strict", "tolerant"] = "strict"
) -> CanaryProbeReport:
    """A report for a canary that was not run, and why."""
    return CanaryProbeReport(
        kind=kind,
        operation=operation,
        state="unavailable",
        reason=printable(reason)[:MAX_CANARY_TEXT],
    )
