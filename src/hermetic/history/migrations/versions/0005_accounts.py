"""Accounts: workspaces, users, memberships, email tokens, sessions and the audit trail.

Only adds: new tables, and a nullable `org_id` on `services` and `runs`. The columns stay null
until the first workspace is created, which attributes the existing rows to it (see
`SqlAccountStore.verify_email`); a migration cannot, since no workspace exists yet.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
BIG_ID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    op.create_table(
        "orgs",
        sa.Column("id", BIG_ID, primary_key=True, autoincrement=True),
        sa.Column("singleton", sa.Integer, nullable=False, server_default=sa.text("1")),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        # One workspace per install for now: the same value in every row makes a second one a
        # unique violation, so two racing verifications cannot both create one.
        sa.UniqueConstraint("singleton", name="uq_orgs_singleton"),
    )
    op.create_table(
        "users",
        sa.Column("id", BIG_ID, primary_key=True, autoincrement=True),
        sa.Column("email", sa.String(254), nullable=False, unique=True),
        sa.Column("name", sa.String(200)),
        sa.Column("password_hash", sa.Text),
        sa.Column("verified_at", sa.DateTime),
        sa.Column("created_at", sa.DateTime, nullable=False),
    )
    op.create_table(
        "memberships",
        sa.Column("id", BIG_ID, primary_key=True, autoincrement=True),
        sa.Column("user_id", BIG_ID, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("org_id", BIG_ID, sa.ForeignKey("orgs.id"), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.UniqueConstraint("user_id", "org_id", name="uq_memberships_user_org"),
        sa.CheckConstraint("role IN ('owner', 'admin', 'developer', 'viewer')", name="ck_role"),
    )
    op.create_index(
        "uq_memberships_one_owner",
        "memberships",
        ["org_id"],
        unique=True,
        sqlite_where=sa.text("role = 'owner'"),
        postgresql_where=sa.text("role = 'owner'"),
    )
    op.create_table(
        "email_tokens",
        sa.Column("id", BIG_ID, primary_key=True, autoincrement=True),
        sa.Column("user_id", BIG_ID, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("data", JSON),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("expires_at", sa.DateTime, nullable=False),
        sa.Column("used_at", sa.DateTime),
        sa.CheckConstraint("kind IN ('verification', 'reset')", name="ck_kind"),
    )
    op.create_index("ix_email_tokens_user", "email_tokens", ["user_id"])
    op.create_table(
        "sessions",
        sa.Column("id", BIG_ID, primary_key=True, autoincrement=True),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("user_id", BIG_ID, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("last_seen_at", sa.DateTime, nullable=False),
        sa.Column("expires_at", sa.DateTime, nullable=False),
    )
    op.create_index("ix_sessions_user", "sessions", ["user_id"])
    op.create_table(
        "audit_events",
        sa.Column("id", BIG_ID, primary_key=True, autoincrement=True),
        sa.Column("org_id", BIG_ID),
        sa.Column("actor_user_id", BIG_ID),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("target", sa.String(255)),
        sa.Column("detail", JSON, nullable=False),
        sa.Column("source_ip", sa.String(64)),
        sa.Column("created_at", sa.DateTime, nullable=False),
    )
    op.create_index("ix_audit_events_created", "audit_events", ["created_at"])
    op.create_index("ix_audit_events_actor", "audit_events", ["actor_user_id", "created_at"])
    op.add_column("services", sa.Column("org_id", BIG_ID))
    op.add_column("runs", sa.Column("org_id", BIG_ID))
