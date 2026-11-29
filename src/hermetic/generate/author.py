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


@dataclass(frozen=True)
class AuthoredTest:
    source: str  # a complete pytest module
    note: str  # one line saying what the test covers or what changed


class SuiteAuthor(Protocol):
    """Writes one test module for one operation. The Claude agent is one implementation."""

    @property
    def prompt_version(self) -> str: ...

    def write_test(self, request: AuthorRequest) -> AuthoredTest: ...
