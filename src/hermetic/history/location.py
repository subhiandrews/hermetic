"""What a run-history location names. Imports nothing heavy, so the CLI can ask without the
dashboard extra installed."""


def is_database_url(location: str) -> bool:
    """Whether `location` names a database (as opposed to a directory or a server)."""
    return location.lower().startswith(("postgresql://", "postgres://", "postgresql+", "sqlite:"))
