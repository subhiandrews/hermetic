"""The interface between the generator and whatever writes test source."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from hermetic.ingest.models import DocFile, Operation


@dataclass(frozen=True)
class MockSurface:
    """A downstream mock a test may switch: its name and the errors it declares per operation."""

    name: str  # the NAME of `hermetic run --mock NAME=URL`
    errors: dict[str, list[str]]  # downstream operation id -> statuses it can be switched to


@dataclass(frozen=True)
class IdentityAccess:
    """The other identities a test may act as, and who may call one operation (see the access file).

    The default identity, which `hermetic_client` sends, is not in `names`.
    """

    names: tuple[str, ...]  # the NAMEs of `hermetic run --identity NAME=...`
    # Who may call this operation, "default" included, or None when the access file says nothing
    # about it. Then no test asserts a refusal for it.
    allowed: tuple[str, ...] | None


@dataclass(frozen=True)
class Rejection:
    """A test the validator refused, and why: sent back once so the author can correct it."""

    source: str  # what the author wrote
    reason: str  # the validator's message


@dataclass(frozen=True)
class AuthorRequest:
    operation: Operation
    service_title: str
    servers: list[str]
    docs: list[DocFile]
    reason: str  # why this test is being written now
    previous_source: str | None  # the test being replaced, if any
    mocks: tuple[MockSurface, ...] = ()  # empty: the test gets no `hermetic_mocks` fixture
    # What the operation requires (see Operation.required_security): empty when it needs no
    # credential, and then the test gets no `hermetic_anonymous` fixture.
    security: tuple[tuple[str, ...], ...] = ()
    # None: the run has no other identity, and the test gets no `hermetic_as` fixture.
    identities: IdentityAccess | None = None
    # Set only on the second try, after the validator refused the first answer.
    rejection: Rejection | None = None


@dataclass(frozen=True)
class AuthoredTest:
    source: str  # a complete pytest module
    note: str  # one line saying what the test covers or what changed


class SuiteAuthor(Protocol):
    """Writes one test module for one operation. The Claude agent is one implementation."""

    @property
    def prompt_version(self) -> str: ...

    def write_test(self, request: AuthorRequest) -> AuthoredTest: ...
