"""`hermetic generate --check`: what would change, without a model call or a write."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hermetic.cli import app
from hermetic.diffing.manifest import file_name_for
from tests.fakes import FakeAuthor

PETSTORE = Path(__file__).parent.parent / "fixtures" / "petstore" / "openapi.json"
runner = CliRunner()


def generated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *options: str
) -> tuple[Path, Path, FakeAuthor]:
    """A spec of its own and the suite `generate` writes for it, with the author that wrote it."""
    author = FakeAuthor()
    monkeypatch.setattr("hermetic.cli.make_author", lambda model=None: author)
    spec = tmp_path / "openapi.json"
    spec.write_text(PETSTORE.read_text())
    suite = tmp_path / "suite"
    written = runner.invoke(app, ["generate", str(spec), "--suite", str(suite), *options])
    assert written.exit_code == 0, written.output
    author.requests.clear()
    return spec, suite, author


def snapshot(suite: Path) -> dict[str, bytes]:
    return {str(p.relative_to(suite)): p.read_bytes() for p in suite.rglob("*") if p.is_file()}


def test_check_passes_on_a_suite_that_matches_the_spec_and_asks_no_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec, suite, author = generated(tmp_path, monkeypatch)
    before = snapshot(suite)
    result = runner.invoke(app, ["generate", str(spec), "--suite", str(suite), "--check"])
    assert result.exit_code == 0, result.output
    assert "suite is up to date" in result.output
    assert author.requests == []
    assert snapshot(suite) == before


def test_check_lists_what_a_changed_spec_would_change_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec, suite, author = generated(tmp_path, monkeypatch, "--no-security")
    before = snapshot(suite)
    document = json.loads(spec.read_text())
    del document["paths"]["/store/inventory"]  # getInventory
    document["paths"]["/pet"]["post"]["summary"] = "Add a pet, differently"  # addPet
    document["paths"]["/health"] = {
        "get": {"operationId": "getHealth", "responses": {"200": {"description": "ok"}}}
    }
    spec.write_text(json.dumps(document))

    result = runner.invoke(
        app, ["generate", str(spec), "--suite", str(suite), "--check", "--no-security"]
    )
    assert result.exit_code == 1, result.output
    assert f"added: {file_name_for('getHealth')} (a new operation in the spec)" in result.output
    assert f"modified: {file_name_for('addPet')} (" in result.output
    assert f"dropped: {file_name_for('getInventory')} (" in result.output
    # A test that relies on a changed operation is rewritten with it (getPetById needs addPet),
    # so the one left out must not: loginUser has no parent and no sibling that changed.
    assert f"modified: {file_name_for('getPetById')} (an operation it relies on" in result.output
    assert f"{file_name_for('loginUser')}" not in result.output  # untouched, so not listed
    assert "suite is up to date" not in result.output
    assert author.requests == []
    assert snapshot(suite) == before  # not a file added, changed or removed


@pytest.mark.parametrize(
    "options",
    [["--mock-spec", "not-a-mock-spec"], ["--identity", "bad name!"]],
    ids=["mock-spec", "identity"],
)
def test_check_refuses_the_options_generate_refuses_even_though_they_do_not_change_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: list[str]
) -> None:
    spec, suite, author = generated(tmp_path, monkeypatch)
    before = snapshot(suite)
    result = runner.invoke(app, ["generate", str(spec), "--suite", str(suite), "--check", *options])
    assert result.exit_code == 2, result.output
    assert "up to date" not in result.output
    assert author.requests == []
    assert snapshot(suite) == before


def test_check_refuses_an_access_file_that_names_an_operation_the_spec_lacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec, suite, author = generated(tmp_path, monkeypatch)
    (suite / ".hermetic" / "access.json").write_text(
        json.dumps({"version": 1, "operations": {"getPetByID": {"allow": ["admin"]}}})
    )
    before = snapshot(suite)
    result = runner.invoke(
        app, ["generate", str(spec), "--suite", str(suite), "--check", "--identity", "admin"]
    )
    assert result.exit_code == 2, result.output
    assert "does not have: 'getPetByID'" in result.output
    assert author.requests == [] and snapshot(suite) == before


def test_check_refuses_a_spec_whose_manifest_would_be_over_its_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec, suite, author = generated(tmp_path, monkeypatch)
    monkeypatch.setattr("hermetic.generate.suite.MAX_MANIFEST_BYTES", 100)
    before = snapshot(suite)
    result = runner.invoke(app, ["generate", str(spec), "--suite", str(suite), "--check"])
    assert result.exit_code == 2, result.output
    assert "split the spec" in result.output
    assert author.requests == [] and snapshot(suite) == before


def test_check_on_a_spec_with_no_suite_lists_every_test_and_creates_no_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    author = FakeAuthor()
    monkeypatch.setattr("hermetic.cli.make_author", lambda model=None: author)
    suite = tmp_path / "suite"
    result = runner.invoke(app, ["generate", str(PETSTORE), "--suite", str(suite), "--check"])
    assert result.exit_code == 1
    assert f"added: {file_name_for('addPet')}" in result.output
    assert not suite.exists()
    assert author.requests == []


def test_check_counts_the_security_tests_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec, suite, _ = generated(tmp_path, monkeypatch)
    probes = sorted(suite.glob("test_security_auth_*.py"))
    assert len(probes) > 1  # the petstore protects operations, so `generate` wrote some
    missing, edited, kept = probes[0], probes[1], probes[-1]
    missing.unlink()
    edited.write_text(edited.read_text() + "\n# an older rendering\n")
    result = runner.invoke(app, ["generate", str(spec), "--suite", str(suite), "--check"])
    assert result.exit_code == 1
    assert f"added: {missing.name}" in result.output
    assert f"modified: {edited.name}" in result.output

    off = runner.invoke(
        app, ["generate", str(spec), "--suite", str(suite), "--check", "--no-security"]
    )
    assert off.exit_code == 1  # with them turned off, the ones still there would be dropped
    assert f"dropped: {kept.name}" in off.output
    assert kept.exists()


def test_check_reports_a_file_in_the_way_of_a_security_test_as_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec, suite, _ = generated(tmp_path, monkeypatch)
    probe = sorted(suite.glob("test_security_auth_*.py"))[0]
    probe.write_text("# written by hand\n")
    result = runner.invoke(app, ["generate", str(spec), "--suite", str(suite), "--check"])
    assert result.exit_code == 2
    assert "is not a generated security test" in result.output


def test_check_with_force_is_refused(tmp_path: Path) -> None:
    result = runner.invoke(app, ["generate", str(PETSTORE), "--check", "--force"])
    assert result.exit_code == 2
    assert "--check with --force" in result.output
