"""SQL LoadStore: load runs in the `load_runs` table, beside the run history's own tables.

Like `SqlRunStore`, it never creates or changes tables (`hermetic db upgrade` does) and never
quotes the database's error text, which holds run data.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any

from pydantic import ValidationError
from sqlalchemy import ColumnElement, delete, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from hermetic.contract.load import LoadRun, LoadSummary, summarize_load
from hermetic.history.load_store import LoadConflictError, LoadNotFoundError, LoadStoreError
from hermetic.history.sql_models import AuditRow, LoadRunRow, OrgRow, ServiceRow
from hermetic.history.sql_store import HINT, PURGE_BATCH, ensure_service, make_engine, scrub
from hermetic.history.store import LEGACY_ACTOR, Attribution, is_valid_run_id, older_than
from hermetic.service import is_valid_service

Summaries = list[LoadSummary]  # alias: `list` is shadowed by the method inside the class

# The summary fields kept together in the `trend` column.
TREND_FIELDS = (
    "shape",
    "start_rps",
    "max_rps",
    "p99_typical_ms",
    "p99_worst_ms",
    "error_rate",
    "memory_start_bytes",
    "memory_end_bytes",
)


def _trend(summary: dict[str, Any]) -> dict[str, Any]:
    return {name: summary[name] for name in TREND_FIELDS}


def fill_load_trends(location: str) -> int:
    """Fill the `trend` column of load runs saved without it, from their stored records, and
    return how many were filled. A record that cannot be read is left as it is."""
    engine = make_engine(location)
    filled = 0
    with _database("fill load run trends"), Session(engine) as session:
        missing = session.scalars(select(LoadRunRow.id).where(LoadRunRow.trend.is_(None))).all()
    for pk in missing:  # one record at a time: each can be large
        with _database("fill load run trends"), Session(engine) as session, session.begin():
            record = session.scalar(select(LoadRunRow.record).where(LoadRunRow.id == pk))
            try:  # None for one removed since the list was read, which fails the same way
                run = LoadRun.model_validate(record)
            except ValidationError:
                continue
            trend = _trend(scrub(summarize_load(run).model_dump()))
            session.execute(update(LoadRunRow).where(LoadRunRow.id == pk).values(trend=trend))
            filled += 1
    return filled


@contextmanager
def _database(action: str) -> Iterator[None]:
    try:
        yield
    except SQLAlchemyError as exc:
        raise LoadStoreError(f"cannot {action} ({type(exc).__name__}): {HINT}") from None


def _recorded_event(
    run: LoadRun, org_id: int | None, who: Attribution, replaced: tuple[int | None] | None
) -> AuditRow:
    """The `load.recorded` event, shaped as `run.recorded` is: ids and who, never a body."""
    detail: dict[str, Any] = {"service": run.service, "load_id": run.load_id}
    if who.user_id is None:
        detail["actor"] = LEGACY_ACTOR
    else:
        detail["via_token"] = who.token_id
    if replaced is not None:
        detail["replaced"] = True
        detail["previous_recorded_by"] = replaced[0]
    return AuditRow(
        org_id=org_id,
        actor_user_id=who.user_id,
        action="load.recorded",
        target=f"load:{run.service}/{run.load_id}",
        detail=detail,
        source_ip=who.source_ip,
        created_at=who.now,
    )


class SqlLoadStore:
    def __init__(self, location: str) -> None:
        self._engine = make_engine(location)
        # As the run store: SQLite can give a new row the key of a deleted one.
        self.purge_needs_save_lock = self._engine.dialect.name == "sqlite"

    def save_load(self, run: LoadRun) -> None:
        self._save(run, None)

    def save_load_attributed(self, run: LoadRun, attribution: Attribution) -> None:
        self._save(run, attribution)

    def _save(self, run: LoadRun, who: Attribution | None) -> None:
        if not is_valid_service(run.service):
            raise LoadStoreError(f"invalid service id: {run.service!r}")
        if not is_valid_run_id(run.load_id):
            raise LoadStoreError(f"invalid load id: {run.load_id!r}")
        data = scrub(run.model_dump(mode="json"))
        summary = scrub(summarize_load(run).model_dump())
        with (
            _database(f"write load run {run.load_id}"),
            Session(self._engine) as session,
            session.begin(),
        ):
            org_id = session.scalar(select(OrgRow.id).order_by(OrgRow.id).limit(1))
            service_id = ensure_service(session, run.service, org_id)
            earlier = [LoadRunRow.service_id == service_id, LoadRunRow.load_id == run.load_id]
            replaced = self._sender_of_earlier(session, earlier)
            person = who.user_id if who else None
            if replaced is not None and person is not None and replaced[0] != person:
                raise LoadConflictError(f"load run {run.load_id!r} was recorded by someone else")
            # A person removes only their own even here: another server process may have saved
            # one since the check, and then the insert below meets it and is refused.
            mine = [] if person is None else [LoadRunRow.recorded_by == person]
            session.execute(delete(LoadRunRow).where(*earlier, *mine))
            session.add(
                LoadRunRow(
                    service_id=service_id,
                    org_id=org_id,
                    load_id=run.load_id,
                    kind=summary["kind"],
                    parent_run_id=summary["parent_run_id"],
                    started_at=summary["started_at"],
                    elapsed_s=summary["elapsed_s"],
                    budget_s=summary["budget_s"],
                    partial=summary["partial"],
                    stopped_because=summary["stopped_because"],
                    findings_count=summary["findings"],
                    peak_rps=summary["peak_rps"],
                    first_finding=summary["first_finding"],
                    trend=_trend(summary),
                    record=data,
                    recorded_by=person,
                    via_token=who.token_id if who else None,
                )
            )
            try:
                session.flush()
            except IntegrityError:  # its text quotes the data
                raise LoadConflictError(
                    f"load run {run.load_id!r} was saved at the same moment; send it again"
                ) from None
            if who is not None:  # the event shares the run's transaction
                session.add(_recorded_event(run, org_id, who, replaced))

    def _sender_of_earlier(
        self, session: Session, earlier: list[ColumnElement[bool]]
    ) -> tuple[int | None] | None:
        """(who sent it) for a load run already under this id, or None when there is none."""
        found = session.execute(select(LoadRunRow.recorded_by).where(*earlier)).one_or_none()
        return None if found is None else (found.recorded_by,)

    def get_load(self, service: str, load_id: str) -> LoadRun:
        if not is_valid_service(service) or not is_valid_run_id(load_id):
            raise LoadNotFoundError(f"no load run {load_id!r} for service {service!r}")
        with _database(f"read load run {load_id}"), Session(self._engine) as session:
            record: Any = session.scalar(
                select(LoadRunRow.record)
                .join(ServiceRow, ServiceRow.id == LoadRunRow.service_id)
                .where(ServiceRow.name == service, LoadRunRow.load_id == load_id)
            )
        if record is None:
            raise LoadNotFoundError(f"no load run {load_id!r} for service {service!r}")
        try:
            return LoadRun.model_validate(record)
        except ValidationError:  # its text quotes the data
            raise LoadStoreError(f"load run {load_id} is corrupt") from None

    def purge_before(self, cutoff: datetime) -> int:
        with _database("remove old load runs"), Session(self._engine) as session:
            rows = session.execute(select(LoadRunRow.id, LoadRunRow.started_at)).all()
        old = [pk for pk, started_at in rows if older_than(started_at, cutoff)]
        for start in range(0, len(old), PURGE_BATCH):  # a transaction each, so none is long
            batch = old[start : start + PURGE_BATCH]
            with (
                _database("remove old load runs"),
                Session(self._engine) as session,
                session.begin(),
            ):
                session.execute(delete(LoadRunRow).where(LoadRunRow.id.in_(batch)))
        return len(old)

    def list_loads(self, service: str | None = None, *, limit: int) -> Summaries:
        query = (
            select(
                ServiceRow.name,
                LoadRunRow.load_id,
                LoadRunRow.kind,
                LoadRunRow.parent_run_id,
                LoadRunRow.started_at,
                LoadRunRow.elapsed_s,
                LoadRunRow.budget_s,
                LoadRunRow.partial,
                LoadRunRow.stopped_because,
                LoadRunRow.findings_count,
                LoadRunRow.peak_rps,
                LoadRunRow.first_finding,
                LoadRunRow.trend,
            )
            .join(ServiceRow, ServiceRow.id == LoadRunRow.service_id)
            .order_by(LoadRunRow.started_at.desc(), LoadRunRow.load_id.desc())
            .limit(limit)
        )
        if service is not None:
            query = query.where(ServiceRow.name == service)
        with _database("list load runs"), Session(self._engine) as session:
            rows = session.execute(query).all()
        return [
            LoadSummary(
                **(row.trend or {}),
                service=row.name,
                load_id=row.load_id,
                kind=row.kind,
                parent_run_id=row.parent_run_id,
                started_at=row.started_at,
                elapsed_s=row.elapsed_s,
                budget_s=row.budget_s,
                partial=row.partial,
                stopped_because=row.stopped_because,
                findings=row.findings_count,
                peak_rps=row.peak_rps,
                first_finding=row.first_finding,
            )
            for row in rows
        ]
