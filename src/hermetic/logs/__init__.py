"""Service logs: read what the service under test printed, and put it on failing tests."""

from hermetic.logs.attach import attach_logs
from hermetic.logs.docker import DockerLogs
from hermetic.logs.sources import (
    LogLine,
    LogRead,
    LogSource,
    LogSourceError,
    LogSourceFactory,
    load_log_sources,
)

BUILTIN_LOG_SOURCES: dict[str, LogSourceFactory] = {"docker": DockerLogs}

__all__ = [
    "BUILTIN_LOG_SOURCES",
    "DockerLogs",
    "LogLine",
    "LogRead",
    "LogSource",
    "LogSourceError",
    "LogSourceFactory",
    "attach_logs",
    "load_log_sources",
]
