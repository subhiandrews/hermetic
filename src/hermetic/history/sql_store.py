"""SQL RunStore: PostgreSQL first, any database SQLAlchemy supports in principle (SQLite in tests).

The store never creates or changes tables: `hermetic db upgrade` does, from the migrations next
to this file. A store pointed at a database that was not initialised says so.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from typing import Any, cast

from pydantic import ValidationError
from sqlalchemy import Engine, Select, create_engine, delete, func, select
from sqlalchemy.exc import ArgumentError, IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, joinedload, selectinload
from sqlalchemy.pool import StaticPool

from hermetic.contract.coverage import RunCoverage
from hermetic.contract.record import (
    MAX_CURLS,
    RECENT_RUNS,
    Cause,
    FailedCurl,
    FailedCurls,
    ResultsPage,
    ResultSummary,
    RunCanary,
    RunRecord,
    RunSummary,
    ServiceSummary,
    StatusCounts,
    TestResult,
    TestStatus,
    summarize,
)
from hermetic.history.results import FAILING, capped_curls
from hermetic.history.sql_models import (
    AuditRow,
    OrgRow,
    PayloadRow,
    RunRow,
    ServiceRow,
    TestResultRow,
)
from hermetic.history.store import (
    LEGACY_ACTOR,
    Attribution,
    ResultNotFoundError,
    RunConflictError,
    RunNotFoundError,
    RunStoreError,
    is_valid_run_id,
    older_than,
)
from hermetic.service import is_valid_service

Summaries = list[RunSummary]  # aliases: `list` is shadowed by the method inside the class
Services = list[ServiceSummary]

PURGE_BATCH = 500  # runs removed in one transaction
HINT = "is the database initialised? run `hermetic db upgrade`"
_RUN_COLUMNS = (
    "schema_version",
    "run_id",
    "started_at",
    "finished_at",
    "target",
    "spec_hash",
    "service_version",
    "doc_hashes",
    "prompt_version",
    "tool_version",
    "changes",
    "auth",
    "unauthenticated",
    "generation",
    "outages",
    "cause_groups",
    "cause_groups_omitted",
    "spec_coverage",
    "code_coverage",
    "canary",
)
_RESULT_COLUMNS = (
    "test_id",
    "operation_id",
    "status",
    "duration_ms",
    "message",
    "cause",
    "cause_detail",
    "cause_operation",
    "cause_status",
    "cause_signature",
    "trace_id",
    "started_at",
    "finished_at",
)
_PAYLOAD_COLUMNS = ("exchanges", "logs", "curl", "warnings")


def sqlalchemy_url(location: str) -> str:
    """`location` as SQLAlchemy names it: a plain `postgresql://` URL means the psycopg 3 driver
    this package installs, not SQLAlchemy's default of psycopg2."""
    lowered = location.lower()
    for prefix in ("postgresql://", "postgres://"):
        if lowered.startswith(prefix):
            return "postgresql+psycopg://" + location[len(prefix) :]
    return location


def make_engine(location: str) -> Engine:
    """The engine for a database URL. A failure never quotes the URL: it carries a password."""
    try:
        url = sqlalchemy_url(location)
        if url.lower().startswith("sqlite") and url.rstrip("/").lower() in ("sqlite:", "sqlite"):
            # In memory: one connection shared by every thread, or each would see its own database.
            return create_engine(
                "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
            )
        return create_engine(url, pool_pre_ping=True)
    except (ArgumentError, ImportError, ValueError) as exc:  # ValueError: a bad port
        raise RunStoreError(f"invalid database URL ({type(exc).__name__})") from None


@contextmanager
def _database(action: str) -> Iterator[None]:
    """Turn a database failure into a RunStoreError. Its text is left out: SQLAlchemy quotes the
    statement and its parameters, which are run data."""
    try:
        yield
    except SQLAlchemyError as exc:
        raise RunStoreError(f"cannot {action} ({type(exc).__name__}): {HINT}") from None


