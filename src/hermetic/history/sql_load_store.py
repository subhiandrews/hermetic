"""SQL LoadStore: load runs in the `load_runs` table, beside the run history's own tables.

Like `SqlRunStore`, it never creates or changes tables (`hermetic db upgrade` does) and never
quotes the database's error text, which holds run data.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from pydantic import ValidationError
from sqlalchemy import delete, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from hermetic.contract.load import LoadRun, LoadSummary, summarize_load
from hermetic.history.load_store import LoadNotFoundError, LoadStoreError
from hermetic.history.sql_models import LoadRunRow, OrgRow, ServiceRow
from hermetic.history.sql_store import HINT, ensure_service, make_engine, scrub
from hermetic.history.store import is_valid_run_id
from hermetic.service import is_valid_service

Summaries = list[LoadSummary]  # alias: `list` is shadowed by the method inside the class


@contextmanager
def _database(action: str) -> Iterator[None]:
    try:
        yield
    except SQLAlchemyError as exc:
        raise LoadStoreError(f"cannot {action} ({type(exc).__name__}): {HINT}") from None


class SqlLoadStore:
    def __init__(self, location: str) -> None:
        self._engine = make_engine(location)

    def save_load(self, run: LoadRun) -> None:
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
            session.execute(
                delete(LoadRunRow).where(
                    LoadRunRow.service_id == service_id, LoadRunRow.load_id == run.load_id
                )
            )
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
                    record=data,
                )
            )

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
