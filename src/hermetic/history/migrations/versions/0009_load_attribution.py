"""Who sent a load run, and with which token, as 0007 added for runs.

Only adds: two nullable columns. Load runs saved before it have neither.
"""

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None

BIG_ID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    op.add_column("load_runs", sa.Column("recorded_by", BIG_ID))
    op.add_column("load_runs", sa.Column("via_token", BIG_ID))
