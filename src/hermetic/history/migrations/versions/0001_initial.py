"""The run-history tables: services, runs, test results and their payloads.

Migrations only ever add (see "Database" in docs/architecture.md), so none has a downgrade.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
BIG_ID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    op.create_table(
        "services",
        sa.Column("id", BIG_ID, primary_key=True, autoincrement=True),
        sa.Column("name", sa.String(63), nullable=False, unique=True),
    )
    op.create_table(
        "runs",
        sa.Column("id", BIG_ID, primary_key=True, autoincrement=True),
        sa.Column("service_id", BIG_ID, sa.ForeignKey("services.id"), nullable=False),
        sa.Column("run_id", sa.String(128), nullable=False),
        sa.Column("started_at", sa.String(40), nullable=False),
        sa.Column("finished_at", sa.String(40), nullable=False),
        sa.Column("target", sa.Text, nullable=False),
        sa.Column("spec_hash", sa.String(128)),
        sa.Column("service_version", sa.String(128)),
        sa.Column("prompt_version", sa.String(128)),
        sa.Column("tool_version", sa.String(64), nullable=False),
        sa.Column("schema_version", sa.Integer, nullable=False),
        sa.Column("unauthenticated", sa.Boolean, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("passed", sa.Integer, nullable=False),
        sa.Column("failed", sa.Integer, nullable=False),
        sa.Column("errors", sa.Integer, nullable=False),
        sa.Column("skipped", sa.Integer, nullable=False),
        sa.Column("added", sa.Integer, nullable=False),
        sa.Column("modified", sa.Integer, nullable=False),
        sa.Column("dropped", sa.Integer, nullable=False),
        sa.Column("cause_groups_omitted", sa.Integer, nullable=False),
        sa.Column("doc_hashes", JSON, nullable=False),
        sa.Column("changes", JSON, nullable=False),
        sa.Column("auth", JSON, nullable=False),
        sa.Column("generation", JSON),
        sa.Column("outages", JSON, nullable=False),
        sa.Column("cause_groups", JSON, nullable=False),
        sa.UniqueConstraint("service_id", "run_id", name="uq_runs_service_run"),
    )
    op.create_index("ix_runs_service_started", "runs", ["service_id", "started_at"])
    op.create_index("ix_runs_started", "runs", ["started_at"])
    op.create_table(
        "test_results",
        sa.Column("id", BIG_ID, primary_key=True, autoincrement=True),
        sa.Column("run_pk", BIG_ID, sa.ForeignKey("runs.id"), nullable=False),
        sa.Column("position", sa.Integer, nullable=False),
        sa.Column("test_id", sa.Text, nullable=False),
        sa.Column("operation_id", sa.Text),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("duration_ms", sa.Float, nullable=False),
        sa.Column("message", sa.Text),
        sa.Column("cause", sa.String(32)),
        sa.Column("cause_detail", sa.Text),
        sa.Column("cause_operation", sa.Text),
        sa.Column("cause_status", sa.Integer),
        sa.Column("cause_signature", sa.Text),
        sa.Column("trace_id", sa.String(64)),
        sa.Column("started_at", sa.String(40)),
        sa.Column("finished_at", sa.String(40)),
    )
    op.create_index("ix_test_results_run_status", "test_results", ["run_pk", "status"])
    op.create_index("ix_test_results_cause", "test_results", ["cause"])
    op.create_table(
        "test_result_payloads",
        sa.Column("result_id", BIG_ID, sa.ForeignKey("test_results.id"), primary_key=True),
        sa.Column("exchanges", JSON, nullable=False),
        sa.Column("logs", JSON, nullable=False),
        sa.Column("curl", sa.Text),
        sa.Column("warnings", JSON, nullable=False),
    )
