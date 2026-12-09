"""Run orchestration: execute a suite, record the run, publish it."""

from __future__ import annotations

import logging
import secrets
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from hermetic import __version__
from hermetic.contract import SCHEMA_VERSION
from hermetic.contract.coverage import CodeCoverage, SpecCoverage
from hermetic.contract.record import CanaryBreak, CanaryProbeReport, CanaryReport, Outage
from hermetic.coverage.sources import CoverageSource, bounded, failed
from hermetic.coverage.spec import spec_coverage
from hermetic.execute import execute_suite
from hermetic.execute.auth import Auth
from hermetic.execute.canary import (
    CanaryOperation,
    choose_canary,
    choose_tolerant,
    has_default_credential,
    unavailable,
)
from hermetic.execute.causes import group_causes, label_causes
from hermetic.history import (
    GenerationUsage,
    RunRecord,
    RunStore,
    RunStoreError,
    SuiteChange,
    TestResult,
)
from hermetic.ingest import ServiceModel
from hermetic.keep import DEFAULT_KEEP, KeepBodies, trim_run
from hermetic.logs import LogSource
from hermetic.redact import mask_prose, redact_url, url_secrets
from hermetic.report import ReportSink, SinkError
from hermetic.security.response import ResponseCheck
from hermetic.service_checks import ServiceChecks


def new_run_id(now: datetime) -> str:
    """Sortable by time, with a random tail so two runs in one second do not collide."""
    return f"{now.astimezone(UTC):%Y%m%dT%H%M%SZ}-{secrets.token_hex(3)}"


_logger = logging.getLogger(__name__)


def _coverage_or_none(
    model: ServiceModel, results: list[TestResult], target: str
) -> SpecCoverage | None:
    """Spec coverage is informational: if it cannot be worked out, the run is still recorded."""
    try:
        return spec_coverage(model, results, target)
    except Exception:  # informational: the run is still recorded
        _logger.warning("spec coverage could not be worked out", exc_info=True)
        return None


def _canary_choice(
    model: ServiceModel | None, auth: Auth | None
) -> tuple[list[CanaryOperation], list[CanaryProbeReport]]:
    """The canary operations to send (strict, then tolerant), and a report for each that has none.

    The canary is informational: a fault choosing one is logged and recorded as the reason.
    """
    if model is None:
        reason = "there is no --spec to choose a canary operation from"
        return [], [unavailable(reason), unavailable(reason, kind="tolerant")]
    credential = has_default_credential(auth)
    chosen: list[CanaryOperation] = []
    missing: list[CanaryProbeReport] = []
    kinds: list[tuple[Literal["strict", "tolerant"], Callable[..., CanaryOperation | str]]] = [
        ("strict", choose_canary),
        ("tolerant", choose_tolerant),
    ]
    for kind, choose in kinds:
        try:
            found = choose(model, has_credential=credential)
        except Exception:  # informational: the run goes on without it
            _logger.warning("the %s service canary could not be chosen", kind, exc_info=True)
            missing.append(unavailable("choosing the canary operation failed", None, kind))
            continue
        if isinstance(found, str):
            missing.append(unavailable(found, None, kind))
        else:
            chosen.append(found)
    return chosen, missing


def _canary_report(probes: list[CanaryProbeReport], *, fail_on_break: bool) -> CanaryReport:
    """The run's canaries, the strict one first.

    `fails_run` is set when `fail_on_break` is on and a watched canary recorded a break; a canary
    that was unavailable has no break and never fails the run.
    """
    ordered = sorted(probes, key=lambda p: p.kind != "strict")
    return CanaryReport(
        canaries=ordered,
        fails_run=fail_on_break and any(p.state == "watched" and p.breaks for p in ordered),
    )


def first_break(canary: CanaryReport) -> tuple[CanaryProbeReport, CanaryBreak] | None:
    """The earliest recorded break of a run's canaries and the canary that saw it, or None.

    Earliest by the time it was sent; the strict canary first on a tie or when no time is known.
    """
    found = [(p, b) for p in canary.canaries if p.state == "watched" for b in p.breaks]
    return min(found, key=lambda pair: pair[1].at or "~", default=None)


class _CodeCoverage:
    """Runs the run's coverage source, which is informational: nothing it does may lose the run.

    A source is third-party code that runs in this process. Whatever it raises is logged, masked
    like any text a source could quote, and recorded on the run as the reason there are no numbers.
    """

    def __init__(
        self, label: str, source: CoverageSource, secrets: Callable[[], set[str] | frozenset[str]]
    ) -> None:
        self._label = label
        self._source = source
        # Asked each time something is masked: a login can fetch a token while the tests run.
        self._secrets = secrets

    def _failure(self, what: str, exc: Exception) -> CodeCoverage:
        record = failed(self._label, mask_prose(str(exc), self._secrets()) or type(exc).__name__)
        _logger.warning("code coverage source %s failed at %s: %s", self._label, what, record.error)
        return record

    def begin(self) -> CodeCoverage | None:
        """None when the source began; else the failure to record, and `collect` is not asked."""
        try:
            self._source.begin()
        except Exception as exc:  # a third-party source can fail in any way
            return self._failure("begin", exc)
        return None

    def collect(self) -> CodeCoverage:
        try:
            return bounded(self._label, self._source.collect(), self._secrets())
        except Exception as exc:  # a third-party source can fail in any way
            return self._failure("collect", exc)


