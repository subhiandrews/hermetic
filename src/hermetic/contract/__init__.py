"""The contract between the CLI and the dashboard: the run record and what it is made of.

This package is the one home of the record and wire types (`record`, `coverage`, `usage`,
`service`). Rule: it imports only the standard library and pydantic, never anything else from
`hermetic` (a unit test enforces it), so the dashboard can be separated from the CLI without
dragging the engine along.

Versions:
- `SCHEMA_VERSION` is the version of the run record. Within a version, changes are additive and
  carry defaults, so older records still read. A breaking change (a rename, a removal, a retyped
  field, a changed meaning) bumps it. A server refuses a record newer than its own.
- `API_VERSION` is the version of the HTTP API's own shape (paths and envelopes), separate from
  the record.
"""

SCHEMA_VERSION = 1
API_VERSION = 1
