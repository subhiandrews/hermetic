"""Members and invitations: the `invitations` table and when a member was last active.

Only adds: a new table and a nullable column on `memberships`.
"""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

BIG_ID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    op.create_table(
        "invitations",
        sa.Column("id", BIG_ID, primary_key=True, autoincrement=True),
        sa.Column("org_id", BIG_ID, sa.ForeignKey("orgs.id"), nullable=False),
        sa.Column("email", sa.String(254), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("invited_by", BIG_ID, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("expires_at", sa.DateTime, nullable=False),
        sa.Column("accepted_at", sa.DateTime),
        sa.Column("revoked_at", sa.DateTime),
        sa.CheckConstraint("role IN ('admin', 'developer', 'viewer')", name="ck_invitation_role"),
    )
    op.create_index("ix_invitations_org", "invitations", ["org_id"])
    # One open invitation per address and workspace: inviting again replaces its link.
    op.create_index(
        "uq_invitations_open",
        "invitations",
        ["org_id", "email"],
        unique=True,
        sqlite_where=sa.text("accepted_at IS NULL AND revoked_at IS NULL"),
        postgresql_where=sa.text("accepted_at IS NULL AND revoked_at IS NULL"),
    )
    op.add_column("memberships", sa.Column("last_active_at", sa.DateTime))
