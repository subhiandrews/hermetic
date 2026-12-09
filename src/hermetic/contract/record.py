"""Run records: what one execution of a suite produced."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from hermetic.contract.coverage import CodeCoverage, SpecCoverage, lines_percent, percent
from hermetic.contract.service import DEFAULT_SERVICE, SERVICE_PATTERN
from hermetic.contract.usage import GenerationUsage

TestStatus = Literal["passed", "failed", "error", "skipped"]
NoResponse = Literal["dropped", "unreachable", "timeout", "other"]
Cause = Literal["unprotected", "test", "service", "undocumented", "schema", "expectation"]
# Listed before every other cause, whatever its size: a protected operation that served a request
# without the run's credential is a security finding, not one more failure among many.
FIRST_CAUSE: Cause = "unprotected"
ChangeKind = Literal["added", "modified", "dropped"]
RECENT_RUNS = 20  # how many of a service's newest runs its summary carries
DEFAULT_RESULT_LIMIT = 100  # a page of one run's results, unless the caller asks for another size
MAX_RESULT_LIMIT = 500  # the largest page; a run can hold thousands of results
MAX_CURLS = 500  # failed tests' curl commands returned at once; the reply says when it is cut
MAX_CURL_CHARS = 1_000_000  # and in total, since one curl carries a whole request body
# How the id of a response field check's result starts; it is not a test, and sends nothing.
RESPONSE_CHECK_PREFIX = "security_response_fields::"
# How the id of a health or telemetry check's result starts; it is not a test of the suite.
SERVICE_CHECK_PREFIX = "service_check::"


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True)


class Exchange(_Frozen):
    """One HTTP request and, if one arrived, its response. Secrets are already redacted."""

    method: str
    url: str
    request_headers: dict[str, str]
    request_body: str | None
    # False when request_body only describes the body (binary) or is cut short, so it cannot
    # be replayed.
    request_body_complete: bool = True
    # Sent by `hermetic_anonymous`: no credential, on purpose. Older records read as False.
    anonymous: bool = False
    # The `--identity` that sent it, through `hermetic_as`; none for the default identity.
    identity: str | None = None
    status_code: int | None  # None when no response arrived (connection error, timeout)
    response_headers: dict[str, str]
    response_body: str | None
    duration_ms: float
    # Why no response arrived, when none did: the connection was `dropped` before an answer
    # (what a crash looks like), the target was `unreachable` (nothing accepted the
    # connection), the request hit its `timeout`, or `other`. None with a response, and in
    # older records.
    no_response: NoResponse | None = None
    sent_at: str | None = None  # when the request was sent (ISO 8601, UTC); older records: none
    # True when there was a body and it was left out of the record on purpose (`--keep-bodies`).
    request_body_dropped: bool = False
    response_body_dropped: bool = False


class LineMark(_Frozen):
    """A line of an excerpt that carries the trace id of a test of the run."""

    line: int  # its index in the excerpt's `text.split("\n")`
    test_id: str  # the test whose trace id it carries: the excerpt's own, or another one


class LogExcerpt(_Frozen):
    """What a log source held for the time one failing test ran. Known secrets are masked."""

    source: str  # as the run named it: KIND:WHERE, for example docker:api
    text: str  # the lines, oldest first; may be empty
    truncated: bool = False  # lines were left out to stay within the limits
    error: str | None = None  # why nothing was read, when the source could not be read
    # The lines that carry a trace id the run sent, in order. They mark lines and choose none:
    # the lines are those of the window either way. Older records have none.
    marks: list[LineMark] = Field(default_factory=list)


class TestResult(_Frozen):
    __test__ = False  # not a pytest class, despite the name

    test_id: str
    operation_id: str | None  # from @pytest.mark.operation("..."), if the test has one
    status: TestStatus
    duration_ms: float
    message: str | None  # failure or error text, as pytest reports it
    exchanges: list[Exchange]
    curl: str | None  # repro for the failing request; only set for failed and error tests
    # What is worth a look but did not fail it. Older records read as none.
    warnings: list[str] = Field(default_factory=list)
    # When the test ran (ISO 8601, UTC): from the start of its setup to the end of its teardown,
    # whether that passed or failed. The window to search any log for.
    # None for what is not a test (a collection error, a response check) and in older records.
    started_at: str | None = None
    finished_at: str | None = None
    # With `--logs`, what the service printed in that window; failed and error tests only.
    logs: list[LogExcerpt] = Field(default_factory=list)
    # The W3C trace id its requests carried in `traceparent` (32 lowercase hex digits), to look
    # the test up in the service's traces or logs. None for a test that made no request, for
    # what is not a test, and in older records.
    trace_id: str | None = None
    # Whose fault a failed, errored or skipped test most likely is, read from its requests against
    # the spec (`execute/causes.py`): `unprotected` (an operation the spec protects answered 2xx
    # to a request sent with no credential or a junk one), `test` (it could not set up),
    # `service` (a 5xx or no answer, or a failed health probe), `undocumented` (a status the spec
    # does not declare),
    # `schema` (a declared status whose body does not match the schema declared for it) or
    # `expectation` (a declared status the test did not expect). None without a spec, when
    # nothing tells, and in older records. `cause_operation` and `cause_status` are what the
    # reports group by: the operation that answered and its status (None when no answer came).
    cause: Cause | None = None
    cause_detail: str | None = None  # one line naming the operation and status, never a body
    cause_operation: str | None = None
    cause_status: int | None = None
    # For a `service` cause with logs: the error the service logged, reduced so that failures
    # that hit the same error read the same (`logs/signature.py`). None otherwise and in older
    # records; the reports group by it too.
    cause_signature: str | None = None


class Outage(_Frozen):
    """A stretch of a run in which the target did not answer, and the request it began with.

    The trace of a crash: what was being asked when the service went quiet, how far the
    silence reached, and what the service printed around it.
    """

    test_id: str  # the test whose request was the first left without an answer
    operation_id: str | None
    request: Exchange  # that request: what was being done when the target went quiet
    curl: str  # the same request, to try by hand
    unanswered: int  # requests left without an answer, that one included
    failed: int  # tests that failed or errored on a request left without an answer
    failed_tests: list[str]  # their ids, the first MAX_OUTAGE_TESTS of them
    started_at: str | None  # when that first request was sent
    # When a request was next answered; None if none was before the run ended.
    answered_again_at: str | None
    logs: list[LogExcerpt] = Field(default_factory=list)  # with `--logs`: around the outage
    trace_id: str | None = None  # that test's trace id; older records have none


CanaryState = Literal["watched", "unavailable"]
MAX_CANARY_BREAKS = 20  # breaks a run records; `breaks_omitted` counts the rest
MAX_CANARY_TEXT = 300  # characters of any one text the canary records, except a break's
# test_id and recovered_after (kept exact so they match the test's result)


class CanaryBreak(_Frozen):
    """The canary stopped answering as it had: the first test after which that was so.

    Read it as "the service was healthy before this test and not after it", not as proof that the
    test did it: a background cause (a crash, a timer) looks the same from here.
    """

    test_id: str  # the test that had just run, as its own result names it
    before: int | None  # what the canary answered before it (None: never answered healthy)
    after: int | None  # what it answered after it; None when it got no answer
    detail: str  # one short line, for example `answered 500` or `no answer: timeout`
    at: str | None = None  # when the canary was sent (ISO 8601, UTC)
    tests_after: int = 0  # tests that ran after it while the canary still failed
    # The test after which the canary answered healthy again; None while it did not.
    recovered_after: str | None = None


CanaryKind = Literal["strict", "tolerant"]


class CanaryProbeReport(_Frozen):
    """What one canary saw: a read the spec presents as safe, sent after every test.

    See `execute/canary.py`.

    `strict` reads data that exists and is healthy on a documented 2xx; `tolerant` asks for an id
    that cannot exist and is healthy on any answer below 500. `watched`: it was healthy before
    the first test and was sent again after each test. `unavailable`: it was not run, or was not
    healthy before the first test; `reason` says why.
    """

    kind: CanaryKind
    operation: str | None = None  # `GET /pets`; None when none could be chosen
    state: CanaryState
    reason: str | None = None  # why it is unavailable
    probes: int = 0  # requests sent, the one before the first test included
    breaks: list[CanaryBreak] = Field(default_factory=list)
    breaks_omitted: int = 0  # breaks past MAX_CANARY_BREAKS
    # Failures that answered healthily again at once, on the confirming request: no break, no test
    # blamed. Older records have 0.
    transient: int = 0
    # Tests that ran while this canary was failing, counting every break: the failures among them
    # may be consequences of the break, not faults of their own.
    tests_after_break: int = 0
    note: str | None = None  # the probe limit it stopped at, or a fault of its own


class CanaryReport(_Frozen):
    """The service canaries of a run: the strict one and the tolerant one, each on its own."""

    canaries: list[CanaryProbeReport] = Field(default_factory=list)
    # The run fails because of a break (`--fail-on-break`): the flag was on and a canary broke.
    # No test's status changes. Older records have False.
    fails_run: bool = False


class RunCanary(_Frozen):
    """What the dashboard reads of a run's canaries, apart from its results.

    `canary` is None when the run has none (it ran with --no-canary, or before the canary).
    """

    canary: CanaryReport | None = None


class CauseGroup(_Frozen):
    """Tests of a run that most likely went wrong for one reason, as the reports list them.

    For `test`, `operation` is the setup operation that refused and `status` its answer; for
    the others, `status` is the answer (None: no answer came) from `operations` operations.
    A `service` group is split further by `signature`, the error the service logged.
    """

    cause: Cause
    status: int | None
    operation: str | None = None
    operations: int  # how many operations gave that answer
    tests: int  # how many tests it covers
    test_ids: list[str]  # the first few of them
    signature: str | None = None  # see TestResult.cause_signature; older records have none


def first_causes_first(groups: list[CauseGroup]) -> list[CauseGroup]:
    """`groups` with those of `FIRST_CAUSE` moved to the front, the order otherwise kept.

    A run records its groups in this order already; the reports apply it again so a record made
    some other way (a store, a client) still leads with them."""
    return sorted(groups, key=lambda group: group.cause != FIRST_CAUSE)


class SuiteChange(_Frozen):
    """A test added, modified or dropped since the previous run, and why."""

    kind: ChangeKind
    test_id: str
    reason: str
    before: str | None = None  # spec fragment before the change (modified only)
    after: str | None = None  # spec fragment after the change (modified only)


AuthScheme = Literal[
    "bearer", "basic", "header", "query", "oauth2-password", "oauth2-client", "login"
]


class AuthUse(_Frozen):
    """A credential a run sent: its kind and the environment variables it was read from.

    Never the value: a record is kept, shared and shown.
    """

    scheme: AuthScheme
    variables: list[str]
    name: str | None = None  # the header or query parameter, for those two schemes
    # For an OAuth2 login: the origin the run named with --token-origin, where it may log in.
    token_origin: str | None = None
    # The `--identity` it belongs to; none for `--auth`, the default identity.
    identity: str | None = None
    # True when the login was refused and the run's `--setup` request made the user, so the run
    # changed the service's data; a run that found its user already there says False.
    provisioned: bool = False


class RunRecord(_Frozen):
    # Records written before services existed have neither field; they read as version 1 of the
    # default service. A server refuses a record newer than its own SCHEMA_VERSION.
    schema_version: int = 1  # a record written before versioning reads as version 1, always
    service: str = Field(default=DEFAULT_SERVICE, pattern=SERVICE_PATTERN)
    run_id: str
    started_at: str  # ISO 8601, UTC
    finished_at: str
    target: str
    spec_hash: str | None
    # The version the service's spec declares (`info.version`), so a run can be read against the
    # release it tested. None without a spec, and in older records.
    service_version: str | None = None
    doc_hashes: dict[str, str]  # docs-relative path -> sha256
    prompt_version: str | None
    tool_version: str
    results: list[TestResult]
    changes: list[SuiteChange] = Field(default_factory=list)
    # Records written before credentials existed carry neither: nothing was sent, and nobody
    # chose to go without.
    auth: list[AuthUse] = Field(default_factory=list)
    unauthenticated: bool = False  # the run was started with --no-auth
    generation: GenerationUsage | None = None  # None when no model call of the run was answered
    # Times the target stopped answering during the run. Older records read as none.
    outages: list[Outage] = Field(default_factory=list)
    # The labelled tests (see TestResult.cause) grouped, largest first. Empty without a spec, and
    # in older records.
    cause_groups: list[CauseGroup] = Field(default_factory=list)
    cause_groups_omitted: int = 0  # smaller groups past the cap; older records read as none
    # What the run exercised of the spec (`coverage/spec.py`). None without a spec, and in older
    # records.
    spec_coverage: SpecCoverage | None = None
    # How much of the service's own code ran, read from a report the service wrote when the run
    # was given `--coverage` (`coverage/sources.py`); when the source failed it says why. None
    # without the option, and in older records.
    code_coverage: CodeCoverage | None = None
    # Reads the spec presents as safe, sent after every test, to name the first test after which
    # the service stopped answering them (`execute/canary.py`). None when the run was started
    # with --no-canary, and in older records.
    canary: CanaryReport | None = None


class RunSummary(_Frozen):
    """The index entry for a run: enough to list it without reading the full record."""

    service: str = Field(default=DEFAULT_SERVICE, pattern=SERVICE_PATTERN)
    run_id: str
    started_at: str
    target: str
    spec_hash: str | None
    service_version: str | None = None  # see RunRecord.service_version
    passed: int
    failed: int
    errors: int
    skipped: int
    added: int
    modified: int
    dropped: int
    # The headline of the run's spec coverage, 0 to 100: the share of the spec's operations
    # answered, and of its documented (operation, status) pairs seen. None when the run has no
    # spec coverage (no spec, an older record) or the spec declares none of it.
    operations_percent: float | None = None
    responses_percent: float | None = None
    # The share of the service's code lines the run executed, 0 to 100 (`RunRecord.code_coverage`).
    # None without it, when its source failed, and in older records.
    lines_percent: float | None = None


class ServiceSummary(_Frozen):
    """One service in the history: how many runs it has and the most recent one."""

    service: str
    runs: int
    latest: RunSummary
    # Its newest runs, newest first, at most RECENT_RUNS (the first is `latest`). The page draws
    # its trend from this, so listing the services is one request and not one per service.
    recent: list[RunSummary] = Field(default_factory=list)


def summarize(record: RunRecord) -> RunSummary:
    """Reduce a run record to its index entry."""

    def count(status: TestStatus) -> int:
        return sum(1 for result in record.results if result.status == status)

    def changed(kind: ChangeKind) -> int:
        return sum(1 for change in record.changes if change.kind == kind)

    coverage = record.spec_coverage
    return RunSummary(
        service=record.service,
        run_id=record.run_id,
        started_at=record.started_at,
        target=record.target,
        spec_hash=record.spec_hash,
        service_version=record.service_version,
        passed=count("passed"),
        failed=count("failed"),
        errors=count("error"),
        skipped=count("skipped"),
        added=changed("added"),
        modified=changed("modified"),
        dropped=changed("dropped"),
        operations_percent=percent(coverage.operations) if coverage else None,
        responses_percent=percent(coverage.responses) if coverage else None,
        lines_percent=lines_percent(record.code_coverage) if record.code_coverage else None,
    )


class ResultSummary(_Frozen):
    """A TestResult without its payload: no exchanges, logs, curl or warnings.

    What a list of one run's results needs, so a page of them stays small however large the
    requests and responses of the tests were. `position` is the result's place in the run.
    """

    position: int
    test_id: str
    operation_id: str | None
    status: TestStatus
    duration_ms: float
    message: str | None
    cause: Cause | None = None
    cause_detail: str | None = None
    cause_operation: str | None = None
    cause_status: int | None = None
    cause_signature: str | None = None
    trace_id: str | None = None
    started_at: str | None = None
    finished_at: str | None = None


class StatusCounts(_Frozen):
    """How many of a run's results have each status (the whole run, whatever the filter)."""

    passed: int = 0
    failed: int = 0
    error: int = 0
    skipped: int = 0


class ResultsPage(_Frozen):
    """One page of a run's results, in the order the run recorded them."""

    items: list[ResultSummary]
    total: int  # how many results match the filter, of which `items` is the page
    offset: int
    limit: int
    counts: StatusCounts  # for the whole run, so a view can badge every tab at once


class FailedCurl(_Frozen):
    """The curl command that reproduces one failed or errored test."""

    test_id: str
    cause: Cause | None
    curl: str


class FailedCurls(_Frozen):
    """The curl commands of a run's failed and errored tests, in the order the run recorded them.

    Cut at MAX_CURLS commands or MAX_CURL_CHARS characters: `total` counts every one that
    matched, so `truncated` (fewer items than total) says whether any were left out.
    """

    items: list[FailedCurl]
    total: int
    truncated: bool
