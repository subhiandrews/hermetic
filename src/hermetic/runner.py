"""Run orchestration: execute a suite, record the run, publish it."""

from __future__ import annotations

import logging
import secrets
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

from hermetic import __version__
from hermetic.coverage.models import SpecCoverage
from hermetic.coverage.spec import spec_coverage
from hermetic.execute import execute_suite
from hermetic.execute.auth import Auth
from hermetic.execute.causes import group_causes, label_causes
from hermetic.history import (
    GenerationUsage,
    RunRecord,
    RunStore,
    RunStoreError,
    SuiteChange,
    TestResult,
)
from hermetic.history.models import Outage
from hermetic.ingest import ServiceModel
from hermetic.logs import LogSource
from hermetic.redact import redact_url
from hermetic.report import ReportSink, SinkError
from hermetic.security.response import ResponseCheck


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
) -> RunRecord:
    """Execute the suite, save the run to the store, then publish it to every sink.

    With `logs`, each failing test carries what those sources printed while it ran. With a
    `model`, each test that did not pass carries its likely cause (`execute/causes.py`), and
    the record groups them.

    The record keeps which credentials were used by variable name, never their values, and
    whether the run chose to go without any (`unauthenticated`). With a `model`, the fields of
    the responses are checked against it unless `check_responses` is False.
    """
    started = datetime.now(UTC)
    responses = ResponseCheck(model, target) if model and check_responses else None
    outages: list[Outage] = []
    results = execute_suite(
        suite,
        target,
        timeout=timeout,
        mocks=mocks,
        auth=auth,
        responses=responses,
        logs=logs,
        outages=outages,
    )
    finished = datetime.now(UTC)
    if model is not None:  # which tests went wrong for which reason, read against the spec
        results = label_causes(results, model, target)
    cause_groups, cause_groups_omitted = group_causes(results)
    record = RunRecord(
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
    )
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
