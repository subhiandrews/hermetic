"""Alembic's entry point. `hermetic db upgrade` runs it; the database URL arrives through
`config.attributes["url"]`, never a file, so no password is written anywhere."""

from alembic import context

from hermetic.history.sql_models import Base
from hermetic.history.sql_store import make_engine

engine = make_engine(context.config.attributes["url"])
with engine.connect() as connection:
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()
