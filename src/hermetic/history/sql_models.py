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

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Dialect,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
    text,
    true,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

# JSONB on PostgreSQL (compressed, indexable); the portable JSON type elsewhere.
Json = JSON().with_variant(JSONB(), "postgresql")
# A 64-bit key, except on SQLite, where only INTEGER PRIMARY KEY is a self-assigning row id.
BigId = BigInteger().with_variant(Integer(), "sqlite")


class UtcDateTime(TypeDecorator[datetime]):
    """A moment kept as UTC without a zone, so SQLite and PostgreSQL read back the same value
    (SQLite drops a zone), and read as an aware UTC datetime."""

    impl = DateTime()
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return None if value is None else value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: Any, dialect: Dialect) -> datetime | None:
        return None if value is None else value.replace(tzinfo=UTC)


class Base(DeclarativeBase):
    pass


class ServiceRow(Base):
    __tablename__ = "services"

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(63), unique=True)
    # Added by migration 0005 (a plain column: SQLite cannot add a foreign key to a table); null
    # until the first workspace exists.
    org_id: Mapped[int | None] = mapped_column(BigId)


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
    # Added by migration 0005; the workspace the run belongs to (null before there is one).
    org_id: Mapped[int | None] = mapped_column(BigId)
    # Added by migration 0007: the person and the personal token that recorded the run. Null for
    # runs recorded before it and for runs recorded with the legacy shared token.
    recorded_by: Mapped[int | None] = mapped_column(BigId)
    via_token: Mapped[int | None] = mapped_column(BigId)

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


class LoadRunRow(Base):
    """A load run (migration 0008): the columns a list reads, and the whole record beside them.
    A load run is capped in size, so it is one JSON value, not a table per list."""

    __tablename__ = "load_runs"
    __table_args__ = (
        UniqueConstraint("service_id", "load_id", name="uq_load_runs_service_load"),
        Index("ix_load_runs_service_started", "service_id", "started_at"),
        Index("ix_load_runs_started", "started_at"),
    )

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    service_id: Mapped[int] = mapped_column(BigId, ForeignKey("services.id"))
    org_id: Mapped[int | None] = mapped_column(BigId)
    load_id: Mapped[str] = mapped_column(String(128))
    kind: Mapped[str] = mapped_column(String(32))
    parent_run_id: Mapped[str | None] = mapped_column(String(128))
    started_at: Mapped[str] = mapped_column(String(40))  # the text the run recorded
    elapsed_s: Mapped[float] = mapped_column(Float)
    budget_s: Mapped[float] = mapped_column(Float)
    partial: Mapped[bool] = mapped_column(Boolean)
    stopped_because: Mapped[str] = mapped_column(String(32))
    findings_count: Mapped[int] = mapped_column(Integer)
    peak_rps: Mapped[float] = mapped_column(Float)
    first_finding: Mapped[str | None] = mapped_column(Text)
    record: Mapped[object] = mapped_column(Json)
    # Added by migration 0009, as 0007 added them to runs: who sent it, and with which token.
    recorded_by: Mapped[int | None] = mapped_column(BigId)
    via_token: Mapped[int | None] = mapped_column(BigId)
    # Added by migration 0010: the summary fields in `TREND_FIELDS`. NULL until filled in.
    trend: Mapped[object | None] = mapped_column(Json)


# --- accounts (migration 0005): see "Accounts" in docs/architecture.md ---


class OrgRow(Base):
    __tablename__ = "orgs"
    # One workspace per install (phase 2a), enforced by the database: every row has the same
    # `singleton`, so a second insert is a unique violation even when two verifications race.
    __table_args__ = (UniqueConstraint("singleton", name="uq_orgs_singleton"),)

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    singleton: Mapped[int] = mapped_column(Integer, default=1, server_default=text("1"))
    name: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    # Added by migration 0007: whether the shared HERMETIC_API_TOKEN may still record runs.
    legacy_token_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())


class UserRow(Base):
    __tablename__ = "users"

    # The stable internal id: history and the audit trail refer to it, never to the email.
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(254), unique=True)  # lower case
    name: Mapped[str | None] = mapped_column(String(200))
    password_hash: Mapped[str | None] = mapped_column(Text)  # null for an identity-provider user
    verified_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())


