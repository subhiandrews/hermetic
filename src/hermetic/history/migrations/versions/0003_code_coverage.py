"""How much of the service's own code a run executed, and its headline percentage for lists.

Only adds nullable columns: runs saved before this read as having no code coverage.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.add_column("runs", sa.Column("code_coverage", JSON))
    op.add_column("runs", sa.Column("lines_percent", sa.Float))