def scrub(value: Any) -> Any:
    """`value` without NUL characters, which PostgreSQL cannot store in text or JSON. A response
    body that held one is kept, with U+FFFD in its place, rather than the run being lost."""
    if isinstance(value, str):
        return value.replace("\x00", "�")
    if isinstance(value, dict):
        return {scrub(key): scrub(item) for key, item in value.items()}
    if isinstance(value, list):
        return [scrub(item) for item in value]
    return value


def _recorded_event(
    record: RunRecord,
    org_id: int | None,
    who: Attribution,
    replaced: tuple[bool, int | None] | None = None,
) -> AuditRow:
    """The `run.recorded` event: the service and run id and who sent it, never a body. A run sent
    with the legacy shared token has no person or token, which the event says in words."""
    detail: dict[str, Any] = {"service": record.service, "run_id": record.run_id}
    if who.user_id is None:
        detail["actor"] = LEGACY_ACTOR
    else:
        detail["via_token"] = who.token_id
    if replaced is not None:  # the run this one took the place of, and who had recorded it
        detail["replaced"] = True
        detail["previous_recorded_by"] = replaced[1]
    return AuditRow(
        org_id=org_id,
        actor_user_id=who.user_id,
        action="run.recorded",
        target=f"run:{record.service}/{record.run_id}",
        detail=detail,
        source_ip=who.source_ip,
        created_at=who.now,
    )


def _columns(row: Any, names: tuple[str, ...]) -> dict[str, Any]:
    return {name: getattr(row, name) for name in names}


def _summary(row: Any) -> RunSummary:
    return RunSummary(
        service=row.name,
        run_id=row.run_id,
        started_at=row.started_at,
        target=row.target,
        spec_hash=row.spec_hash,
        service_version=row.service_version,
        passed=row.passed,
        failed=row.failed,
        errors=row.errors,
        skipped=row.skipped,
        added=row.added,
        modified=row.modified,
        dropped=row.dropped,
        operations_percent=row.operations_percent,
        responses_percent=row.responses_percent,
        lines_percent=row.lines_percent,
    )


def _summaries() -> Select[Any]:
    """The summary columns of every run with its service, newest first. Nothing large."""
    return cast(
        "Select[Any]",
        select(
            ServiceRow.name,
            RunRow.run_id,
            RunRow.started_at,
            RunRow.target,
            RunRow.spec_hash,
            RunRow.service_version,
            RunRow.passed,
            RunRow.failed,
            RunRow.errors,
            RunRow.skipped,
            RunRow.added,
            RunRow.modified,
            RunRow.dropped,
            RunRow.operations_percent,
            RunRow.responses_percent,
            RunRow.lines_percent,
        )
        .join(ServiceRow, ServiceRow.id == RunRow.service_id)
        .order_by(RunRow.started_at.desc(), RunRow.run_id.desc()),
    )


def find_service(session: Session, name: str) -> int | None:
    return session.scalar(select(ServiceRow.id).where(ServiceRow.name == name))


def ensure_service(session: Session, name: str, org_id: int | None) -> int:
    """The id of the service, filed now if it is new. Shared by the run and load stores."""
    found = find_service(session, name)
    if found is not None:
        return found
    try:
        with session.begin_nested():
            row = ServiceRow(name=name, org_id=org_id)
            session.add(row)
        return row.id
    except IntegrityError:  # another writer filed the service between our look and our insert
        found = session.scalar(select(ServiceRow.id).where(ServiceRow.name == name))
        assert found is not None
        return found


