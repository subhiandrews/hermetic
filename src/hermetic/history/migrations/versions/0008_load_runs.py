"""Load runs: the records of non-functional runs (stress, soak, ...).

Only adds: a new table and its indexes. Nothing existing changes.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

BIG_ID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "load_runs",
        sa.Column("id", BIG_ID, primary_key=True, autoincrement=True),
        sa.Column("service_id", BIG_ID, sa.ForeignKey("services.id"), nullable=False),
        sa.Column("org_id", BIG_ID),
        sa.Column("load_id", sa.String(128), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("parent_run_id", sa.String(128)),
        sa.Column("started_at", sa.String(40), nullable=False),
        sa.Column("elapsed_s", sa.Float, nullable=False),
        sa.Column("budget_s", sa.Float, nullable=False),
        sa.Column("partial", sa.Boolean, nullable=False),
        sa.Column("stopped_because", sa.String(32), nullable=False),
        sa.Column("findings_count", sa.Integer, nullable=False),
        sa.Column("peak_rps", sa.Float, nullable=False),
        sa.Column("first_finding", sa.Text),
        sa.Column("record", JSON, nullable=False),
        sa.UniqueConstraint("service_id", "load_id", name="uq_load_runs_service_load"),
    )
    op.create_index("ix_load_runs_service_started", "load_runs", ["service_id", "started_at"])
    op.create_index("ix_load_runs_started", "load_runs", ["started_at"])
