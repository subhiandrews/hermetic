"""The access file: which identities may call which operation, written by people.

`<suite>/.hermetic/access.json` is committed, beside the test manifest. The spec cannot say who
may call an operation in a way that fits every service (OpenAPI has scopes, not roles), so this
file does. An operation with no entry has no recorded answer, and then no test asserts a
refusal for it: Hermetic never asserts a refusal it was not told to expect.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

from hermetic.identity import DEFAULT_IDENTITY, NAME

ACCESS_NAME = Path(".hermetic") / "access.json"
ACCESS_VERSION = 1
MAX_ACCESS_BYTES = 1024 * 1024
MAX_ALLOWED = 64


class AccessError(Exception):
    """The access file cannot be read, or holds something that is not an access entry."""


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class AccessEntry(_Frozen):
    # The identities that may call the operation. Any other identity of the run is expected to
    # be refused: an empty list means nobody the run has may call it.
    allow: list[str]
    # "manual" is kept as it is; a later step may replace "found" entries, as the manifest does.
    origin: Literal["manual", "found"] = "manual"

    @field_validator("allow")
    @classmethod
    def _names(cls, names: list[str]) -> list[str]:
        if len(names) > MAX_ALLOWED or len(set(names)) != len(names):
            raise ValueError("allow holds too many names, or one twice")
        # The names `--identity` takes, and "default": the identity `--auth` gives.
        if not all(name == DEFAULT_IDENTITY or NAME.match(name) for name in names):
            raise ValueError("allow holds a name that is not an identity name")
        return names


class AccessFile(_Frozen):
    version: int = ACCESS_VERSION
    operations: dict[str, AccessEntry] = {}  # operationId -> who may call it


def load_access(path: Path) -> AccessFile:
    """Read the access file; a missing file is an empty one (nothing is known)."""
    if path.is_symlink() or path.parent.is_symlink():  # committed and untrusted: no links
        raise AccessError(f"access file {path} or its directory is a symlink")
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return AccessFile()
    except OSError as exc:
        raise AccessError(f"cannot read access file {path}: {exc}") from exc
    if size > MAX_ACCESS_BYTES:
        raise AccessError(f"access file {path} is larger than {MAX_ACCESS_BYTES} bytes")
    try:
        access = AccessFile.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except ValidationError as exc:  # its text quotes the input, so never echo it
        raise AccessError(f"access file {path} is not valid: {exc.error_count()} errors") from exc
    except (OSError, ValueError, RecursionError) as exc:
        raise AccessError(f"access file {path} is not valid: {type(exc).__name__}") from exc
    if access.version != ACCESS_VERSION:
        raise AccessError(
            f"access file {path} has version {access.version}; expected {ACCESS_VERSION}"
        )
    return access


def save_access(path: Path, access: AccessFile) -> None:
    """Write the access file, atomically, with the keys sorted so a diff shows what changed."""
    if path.is_symlink() or path.parent.is_symlink():
        raise AccessError(f"access file {path} or its directory is a symlink")
    text = json.dumps(access.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"
    if len(text.encode("utf-8")) > MAX_ACCESS_BYTES:
        raise AccessError(f"the access file would be larger than {MAX_ACCESS_BYTES} bytes")
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=".access-", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.write(text)
        os.chmod(name, 0o644)  # mkstemp makes it 0600; the access file is committed and shared
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise
