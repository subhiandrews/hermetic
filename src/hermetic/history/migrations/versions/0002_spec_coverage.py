"""What each run covered of the spec, and its headline percentages for lists.

Only adds nullable columns: runs saved before this read as having no spec coverage.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.add_column("runs", sa.Column("spec_coverage", JSON))
    op.add_column("runs", sa.Column("operations_percent", sa.Float))
    op.add_column("runs", sa.Column("responses_percent", sa.Float))