def run_suite(
    suite: Path,
    target: str,
    store: RunStore,
    sinks: list[ReportSink],
    *,
    service: str,
    model: ServiceModel | None = None,
    changes: list[SuiteChange] | None = None,
    prompt_version: str | None = None,
    timeout: float = 30.0,
    mocks: dict[str, str] | None = None,
    auth: Auth | None = None,
    unauthenticated: bool = False,
    generation: GenerationUsage | None = None,
    check_responses: bool = True,
    logs: Mapping[str, LogSource] | None = None,
    coverage: tuple[str, CoverageSource] | None = None,
    canary: bool = True,
    fail_on_break: bool = False,
    keep: KeepBodies = DEFAULT_KEEP,
    service_checks: bool = False,
    health: Sequence[str] = (),
) -> RunRecord:
    """Execute the suite, save the run to the store, then publish it to every sink.

    With `logs`, each failing test carries what those sources printed while it ran. With a
    `model`, each test that did not pass carries its likely cause (`execute/causes.py`), and
    the record groups them. With `coverage` (a label and a source), the source is told when the
    tests begin and asked for the service's code coverage when they end; whatever it does, the run
    is recorded, with the reason when it failed.

    With `canary` (the default), two safe reads of the spec (a strict one and a tolerant one that
    asks for an id that cannot exist) are sent after every test and the run records the first
    test after which the service stopped answering each (`execute/canary.py`); they need a
    `model`, and without a read to use the record says so. They change no result. With
    `fail_on_break`, a recorded break also sets `record.canary.fails_run`, which the caller turns
    into a failing exit code; no test's status or cause changes.

    `keep` says which request and response bodies and log lines the saved and published record
    holds (`keep.py`); it is applied last, so causes and coverage are read from all of them.

    With `service_checks`, health, telemetry and TLS are checked beside the tests
    (`service_checks.py`; `health` names more probe paths), and their results follow the tests'.

    The record keeps which credentials were used by variable name, never their values, and
    whether the run chose to go without any (`unauthenticated`). With a `model`, the fields of
    the responses are checked against it unless `check_responses` is False.
    """
    started = datetime.now(UTC)
    responses = ResponseCheck(model, target) if model and check_responses else None
    outages: list[Outage] = []
    code = None
    code_failed: CodeCoverage | None = None
    if coverage is not None:

        def secrets() -> set[str]:
            return url_secrets(target).everything() | (auth.all_secrets() if auth else set())

        code = _CodeCoverage(coverage[0], coverage[1], secrets)
        code_failed = code.begin()
    canary_ops, canary_missing = _canary_choice(model, auth) if canary else ([], [])
    canary_reports: list[CanaryProbeReport] = []
    checks = None
    if service_checks:
        checks = ServiceChecks(
            model,
            target,
            health=health,
            timeout=timeout,
            secrets=lambda: auth.all_secrets() if auth else frozenset(),
        )
        checks.before()
    stopped = checks is not None and checks.rejected
    if stopped:
        results = []  # the tests' client would refuse the certificate too: the check says so once
    else:
        results = execute_suite(
            suite,
            target,
            timeout=timeout,
            mocks=mocks,
            auth=auth,
            responses=responses,
            logs=logs,
            outages=outages,
            canary=canary_ops,
            canary_reports=canary_reports,
        )
    if checks is not None:
        results = [*results, *checks.after(results, started, logs or {})]
    finished = datetime.now(UTC)
    code_coverage = code_failed or (code.collect() if code else None)
    if model is not None:  # which tests went wrong for which reason, read against the spec
        results = label_causes(results, model, target)
    cause_groups, cause_groups_omitted = group_causes(results)
    record = RunRecord(
        schema_version=SCHEMA_VERSION,
        service=service,
        run_id=new_run_id(started),
        started_at=started.isoformat(),
        finished_at=finished.isoformat(),
        target=redact_url(target),
        spec_hash=model.spec_hash if model else None,
        service_version=model.version if model else None,
        doc_hashes={doc.path: doc.sha256 for doc in model.docs} if model else {},
        prompt_version=prompt_version,
        tool_version=__version__,
        results=results,
        changes=changes or [],
        auth=auth.recorded_uses() if auth else [],
        unauthenticated=unauthenticated,
        generation=generation,
        outages=outages,
        cause_groups=cause_groups,
        cause_groups_omitted=cause_groups_omitted,
        spec_coverage=_coverage_or_none(model, results, target) if model else None,
        code_coverage=code_coverage,
        canary=_canary_report([*canary_missing, *canary_reports], fail_on_break=fail_on_break)
        if canary and not stopped
        else None,
    )
    record = trim_run(record, keep)
    try:
        store.save(record)
    except RunStoreError as exc:
        exc.record = record
        raise
    failures: list[str] = []
    for sink in sinks:  # one broken sink must not stop the others
        try:
            sink.publish(record)
        except Exception as exc:  # a third-party sink can fail in any way
            failures.append(f"{type(sink).__name__}: {exc}")
    if failures:
        raise SinkError(
            f"run {record.run_id} was saved, but publishing failed: {'; '.join(failures)}",
            record,
        )
    return record
