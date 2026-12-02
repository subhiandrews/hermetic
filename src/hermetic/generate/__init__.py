"""Generate stage: write and update the test suite from the service model."""

from __future__ import annotations

from hermetic.diffing.manifest import Manifest, ManifestEntry, ManifestError
from hermetic.generate.author import (
    AuthoredTest,
    AuthorRequest,
    MockSurface,
    Rejection,
    SuiteAuthor,
    UnreadableReply,
)
from hermetic.generate.mocks import mock_surface
from hermetic.generate.suite import (
    GenerateError,
    OperationFailure,
    generate_suite,
    pending_changes,
)

__all__ = [
    "AuthorRequest",
    "AuthoredTest",
    "GenerateError",
    "Manifest",
    "ManifestEntry",
    "ManifestError",
    "MockSurface",
    "OperationFailure",
    "Rejection",
    "SuiteAuthor",
    "UnreadableReply",
    "generate_suite",
    "mock_surface",
    "pending_changes",
]
