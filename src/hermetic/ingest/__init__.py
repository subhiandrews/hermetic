"""Ingest stage: spec and docs in, ServiceModel out."""

from __future__ import annotations

import logging
from pathlib import Path

from pydantic import ValidationError

from hermetic.ingest.docs import load_docs
from hermetic.ingest.errors import IngestError
from hermetic.ingest.models import ServiceModel
from hermetic.ingest.openapi import (
    build_operations_and_schemes,
    canonical_hash,
    load_spec_file,
    validate_spec,
    validate_swagger2,
)
from hermetic.ingest.repair import repair
from hermetic.ingest.swagger2 import upgrade

__all__ = ["IngestError", "ServiceModel", "ingest"]

_logger = logging.getLogger("hermetic.ingest")


def printable(text: str) -> str:
    """Spec text for a terminal: a path in a note is whatever the spec's author typed."""
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in text)


def ingest(spec_path: Path, docs_dir: Path | None = None) -> ServiceModel:
    """Build a ServiceModel from an OpenAPI 3.x or Swagger 2.0 file and an optional docs
    directory (a 2.0 file is converted first; see docs/architecture.md)."""
    spec = load_spec_file(spec_path)
    for note in repair(spec):  # said, not silent: the spec was read as other than written
        _logger.warning("spec: %s", printable(note))
    if "swagger" in spec:
        validate_swagger2(spec)
        try:
            spec = upgrade(spec)
        except (KeyError, TypeError, ValueError, AttributeError, RecursionError) as exc:
            # A valid 2.0 document the converter did not expect; say so, not a traceback.
            raise IngestError(
                f"cannot convert the Swagger 2.0 document ({type(exc).__name__}: {exc})"
            ) from exc
    validate_spec(spec)
    try:  # the operation models can reject a valid spec too, so the builder is inside it
        operations, security_schemes = build_operations_and_schemes(spec)
        return ServiceModel(
            title=spec["info"]["title"],
            version=spec["info"]["version"],
            openapi_version=spec["openapi"],
            servers=[server["url"] for server in spec.get("servers", [])],
            operations=operations,
            docs=load_docs(docs_dir) if docs_dir is not None else [],
            spec_hash=canonical_hash(spec),
            security_schemes=security_schemes,
        )
    except ValidationError as exc:  # backstop: a valid spec shape the model does not hold
        raise IngestError(f"the spec does not fit the service model: {exc}") from exc
