"""What a run covered: of the spec (see `spec.py`) and of the service's own code (see `sources.py`
and `reports.py`); `models.py` has the recorded shape of both.

Only the pieces a coverage source plugin needs are imported here. `spec.py` reads the run history,
which reads `models.py`, so it is left out to keep this package free of an import cycle.
"""

from hermetic.contract.coverage import CodeCoverage, FileCoverage
from hermetic.coverage.sources import (
    CoverageSource,
    CoverageSourceError,
    CoverageSourceFactory,
)

__all__ = [
    "CodeCoverage",
    "CoverageSource",
    "CoverageSourceError",
    "CoverageSourceFactory",
    "FileCoverage",
]
