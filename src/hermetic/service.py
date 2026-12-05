"""Service ids: the name a microservice's runs and tests are grouped under.

A re-export, so existing imports keep working; the definitions live in
`hermetic.contract.service`.
"""

from __future__ import annotations

from hermetic.contract.service import (
    DEFAULT_SERVICE as DEFAULT_SERVICE,
)
from hermetic.contract.service import (
    SERVICE_PATTERN as SERVICE_PATTERN,
)
from hermetic.contract.service import (
    InvalidServiceError as InvalidServiceError,
)
from hermetic.contract.service import (
    is_valid_service as is_valid_service,
)
from hermetic.contract.service import (
    resolve_service as resolve_service,
)
from hermetic.contract.service import (
    slugify as slugify,
)