class SqlRunStore:
    def __init__(self, location: str) -> None:
        self._engine = make_engine(location)
        # A purge deletes by primary key, a transaction at a time. SQLite can give a new row the
        # key of a deleted one, so there a save waits; PostgreSQL never does.
        self.purge_needs_save_lock = self._engine.dialect.name == "sqlite"

    def save(self, record: RunRecord) -> None:
        self._save(record, None)

    def save_attributed(self, record: RunRecord, attribution: Attribution) -> None:
        self._save(record, attribution)

    def _save(self, record: RunRecord, attribution: Attribution | None) -> None:
        if not is_valid_run_id(record.run_id):
            raise RunStoreError(f"invalid run id: {record.run_id!r}")
        data = scrub(record.model_dump(mode="json"))
        summary = summarize(record)
        with (
            _database(f"write run {record.run_id}"),
            Session(self._engine) as session,
            session.begin(),
        ):
            org_id = session.scalar(select(OrgRow.id).order_by(OrgRow.id).limit(1))
            service_id = ensure_service(session, record.service, org_id)
            replaced = self._delete_run(
                session,
                service_id,
                record.run_id,
                only_by=attribution.user_id if attribution else None,
            )
            run = RunRow(
                service_id=service_id,
                org_id=org_id,
                status="failed" if summary.failed or summary.errors else "passed",
                passed=summary.passed,
                failed=summary.failed,
                errors=summary.errors,
                skipped=summary.skipped,
                added=summary.added,
                modified=summary.modified,
                dropped=summary.dropped,
                operations_percent=summary.operations_percent,
                responses_percent=summary.responses_percent,
                lines_percent=summary.lines_percent,
                recorded_by=attribution.user_id if attribution else None,
                via_token=attribution.token_id if attribution else None,
                **{name: data[name] for name in _RUN_COLUMNS},
            )
            run.results = [
                TestResultRow(
                    position=position,
                    payload=PayloadRow(**{name: result[name] for name in _PAYLOAD_COLUMNS}),
                    **{name: result[name] for name in _RESULT_COLUMNS},
                )
                for position, result in enumerate(data["results"])
            ]
            session.add(run)
            if attribution is not None:  # the event shares the run's transaction
                session.add(_recorded_event(record, org_id, attribution, replaced))

    def get(self, service: str, run_id: str) -> RunRecord:
        if not is_valid_service(service) or not is_valid_run_id(run_id):
            raise RunNotFoundError(f"no run {run_id!r} for service {service!r}")
        with _database(f"read run {run_id}"), Session(self._engine) as session:
            run = session.scalars(
                select(RunRow)
                .join(ServiceRow, ServiceRow.id == RunRow.service_id)
                .where(ServiceRow.name == service, RunRow.run_id == run_id)
                .options(selectinload(RunRow.results).joinedload(TestResultRow.payload))
            ).one_or_none()
            if run is None:
                raise RunNotFoundError(f"no run {run_id!r} for service {service!r}")
            data: dict[str, Any] = {name: getattr(run, name) for name in _RUN_COLUMNS}
            data["service"] = service
            data["results"] = [
                {
                    **{name: getattr(row, name) for name in _RESULT_COLUMNS},
                    **{name: getattr(row.payload, name) for name in _PAYLOAD_COLUMNS},
                }
                for row in run.results
            ]
        try:
            return RunRecord.model_validate(data)
        except ValidationError:  # its text quotes the data
            raise RunStoreError(f"run {run_id} is corrupt") from None

    def results(
        self,
        service: str,
        run_id: str,
        *,
        statuses: Sequence[TestStatus] | None = None,
        cause: Cause | None = None,
        limit: int,
        offset: int = 0,
    ) -> ResultsPage:
        with _database(f"read results of run {run_id}"), Session(self._engine) as session:
            run_pk = self._run_pk(session, service, run_id)
            by_status = session.execute(
                select(TestResultRow.status, func.count())
                .where(TestResultRow.run_pk == run_pk)
                .group_by(TestResultRow.status)
            ).all()
            counted = {row[0]: row[1] for row in by_status}
            filters = [TestResultRow.run_pk == run_pk]
            if statuses:
                filters.append(TestResultRow.status.in_(statuses))
            if cause is not None:
                filters.append(TestResultRow.cause == cause)
            total = session.scalar(select(func.count()).select_from(TestResultRow).where(*filters))
            rows = session.execute(
                select(TestResultRow)
                .where(*filters)
                .order_by(TestResultRow.position)
                .limit(limit)
                .offset(offset)
            ).scalars()  # the payload relationship is lazy and never touched
            try:
                items = [
                    ResultSummary.model_validate(
                        {"position": row.position, **_columns(row, _RESULT_COLUMNS)}
                    )
                    for row in rows
                ]
            except ValidationError:  # its text quotes the data
                raise RunStoreError(f"run {run_id} is corrupt") from None
        return ResultsPage(
            items=items,
            total=total or 0,
            offset=offset,
            limit=limit,
            counts=StatusCounts(
                passed=counted.get("passed", 0),
                failed=counted.get("failed", 0),
                error=counted.get("error", 0),
                skipped=counted.get("skipped", 0),
            ),
        )

    def result(self, service: str, run_id: str, test_id: str) -> TestResult:
        with _database(f"read result of run {run_id}"), Session(self._engine) as session:
            run_pk = self._run_pk(session, service, run_id)
            row = session.scalars(
                select(TestResultRow)
                .where(TestResultRow.run_pk == run_pk, TestResultRow.test_id == test_id)
                .options(joinedload(TestResultRow.payload))
                .order_by(TestResultRow.position)
                .limit(1)
            ).one_or_none()
            if row is None:
                raise ResultNotFoundError("no such result")
            data = {
                **_columns(row, _RESULT_COLUMNS),
                **_columns(row.payload, _PAYLOAD_COLUMNS),
            }
        try:
            return TestResult.model_validate(data)
        except ValidationError:
            raise RunStoreError(f"run {run_id} is corrupt") from None

    def curls(self, service: str, run_id: str, cause: Cause | None = None) -> FailedCurls:
        with _database(f"read curls of run {run_id}"), Session(self._engine) as session:
            run_pk = self._run_pk(session, service, run_id)
            filters = [
                TestResultRow.run_pk == run_pk,
                TestResultRow.status.in_(FAILING),
                PayloadRow.curl.is_not(None),
                PayloadRow.curl != "",
            ]
            if cause is not None:
                filters.append(TestResultRow.cause == cause)
            total = session.scalar(
                select(func.count())
                .select_from(TestResultRow)
                .join(PayloadRow, PayloadRow.result_id == TestResultRow.id)
                .where(*filters)
            )
            rows = session.execute(
                select(TestResultRow.test_id, TestResultRow.cause, PayloadRow.curl)
                .join(PayloadRow, PayloadRow.result_id == TestResultRow.id)
                .where(*filters)
                .order_by(TestResultRow.position)
                .limit(MAX_CURLS)
            ).all()
        try:
            found = [
                FailedCurl.model_validate({"test_id": t, "cause": c, "curl": u}) for t, c, u in rows
            ]
        except ValidationError:
            raise RunStoreError(f"run {run_id} is corrupt") from None
        return capped_curls(found, total or 0)

    def coverage(self, service: str, run_id: str) -> RunCoverage:
        with _database(f"read coverage of run {run_id}"), Session(self._engine) as session:
            run_pk = self._run_pk(session, service, run_id)
            # Only these columns: the run's results are not loaded.
            row = session.execute(
                select(RunRow.spec_coverage, RunRow.code_coverage).where(RunRow.id == run_pk)
            ).one()
        try:
            return RunCoverage.model_validate(
                {"spec": row.spec_coverage, "code": row.code_coverage}
            )
        except ValidationError:  # its text quotes the data
            raise RunStoreError(f"run {run_id} is corrupt") from None

    def canary(self, service: str, run_id: str) -> RunCanary:
        with _database(f"read canary of run {run_id}"), Session(self._engine) as session:
            run_pk = self._run_pk(session, service, run_id)
            # Only this column: the run's results are not loaded.
            found = session.scalar(select(RunRow.canary).where(RunRow.id == run_pk))
        try:
            return RunCanary.model_validate({"canary": found})
        except ValidationError:  # its text quotes the data
            raise RunStoreError(f"run {run_id} is corrupt") from None

    def _run_pk(self, session: Session, service: str, run_id: str) -> int:
        """The row id of the run, or RunNotFoundError (also for an id no run can have)."""
        if is_valid_service(service) and is_valid_run_id(run_id):
            found = session.scalar(
                select(RunRow.id)
                .join(ServiceRow, ServiceRow.id == RunRow.service_id)
                .where(ServiceRow.name == service, RunRow.run_id == run_id)
            )
            if found is not None:
                return found
        raise RunNotFoundError(f"no run {run_id!r} for service {service!r}")

    def list(self, service: str | None = None) -> Summaries:
        if service is not None and not is_valid_service(service):
            return []
        query = _summaries()
        if service is not None:
            query = query.where(ServiceRow.name == service)
        with _database("list runs"), Session(self._engine) as session:
            return [_summary(row) for row in session.execute(query)]

    def purge_before(self, cutoff: datetime) -> int:
        with _database("remove old runs"), Session(self._engine) as session:
            rows = session.execute(select(RunRow.id, RunRow.started_at)).all()
        old = [pk for pk, started_at in rows if older_than(started_at, cutoff)]
        for start in range(0, len(old), PURGE_BATCH):  # a transaction each, so none is long
            batch = old[start : start + PURGE_BATCH]
            with _database("remove old runs"), Session(self._engine) as session, session.begin():
                results = select(TestResultRow.id).where(TestResultRow.run_pk.in_(batch))
                session.execute(delete(PayloadRow).where(PayloadRow.result_id.in_(results)))
                session.execute(delete(TestResultRow).where(TestResultRow.run_pk.in_(batch)))
                session.execute(delete(RunRow).where(RunRow.id.in_(batch)))
        return len(old)

    def services(self) -> Services:
        counts = (
            select(ServiceRow.id, ServiceRow.name, func.count(RunRow.id))
            .join(RunRow, RunRow.service_id == ServiceRow.id)
            .group_by(ServiceRow.id, ServiceRow.name)
            .order_by(ServiceRow.name)
        )
        with _database("list services"), Session(self._engine) as session:
            found: Services = []
            for service_id, name, runs in session.execute(counts).all():
                recent = [
                    _summary(row)
                    for row in session.execute(
                        _summaries().where(RunRow.service_id == service_id).limit(RECENT_RUNS)
                    )
                ]
                if not recent:  # removed since they were counted
                    continue
                found.append(
                    ServiceSummary(service=name, runs=runs, latest=recent[0], recent=recent)
                )
            return found

    def _delete_run(
        self, session: Session, service_id: int, run_id: str, only_by: int | None = None
    ) -> tuple[bool, int | None] | None:
        """Remove an earlier run with this id, so saving it again replaces it. Answers None when
        there was none, else (True, who recorded it). With `only_by` (a person sending the run)
        a run recorded by anyone else is kept and `RunConflictError` raised: the shared token
        may still replace any run, as it always could."""
        found = session.execute(
            select(RunRow.id, RunRow.recorded_by).where(
                RunRow.service_id == service_id, RunRow.run_id == run_id
            )
        ).one_or_none()
        if found is None:
            return None
        old, previous = found
        if only_by is not None and previous != only_by:
            raise RunConflictError(f"run {run_id!r} was recorded by someone else")
        results = select(TestResultRow.id).where(TestResultRow.run_pk == old)
        session.execute(delete(PayloadRow).where(PayloadRow.result_id.in_(results)))
        session.execute(delete(TestResultRow).where(TestResultRow.run_pk == old))
        session.execute(delete(RunRow).where(RunRow.id == old))
        return True, previous
