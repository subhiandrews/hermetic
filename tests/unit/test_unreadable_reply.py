"""A reply no test can be read from is sent back once, like a test the validator refused."""

from __future__ import annotations

from pathlib import Path

import pytest

from hermetic.agent.claude import AuthorResponseError, build_prompt, parse_response
from hermetic.diffing.manifest import file_name_for
from hermetic.generate import (
    AuthoredTest,
    AuthorRequest,
    GenerateError,
    OperationFailure,
    Rejection,
    UnreadableReply,
    generate_suite,
)
from hermetic.ingest import ingest
from tests.fakes import FakeAuthor, good_source

PETSTORE = Path(__file__).parent.parent / "fixtures" / "petstore" / "openapi.json"
TWO_BLOCKS = (
    "NOTE: covers it\n```python\nimport pytest\n```\nand a helper:\n```python\nx = 1\n```\n"
)


class Slips(FakeAuthor):
    """Answers `addPet` in a form that cannot be read: the first `times` times it is asked."""

    def __init__(self, times: int) -> None:
        super().__init__()
        self.times = times

    def write_test(self, request: AuthorRequest) -> AuthoredTest:
        if request.operation.operation_id == "addPet" and self.times:
            self.times -= 1
            self.requests.append(request)
            raise UnreadableReply("expected one python block, found 2", TWO_BLOCKS)
        return super().write_test(request)


def test_a_reply_with_two_blocks_says_what_was_wrong_and_what_was_said() -> None:
    with pytest.raises(UnreadableReply, match="expected one python block, found 2") as raised:
        parse_response(TWO_BLOCKS)
    assert raised.value.reply == TWO_BLOCKS
    assert isinstance(raised.value, AuthorResponseError)  # as before, for whoever catches that
    with pytest.raises(UnreadableReply, match="found 0"):
        parse_response("NOTE: I could not write it")


def test_an_unreadable_reply_gets_one_more_try_with_the_reason(tmp_path: Path) -> None:
    author = Slips(times=1)
    suite = tmp_path / "suite"
    generate_suite(ingest(PETSTORE), author, suite)  # no failures list: it must not raise
    assert (suite / file_name_for("addPet")).read_text() == good_source("addPet")
    first, second = (r for r in author.requests if r.operation.operation_id == "addPet")
    assert first.rejection is None
    assert second.rejection == Rejection(TWO_BLOCKS, "expected one python block, found 2")
    # the author is shown what it said and why it could not be used
    prompt = build_prompt(second)
    assert "expected one python block, found 2" in prompt and "and a helper:" in prompt


def test_a_second_unreadable_reply_is_final(tmp_path: Path) -> None:
    author = Slips(times=2)
    failures: list[OperationFailure] = []
    generate_suite(ingest(PETSTORE), author, tmp_path / "suite", failures=failures)
    assert len([r for r in author.requests if r.operation.operation_id == "addPet"]) == 2
    (failure,) = failures
    assert failure.message == (
        "could not write a test for 'addPet': expected one python block, found 2"
    )


def test_there_is_one_more_try_and_not_one_for_each_kind_of_slip(tmp_path: Path) -> None:
    # unreadable first, then a module the validator refuses: no third call
    author = Slips(times=1)
    author.source_for["addPet"] = "import os\n"
    with pytest.raises(GenerateError, match=r"'addPet' rejected: importing `os`.*second try"):
        generate_suite(ingest(PETSTORE), author, tmp_path / "suite")
    assert len([r for r in author.requests if r.operation.operation_id == "addPet"]) == 2
