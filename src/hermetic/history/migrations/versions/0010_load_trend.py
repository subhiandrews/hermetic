"""The figures a chart over many load runs reads, beside the other summary columns.

Only adds: one nullable column. `hermetic db upgrade` fills it for runs saved before it.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None

JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.add_column("load_runs", sa.Column("trend", JSON))
