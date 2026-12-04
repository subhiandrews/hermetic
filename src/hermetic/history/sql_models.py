"""The tables behind SqlRunStore.

The migrations in `migrations/versions` are the schema of record; these classes are how the
store reads and writes it, and a test checks that the two agree. The shape is a narrow core that
lists and filters read (`services`, `runs`, `test_results`) and a side table the detail view alone
reads (`test_result_payloads`: exchanges, logs, curl, warnings), so a list never touches the
large data.

Every change to these tables must be additive (a new table, or a new column that is nullable or
has a default); see "Database" in docs/architecture.md.
"""

from __future__ import annotations

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

# JSONB on PostgreSQL (compressed, indexable); the portable JSON type elsewhere.
Json = JSON().with_variant(JSONB(), "postgresql")
# A 64-bit key, except on SQLite, where only INTEGER PRIMARY KEY is a self-assigning row id.
BigId = BigInteger().with_variant(Integer(), "sqlite")


class Base(DeclarativeBase):
    pass


class ServiceRow(Base):
    __tablename__ = "services"

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(63), unique=True)


class RunRow(Base):
    __tablename__ = "runs"
    __table_args__ = (
        UniqueConstraint("service_id", "run_id", name="uq_runs_service_run"),
        Index("ix_runs_service_started", "service_id", "started_at"),
        Index("ix_runs_started", "started_at"),
    )

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    service_id: Mapped[int] = mapped_column(BigId, ForeignKey("services.id"))
    run_id: Mapped[str] = mapped_column(String(128))
    # Kept as the text the run recorded (ISO 8601), so a record reads back exactly as written.
    started_at: Mapped[str] = mapped_column(String(40))
    finished_at: Mapped[str] = mapped_column(String(40))
    target: Mapped[str] = mapped_column(Text)
    spec_hash: Mapped[str | None] = mapped_column(String(128))
    service_version: Mapped[str | None] = mapped_column(Text)  # info.version has no length limit
    prompt_version: Mapped[str | None] = mapped_column(String(128))
    tool_version: Mapped[str] = mapped_column(String(64))
    schema_version: Mapped[int] = mapped_column(Integer)
    unauthenticated: Mapped[bool] = mapped_column(Boolean)
    # "failed" when any test failed or errored, else "passed". Worked out when the run is saved.
    status: Mapped[str] = mapped_column(String(16))
    passed: Mapped[int] = mapped_column(Integer)
    failed: Mapped[int] = mapped_column(Integer)
    errors: Mapped[int] = mapped_column(Integer)
    skipped: Mapped[int] = mapped_column(Integer)
    added: Mapped[int] = mapped_column(Integer)
    modified: Mapped[int] = mapped_column(Integer)
    dropped: Mapped[int] = mapped_column(Integer)
    cause_groups_omitted: Mapped[int] = mapped_column(Integer)
    # What the run says about itself, small next to its results: read with the run, never listed.
    doc_hashes: Mapped[object] = mapped_column(Json)
    changes: Mapped[object] = mapped_column(Json)
    auth: Mapped[object] = mapped_column(Json)
    generation: Mapped[object | None] = mapped_column(Json)
    outages: Mapped[object] = mapped_column(Json)
    cause_groups: Mapped[object] = mapped_column(Json)
    # Added by migration 0002; null for runs saved before it and for runs without a spec.
    spec_coverage: Mapped[object | None] = mapped_column(Json)
    operations_percent: Mapped[float | None] = mapped_column(Float)
    responses_percent: Mapped[float | None] = mapped_column(Float)
    # Added by migration 0003; null for runs saved before it and for runs without --coverage.
    code_coverage: Mapped[object | None] = mapped_column(Json)
    lines_percent: Mapped[float | None] = mapped_column(Float)
    # Added by migration 0004; null for runs saved before it and for runs without a canary.
    canary: Mapped[object | None] = mapped_column(Json)

    results: Mapped[list[TestResultRow]] = relationship(order_by="TestResultRow.position")


class TestResultRow(Base):
    __test__ = False  # not a pytest class, despite the name
    __tablename__ = "test_results"
    __table_args__ = (
        Index("ix_test_results_run_status", "run_pk", "status"),
        Index("ix_test_results_cause", "cause"),
    )

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    run_pk: Mapped[int] = mapped_column(BigId, ForeignKey("runs.id"))
    position: Mapped[int] = mapped_column(Integer)  # its place in the run's results
    test_id: Mapped[str] = mapped_column(Text)
    operation_id: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16))
    duration_ms: Mapped[float] = mapped_column(Float)
    message: Mapped[str | None] = mapped_column(Text)
    cause: Mapped[str | None] = mapped_column(String(32))
    cause_detail: Mapped[str | None] = mapped_column(Text)
    cause_operation: Mapped[str | None] = mapped_column(Text)
    cause_status: Mapped[int | None] = mapped_column(Integer)
    cause_signature: Mapped[str | None] = mapped_column(Text)
    trace_id: Mapped[str | None] = mapped_column(String(64))
    started_at: Mapped[str | None] = mapped_column(String(40))
    finished_at: Mapped[str | None] = mapped_column(String(40))

    payload: Mapped[PayloadRow] = relationship(uselist=False)


class PayloadRow(Base):
    __tablename__ = "test_result_payloads"

    result_id: Mapped[int] = mapped_column(BigId, ForeignKey("test_results.id"), primary_key=True)
    exchanges: Mapped[object] = mapped_column(Json)
    logs: Mapped[object] = mapped_column(Json)
    curl: Mapped[str | None] = mapped_column(Text)
    warnings: Mapped[object] = mapped_column(Json)
