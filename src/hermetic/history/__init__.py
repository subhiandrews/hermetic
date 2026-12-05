"""Run history: records of suite executions and the stores that keep them."""

import os
from pathlib import Path

from hermetic.contract.record import (
    AuthUse,
    Cause,
    Exchange,
    FailedCurl,
    FailedCurls,
    ResultsPage,
    ResultSummary,
    RunCanary,
    RunRecord,
    RunSummary,
    ServiceSummary,
    StatusCounts,
    SuiteChange,
    TestResult,
    TestStatus,
    summarize,
)
from hermetic.history.extras import needs_dashboard_extra
from hermetic.history.file_store import FileRunStore
from hermetic.history.http_store import HttpRunStore
from hermetic.history.location import is_database_url
from hermetic.history.store import (
    ResultNotFoundError,
    RunConflictError,
    RunNotFoundError,
    RunStore,
    RunStoreError,
    is_valid_run_id,
)
from hermetic.usage import GenerationUsage

API_TOKEN_ENV = "HERMETIC_API_TOKEN"


def _open_database(location: str) -> RunStore:
    with needs_dashboard_extra():  # SQLAlchemy comes with the dashboard extra
        from hermetic.history.sql_store import SqlRunStore

        return SqlRunStore(location)


def open_store(location: Path | str) -> RunStore:
    """The run store at `location`: a database URL (postgresql://, sqlite:///), a Hermetic
    server's address (http:// or https://) or a history directory. Callers depend on RunStore,
    not the class. A server's API token comes from the HERMETIC_API_TOKEN environment variable."""
    where = str(location)
    if is_database_url(where):
        return _open_database(where)
    if where.lower().startswith(("http://", "https://")):
        return HttpRunStore(where, token=os.environ.get(API_TOKEN_ENV) or None)
    if "://" in where:  # another database: make_engine refuses the scheme without quoting it
        return _open_database(where)
    return FileRunStore(Path(location))


__all__ = [
    "API_TOKEN_ENV",
    "AuthUse",
    "Cause",
    "Exchange",
    "FailedCurl",
    "FailedCurls",
    "FileRunStore",
    "GenerationUsage",
    "HttpRunStore",
    "ResultNotFoundError",
    "ResultSummary",
    "ResultsPage",
    "RunCanary",
    "RunConflictError",
    "RunNotFoundError",
    "RunRecord",
    "RunStore",
    "RunStoreError",
    "RunSummary",
    "ServiceSummary",
    "StatusCounts",
    "SuiteChange",
    "TestResult",
    "TestStatus",
    "is_valid_run_id",
    "open_store",
    "summarize",
]