class MembershipRow(Base):
    __tablename__ = "memberships"
    __table_args__ = (
        UniqueConstraint("user_id", "org_id", name="uq_memberships_user_org"),
        # Exactly one Owner per workspace, enforced by the database as well as the code.
        Index(
            "uq_memberships_one_owner",
            "org_id",
            unique=True,
            sqlite_where=text("role = 'owner'"),
            postgresql_where=text("role = 'owner'"),
        ),
        CheckConstraint("role IN ('owner', 'admin', 'developer', 'viewer')", name="ck_role"),
    )

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigId, ForeignKey("users.id"))
    org_id: Mapped[int] = mapped_column(BigId, ForeignKey("orgs.id"))
    role: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    # Added by migration 0006: when the person last used a session (written with its last-seen
    # time, so at most once a minute); null until they have.
    last_active_at: Mapped[datetime | None] = mapped_column(UtcDateTime())


class EmailTokenRow(Base):
    __tablename__ = "email_tokens"
    __table_args__ = (
        Index("ix_email_tokens_user", "user_id"),
        CheckConstraint("kind IN ('verification', 'reset')", name="ck_kind"),
    )

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigId, ForeignKey("users.id"))
    kind: Mapped[str] = mapped_column(String(16))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)  # SHA-256 hex; never the token
    data: Mapped[object | None] = mapped_column(Json)  # a registration's workspace name
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    expires_at: Mapped[datetime] = mapped_column(UtcDateTime())
    used_at: Mapped[datetime | None] = mapped_column(UtcDateTime())


class SessionRow(Base):
    __tablename__ = "sessions"
    __table_args__ = (Index("ix_sessions_user", "user_id"),)

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)  # SHA-256 hex of the cookie
    user_id: Mapped[int] = mapped_column(BigId, ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    last_seen_at: Mapped[datetime] = mapped_column(UtcDateTime())
    expires_at: Mapped[datetime] = mapped_column(UtcDateTime())  # the absolute limit


class AuditRow(Base):
    __tablename__ = "audit_events"
    __table_args__ = (
        Index("ix_audit_events_created", "created_at"),
        Index("ix_audit_events_actor", "actor_user_id", "created_at"),
        Index("ix_audit_events_action", "action", "created_at"),  # added by migration 0007
    )

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    org_id: Mapped[int | None] = mapped_column(BigId)
    # No foreign key: an entry outlives the person it names and never blocks removing them.
    actor_user_id: Mapped[int | None] = mapped_column(BigId)
    action: Mapped[str] = mapped_column(String(64))
    target: Mapped[str | None] = mapped_column(String(255))
    detail: Mapped[object] = mapped_column(Json)  # no secret or password; an email only on invite.*
    source_ip: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())


class InvitationRow(Base):
    """An invitation to a workspace (migration 0006). One open row per (workspace, address); a
    resend replaces `token_hash`, so the earlier link stops working."""

    __tablename__ = "invitations"
    __table_args__ = (
        Index("ix_invitations_org", "org_id"),
        Index(
            "uq_invitations_open",
            "org_id",
            "email",
            unique=True,
            sqlite_where=text("accepted_at IS NULL AND revoked_at IS NULL"),
            postgresql_where=text("accepted_at IS NULL AND revoked_at IS NULL"),
        ),
        # Never the Owner: that role is granted only by a transfer.
        CheckConstraint("role IN ('admin', 'developer', 'viewer')", name="ck_invitation_role"),
    )

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    org_id: Mapped[int] = mapped_column(BigId, ForeignKey("orgs.id"))
    email: Mapped[str] = mapped_column(String(254))  # lower case
    role: Mapped[str] = mapped_column(String(16))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)  # SHA-256 hex; never the token
    invited_by: Mapped[int] = mapped_column(BigId, ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    expires_at: Mapped[datetime] = mapped_column(UtcDateTime())
    accepted_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    revoked_at: Mapped[datetime | None] = mapped_column(UtcDateTime())


class ApiTokenRow(Base):
    """A personal API token (migration 0007). Only the hash of the secret is kept; `prefix` is
    its first characters, to tell one token from another in a list."""

    __tablename__ = "api_tokens"
    __table_args__ = (Index("ix_api_tokens_user", "user_id"),)

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    org_id: Mapped[int] = mapped_column(BigId, ForeignKey("orgs.id"))
    user_id: Mapped[int] = mapped_column(BigId, ForeignKey("users.id"))
    name: Mapped[str] = mapped_column(String(100))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)  # SHA-256 hex; never the token
    prefix: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    last_used_at: Mapped[datetime | None] = mapped_column(UtcDateTime())  # at most once a minute
    revoked_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
