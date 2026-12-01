"""A rejected or failed test no longer throws away the operations that were finished."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from hermetic.cli import app
from hermetic.diffing.manifest import file_name_for, load_manifest
from hermetic.generate import (
    AuthoredTest,
    AuthorRequest,
    GenerateError,
    OperationFailure,
    generate_suite,
)
from hermetic.generate.suite import MANIFEST_NAME
from hermetic.ingest import ingest
from tests.fakes import FakeAuthor, good_source

PETSTORE = Path(__file__).parent.parent / "fixtures" / "petstore" / "openapi.json"
runner = CliRunner()


def test_a_rejected_test_leaves_the_others_written(tmp_path: Path) -> None:
    model = ingest(PETSTORE)
    ids = [op.operation_id for op in model.operations]
    author = FakeAuthor()
    author.source_for["addPet"] = "import os\n"
    suite = tmp_path / "suite"
    failures: list[OperationFailure] = []
    changes = generate_suite(model, author, suite, failures=failures)
    assert [f.operation_id for f in failures] == ["addPet"]
    assert "rejected: importing `os`" in failures[0].message
    assert len(changes) == len(ids) - 1 and all(c.kind == "added" for c in changes)
    assert not (suite / file_name_for("addPet")).exists()
    assert set(load_manifest(suite / MANIFEST_NAME).entries) == set(ids) - {"addPet"}
    assert len(author.requests) == len(ids) + 1  # every call, and addPet's second try


def test_the_next_run_authors_only_the_operation_that_failed(tmp_path: Path) -> None:
    model = ingest(PETSTORE)
    suite = tmp_path / "suite"
    broken = FakeAuthor()
    broken.fail_on = "addPet"
    failures: list[OperationFailure] = []
    generate_suite(model, broken, suite, failures=failures)
    assert "could not write a test for 'addPet'" in failures[0].message
    again = FakeAuthor()
    changes = generate_suite(model, again, suite)
    assert [r.operation.operation_id for r in again.requests] == ["addPet"]
    assert [c.test_id for c in changes] == [file_name_for("addPet")]


def test_failures_are_listed_in_spec_order_and_added_to_the_given_list(tmp_path: Path) -> None:
    model = ingest(PETSTORE)
    first, second, *_ = (o.operation_id for o in model.operations)
    author = FakeAuthor()
    author.source_for[first] = "import os\n"
    author.source_for[second] = "import sys\n"
    failures = [OperationFailure("earlier", "kept")]
    generate_suite(model, author, tmp_path / "suite", failures=failures)
    assert [f.operation_id for f in failures] == ["earlier", first, second]


def test_a_failed_rewrite_keeps_the_old_test_and_its_manifest_entry(tmp_path: Path) -> None:
    model = ingest(PETSTORE)
    suite = tmp_path / "suite"
    generate_suite(model, FakeAuthor("1"), suite)
    old = load_manifest(suite / MANIFEST_NAME).entries["addPet"]
    author = FakeAuthor("2")  # a new prompt version rewrites every test
    author.source_for["addPet"] = "import os\n"
    failures: list[OperationFailure] = []
    changes = generate_suite(model, author, suite, failures=failures)
    assert [f.operation_id for f in failures] == ["addPet"]
    assert (suite / file_name_for("addPet")).read_text() == good_source("addPet")
    entries = load_manifest(suite / MANIFEST_NAME).entries
    assert entries["addPet"] == old and entries["getPetById"].prompt_version == "2"
    assert file_name_for("addPet") not in {c.test_id for c in changes}


def test_a_removed_operation_is_still_dropped_when_another_fails(tmp_path: Path) -> None:
    suite = tmp_path / "suite"
    generate_suite(ingest(PETSTORE), FakeAuthor(), suite)
    author = FakeAuthor("2")
    author.source_for["addPet"] = "import os\n"
    model = ingest(PETSTORE)
    gone = model.model_copy(
        update={"operations": [o for o in model.operations if o.operation_id != "deletePet"]}
    )
    failures: list[OperationFailure] = []
    changes = generate_suite(gone, author, suite, failures=failures)
    assert "dropped" in {c.kind for c in changes}
    assert not (suite / file_name_for("deletePet")).exists()
    assert "deletePet" not in load_manifest(suite / MANIFEST_NAME).entries
    assert [f.operation_id for f in failures] == ["addPet"]


def test_without_a_failures_list_the_first_failure_still_raises(tmp_path: Path) -> None:
    author = FakeAuthor()
    author.source_for["addPet"] = "import os\n"
    with pytest.raises(GenerateError, match="'addPet' rejected"):
        generate_suite(ingest(PETSTORE), author, tmp_path / "suite")
    assert not (tmp_path / "suite").exists()


def test_generate_reports_what_failed_writes_the_rest_and_exits_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    author = FakeAuthor()
    author.source_for["addPet"] = "import os\n"
    monkeypatch.setattr("hermetic.cli.make_author", lambda model=None: author)
    suite = tmp_path / "suite"
    result = runner.invoke(app, ["generate", str(PETSTORE), "--suite", str(suite)])
    assert result.exit_code == 2
    assert "'addPet' rejected: importing `os`" in result.output
    assert "1 operation(s) have no test; the others were written" in result.output
    assert "added:" in result.output
    assert not (suite / file_name_for("addPet")).exists()
    assert (suite / file_name_for("getPetById")).exists()


def test_run_generate_writes_the_rest_but_does_not_run_a_suite_with_a_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    author = FakeAuthor()
    author.source_for["addPet"] = "import os\n"
    monkeypatch.setattr("hermetic.cli.make_author", lambda model=None: author)
    suite = tmp_path / "suite"
    history = tmp_path / "history"
    result = runner.invoke(
        app,
        [
            "run", str(suite), "--target", "http://127.0.0.1:9", "--service", "svc",
            "--spec", str(PETSTORE), "--no-auth", "--generate", "--history-dir", str(history),
        ],
    )  # fmt: skip
    assert result.exit_code == 2
    assert "1 operation(s) have no test" in result.output
    assert (suite / file_name_for("getPetById")).exists()
    assert not history.exists()  # nothing was run, so nothing was recorded


def test_nothing_written_is_not_reported_as_up_to_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    author = FakeAuthor()
    for operation in ingest(PETSTORE).operations:
        author.source_for[operation.operation_id] = "import os\n"
    monkeypatch.setattr("hermetic.cli.make_author", lambda model=None: author)
    suite = tmp_path / "suite"
    result = runner.invoke(app, ["generate", str(PETSTORE), "--suite", str(suite)])
    assert result.exit_code == 2 and "have no test" in result.output
    assert "up to date" not in result.output
    run = runner.invoke(
        app,
        [
            "run", str(suite), "--target", "http://127.0.0.1:9", "--service", "svc",
            "--spec", str(PETSTORE), "--no-auth", "--generate",
            "--history-dir", str(tmp_path / "history"),
        ],
    )  # fmt: skip
    assert run.exit_code == 2 and "up to date" not in run.output


def test_a_rejected_test_gets_one_more_try_with_the_reason(tmp_path: Path) -> None:
    author = FakeAuthor()
    author.source_for["addPet"] = "import os\n"
    author.retry_source_for["addPet"] = good_source("addPet")
    suite = tmp_path / "suite"
    generate_suite(ingest(PETSTORE), author, suite)  # no failures list: it must not raise
    assert (suite / file_name_for("addPet")).read_text() == good_source("addPet")
    tries = [r for r in author.requests if r.operation.operation_id == "addPet"]
    assert [r.rejection is not None for r in tries] == [False, True]
    assert tries[1].rejection is not None
    assert tries[1].rejection.source == "import os\n"
    assert "importing `os`" in tries[1].rejection.reason
    others = [r for r in author.requests if r.operation.operation_id != "addPet"]
    assert all(r.rejection is None for r in others) and len(others) == len(author.requests) - 2


def test_a_second_rejection_is_final_and_reports_the_second_reason(tmp_path: Path) -> None:
    author = FakeAuthor()
    author.source_for["addPet"] = "import os\n"
    author.retry_source_for["addPet"] = "import sys\n"
    with pytest.raises(GenerateError, match=r"'addPet' rejected: importing `sys`.*second try"):
        generate_suite(ingest(PETSTORE), author, tmp_path / "suite")
    assert len([r for r in author.requests if r.operation.operation_id == "addPet"]) == 2


def test_an_author_failure_is_not_retried(tmp_path: Path) -> None:
    author = FakeAuthor()
    author.fail_on = "addPet"
    failures: list[OperationFailure] = []
    generate_suite(ingest(PETSTORE), author, tmp_path / "suite", failures=failures)
    assert [r.rejection for r in author.requests if r.operation.operation_id == "addPet"] == [None]
    assert "could not write a test for 'addPet'" in failures[0].message


def test_a_failure_on_the_second_try_is_an_author_failure(tmp_path: Path) -> None:
    class FailsOnRetry(FakeAuthor):
        def write_test(self, request: AuthorRequest) -> AuthoredTest:
            if request.rejection is not None:
                raise RuntimeError("the agent is unavailable")
            return super().write_test(request)

    author = FailsOnRetry()
    author.source_for["addPet"] = "import os\n"
    failures: list[OperationFailure] = []
    generate_suite(ingest(PETSTORE), author, tmp_path / "suite", failures=failures)
    assert "could not write a test for 'addPet': the agent is unavailable" in failures[0].message
