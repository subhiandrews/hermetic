"""Run records: what one execution of a suite produced.

A re-export, so existing imports keep working; the definitions live in
`hermetic.contract.record`.
"""

from __future__ import annotations

from hermetic.contract.record import (
    DEFAULT_RESULT_LIMIT as DEFAULT_RESULT_LIMIT,
)
from hermetic.contract.record import (
    FIRST_CAUSE as FIRST_CAUSE,
)
from hermetic.contract.record import (
    MAX_CANARY_BREAKS as MAX_CANARY_BREAKS,
)
from hermetic.contract.record import (
    MAX_CANARY_TEXT as MAX_CANARY_TEXT,
)
from hermetic.contract.record import (
    MAX_CURL_CHARS as MAX_CURL_CHARS,
)
from hermetic.contract.record import (
    MAX_CURLS as MAX_CURLS,
)
from hermetic.contract.record import (
    MAX_RESULT_LIMIT as MAX_RESULT_LIMIT,
)
from hermetic.contract.record import (
    RECENT_RUNS as RECENT_RUNS,
)
from hermetic.contract.record import (
    RESPONSE_CHECK_PREFIX as RESPONSE_CHECK_PREFIX,
)
from hermetic.contract.record import (
    AuthScheme as AuthScheme,
)
from hermetic.contract.record import (
    AuthUse as AuthUse,
)
from hermetic.contract.record import (
    CanaryBreak as CanaryBreak,
)
from hermetic.contract.record import (
    CanaryKind as CanaryKind,
)
from hermetic.contract.record import (
    CanaryProbeReport as CanaryProbeReport,
)
from hermetic.contract.record import (
    CanaryReport as CanaryReport,
)
from hermetic.contract.record import (
    CanaryState as CanaryState,
)
from hermetic.contract.record import (
    Cause as Cause,
)
from hermetic.contract.record import (
    CauseGroup as CauseGroup,
)
from hermetic.contract.record import (
    ChangeKind as ChangeKind,
)
from hermetic.contract.record import (
    Exchange as Exchange,
)
from hermetic.contract.record import (
    FailedCurl as FailedCurl,
)
from hermetic.contract.record import (
    FailedCurls as FailedCurls,
)
from hermetic.contract.record import (
    LineMark as LineMark,
)
from hermetic.contract.record import (
    LogExcerpt as LogExcerpt,
)
from hermetic.contract.record import (
    NoResponse as NoResponse,
)
from hermetic.contract.record import (
    Outage as Outage,
)
from hermetic.contract.record import (
    ResultsPage as ResultsPage,
)
from hermetic.contract.record import (
    ResultSummary as ResultSummary,
)
from hermetic.contract.record import (
    RunCanary as RunCanary,
)
from hermetic.contract.record import (
    RunRecord as RunRecord,
)
from hermetic.contract.record import (
    RunSummary as RunSummary,
)
from hermetic.contract.record import (
    ServiceSummary as ServiceSummary,
)
from hermetic.contract.record import (
    StatusCounts as StatusCounts,
)
from hermetic.contract.record import (
    SuiteChange as SuiteChange,
)
from hermetic.contract.record import (
    TestResult as TestResult,
)
from hermetic.contract.record import (
    TestStatus as TestStatus,
)
from hermetic.contract.record import (
    first_causes_first as first_causes_first,
)
from hermetic.contract.record import (
    summarize as summarize,
)
