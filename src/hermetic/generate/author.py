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
    """An answer that could not be used, and why: sent back once so the author can correct it.

    Either a test the validator refused, or a reply no test could be read from.
    """

    source: str  # what the author wrote
    reason: str  # the validator's message, or what was wrong with the reply's form


class UnreadableReply(Exception):
    """The author answered, but not in the form a test can be read from.

    A slip of form (two code blocks where one was asked for) is as easy to correct as a
    refused test, so it is sent back once in the same way. An author raises this, and not
    another error, only when asking again can help; `reply` is what it said.
    """

    def __init__(self, message: str, reply: str) -> None:
        super().__init__(message)
        self.reply = reply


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
    # The operations a test of this one may need to call (diffing/related.py): the creators of
    # its parent resources and its siblings. Empty: the request has no <related> block.
    related: tuple[Operation, ...] = ()
    # Set only on the second try, after the first answer could not be used.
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
