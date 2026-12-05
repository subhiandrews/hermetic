"""Personal API tokens, who recorded a run, and the legacy-token switch.

Only adds: a new table, nullable columns on `runs`, a defaulted column on `orgs` and an index.
"""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

BIG_ID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    op.create_table(
        "api_tokens",
        sa.Column("id", BIG_ID, primary_key=True, autoincrement=True),
        sa.Column("org_id", BIG_ID, sa.ForeignKey("orgs.id"), nullable=False),
        sa.Column("user_id", BIG_ID, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("prefix", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("last_used_at", sa.DateTime),
        sa.Column("revoked_at", sa.DateTime),
    )
    op.create_index("ix_api_tokens_user", "api_tokens", ["user_id"])
    # Who recorded a run and with which token; null for runs recorded before this and for those
    # recorded with the legacy shared token. No foreign keys: the history outlives the person.
    op.add_column("runs", sa.Column("recorded_by", BIG_ID))
    op.add_column("runs", sa.Column("via_token", BIG_ID))
    # The Owner's switch for the shared HERMETIC_API_TOKEN; on until they turn it off.
    op.add_column(
        "orgs",
        sa.Column("legacy_token_enabled", sa.Boolean, nullable=False, server_default=sa.true()),
    )
    op.create_index("ix_audit_events_action", "audit_events", ["action", "created_at"])
