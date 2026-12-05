"""Naming a coverage source, loading a plugin, and what a run keeps of what it returns."""

from __future__ import annotations

from importlib.metadata import EntryPoint

import pytest
from pydantic import ValidationError

from hermetic.contract.coverage import (
    MAX_ERROR_CHARS,
    MAX_FILE_NAME_CHARS,
    MAX_FILES,
    MAX_TOOL_CHARS,
    CodeCoverage,
    FileCoverage,
    lines_percent,
)
from hermetic.coverage.reports import LcovReport
from hermetic.coverage.sources import (
    CoverageSourceError,
    bounded,
    failed,
    load_coverage_source,
)


class Recorded:
    made: list[str] = []  # noqa: RUF012

    def __init__(self, where: str) -> None:
        Recorded.made.append(where)

    def begin(self) -> None:
        pass

    def collect(self) -> CodeCoverage:
        return CodeCoverage(source="x")


def broken_factory(where: str) -> Recorded:
    raise RuntimeError(f"cannot reach {where}\x1b[2J")


def _entry_points(*eps: EntryPoint) -> object:
    return lambda group: [ep for ep in eps if ep.group == group]


# --- naming sources ---


def test_nothing_is_loaded_without_the_option() -> None:
    assert load_coverage_source(None) is None


def test_a_builtin_is_made_from_what_follows_the_equals_sign() -> None:
    found = load_coverage_source("lcov=out/cov=1.lcov")
    assert found is not None
    label, source = found
    assert label == "lcov:out/cov=1.lcov" and isinstance(source, LcovReport)


@pytest.mark.parametrize("value", ["lcov", "=a", "lcov="])
def test_a_value_that_is_not_kind_and_place_is_refused(value: str) -> None:
    with pytest.raises(CoverageSourceError, match="expects KIND=WHERE"):
        load_coverage_source(value)


@pytest.mark.parametrize("where", ["a\nb", "a\x1b[2J", "x" * 201])
def test_a_place_that_cannot_be_shown_is_refused(where: str) -> None:
    with pytest.raises(CoverageSourceError, match="printable and at most 200"):
        load_coverage_source(f"lcov={where}")


def test_an_unknown_kind_lists_the_available_ones(monkeypatch: pytest.MonkeyPatch) -> None:
    ep = EntryPoint("docker-exec", f"{__name__}:Recorded", "hermetic.coverage")
    monkeypatch.setattr("hermetic.coverage.sources.entry_points", _entry_points(ep))
    with pytest.raises(
        CoverageSourceError,
        match=r"unknown coverage source 'nope' \(available: cobertura, docker-exec, jacoco, lcov\)",
    ):
        load_coverage_source("nope=x")


def test_third_party_kinds_load_through_entry_points(monkeypatch: pytest.MonkeyPatch) -> None:
    Recorded.made = []
    ep = EntryPoint("docker-exec", f"{__name__}:Recorded", "hermetic.coverage")
    monkeypatch.setattr("hermetic.coverage.sources.entry_points", _entry_points(ep))
    found = load_coverage_source("docker-exec=api:/cov")
    assert found is not None and found[0] == "docker-exec:api:/cov"
    assert Recorded.made == ["api:/cov"]


def test_entry_points_of_another_group_are_not_coverage_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ep = EntryPoint("kube", f"{__name__}:Recorded", "hermetic.logs")
    monkeypatch.setattr("hermetic.coverage.sources.entry_points", _entry_points(ep))
    with pytest.raises(CoverageSourceError, match="unknown coverage source 'kube'"):
        load_coverage_source("kube=x")


def test_a_third_party_kind_cannot_replace_a_builtin(monkeypatch: pytest.MonkeyPatch) -> None:
    ep = EntryPoint("lcov", f"{__name__}:broken_factory", "hermetic.coverage")
    monkeypatch.setattr("hermetic.coverage.sources.entry_points", _entry_points(ep))
    found = load_coverage_source("lcov=a.info")
    assert found is not None and isinstance(found[1], LcovReport)


def test_a_kind_that_fails_to_import_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    ep = EntryPoint("kube", "no_such_module_xyz:Source", "hermetic.coverage")
    monkeypatch.setattr("hermetic.coverage.sources.entry_points", _entry_points(ep))
    with pytest.raises(CoverageSourceError, match="'kube' failed to load"):
        load_coverage_source("kube=x")


def test_what_a_plugin_says_when_it_fails_is_escaped_and_kept_short(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Loud:
        name = "kube"

        def load(self) -> object:
            raise ImportError("\x1b[2J" + "x" * 400)

    monkeypatch.setattr("hermetic.coverage.sources.entry_points", lambda group: [Loud()])
    with pytest.raises(CoverageSourceError) as raised:
        load_coverage_source("kube=x")
    assert str(raised.value) == "coverage source 'kube' failed to load: \\x1b[2J" + "x" * 293


def test_a_factory_that_raises_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    ep = EntryPoint("kube", f"{__name__}:broken_factory", "hermetic.coverage")
    monkeypatch.setattr("hermetic.coverage.sources.entry_points", _entry_points(ep))
    with pytest.raises(CoverageSourceError) as raised:
        load_coverage_source("kube=x")
    assert str(raised.value) == (
        "coverage source 'kube' could not be created: cannot reach x\\x1b[2J"
    )


# --- the model ---


def test_covered_cannot_exceed_total() -> None:
    with pytest.raises(ValidationError):
        CodeCoverage(source="x", lines_covered=2, lines_total=1)
    with pytest.raises(ValidationError):
        FileCoverage(path="a", lines_covered=2, lines_total=1)
    with pytest.raises(ValidationError):
        CodeCoverage(source="x", branches_covered=2, branches_total=1)
    with pytest.raises(ValidationError):
        CodeCoverage(source="x", lines_covered=-1)


def test_branches_come_together_or_not_at_all() -> None:
    with pytest.raises(ValidationError):
        CodeCoverage(source="x", branches_covered=1)
    with pytest.raises(ValidationError):
        CodeCoverage(source="x", branches_total=1)


def test_the_share_of_lines_is_none_without_lines_or_after_an_error() -> None:
    assert lines_percent(CodeCoverage(source="x", lines_covered=1, lines_total=3)) == 33.3
    assert lines_percent(CodeCoverage(source="x")) is None
    assert lines_percent(failed("x", "no report")) is None


# --- what a run keeps ---


def test_a_failure_is_recorded_escaped_and_short() -> None:
    code = failed("lcov:x", "\x1b[2Jboom " + "y" * 400)
    assert code.error is not None and code.error.startswith("\\x1b[2Jboom y")
    assert len(code.error) == MAX_ERROR_CHARS
    assert code.lines_total == 0
    assert failed("lcov:x", "").error == "no reason given"


def test_a_returned_error_that_says_nothing_records_the_same_reason() -> None:
    assert bounded("lcov:x", CodeCoverage(source="y", error=""), set()).error == "no reason given"


def test_the_run_names_the_source_and_bounds_what_it_returned() -> None:
    files = [
        FileCoverage(path=f"f{i}.py" + "n" * 300, lines_covered=i % 5, lines_total=5)
        for i in range(MAX_FILES + 7)
    ]
    got = CodeCoverage(
        source="whatever the plugin says",
        tool="T\x1b[2J" + "t" * 300,
        lines_covered=1,
        lines_total=2,
        files=files,
        files_omitted=3,
    )
    kept = bounded("kube:x", got, set())
    assert kept.source == "kube:x"
    assert kept.tool is not None and kept.tool.startswith("T\\x1b[2Jt")
    assert len(kept.tool) == MAX_TOOL_CHARS
    assert len(kept.files) == MAX_FILES and kept.files_omitted == 10
    assert all(len(f.path) <= MAX_FILE_NAME_CHARS for f in kept.files)
    # the files with the most lines left unexecuted come first
    left = [f.lines_total - f.lines_covered for f in kept.files]
    assert left == sorted(left, reverse=True)


def test_a_path_with_control_characters_is_escaped_for_the_record() -> None:
    got = CodeCoverage(
        source="x", files=[FileCoverage(path="a\x1b[31m\nb", lines_covered=0, lines_total=1)]
    )
    assert bounded("x", got, set()).files[0].path == "a\\x1b[31m\\nb"


def test_an_error_a_plugin_put_in_its_result_is_escaped_too() -> None:
    kept = bounded("x", CodeCoverage(source="x", error="\x07" + "e" * 400), set())
    assert kept.error is not None and kept.error.startswith("\\x07e") and len(kept.error) == 300


def test_what_is_not_a_code_coverage_is_refused() -> None:
    with pytest.raises(ValueError, match="returned dict, not a CodeCoverage"):
        bounded("x", {"lines_covered": 1}, set())


def test_a_model_built_without_validation_is_checked_all_the_same() -> None:
    forged = CodeCoverage.model_construct(source="x", lines_covered=9, lines_total=1)
    with pytest.raises(ValidationError):
        bounded("x", forged, set())


def test_a_result_with_an_error_records_no_counts_branches_or_files() -> None:
    got = CodeCoverage(
        source="x",
        lines_covered=3,
        lines_total=4,
        branches_covered=1,
        branches_total=2,
        files=[FileCoverage(path="a.py", lines_covered=3, lines_total=4)],
        files_omitted=2,
        error="gave up",
    )
    kept = bounded("kube:x", got, set())
    assert kept.error == "gave up" and kept.source == "kube:x"
    assert (kept.lines_covered, kept.lines_total) == (0, 0)
    assert kept.branches_covered is None and kept.branches_total is None
    assert kept.files == [] and kept.files_omitted == 0


def test_the_runs_credentials_are_masked_in_every_text_of_a_result() -> None:
    secret = "tok-1234567890"
    got = CodeCoverage(
        source="x",
        tool=f"T {secret}",
        lines_covered=1,
        lines_total=2,
        files=[FileCoverage(path=f"/{secret}/a.py", lines_covered=1, lines_total=2)],
    )
    kept = bounded("x", got, {secret})
    assert secret not in kept.model_dump_json()
    bad = CodeCoverage(source="x", tool=secret, error=f"bad {secret}")
    failed_result = bounded("x", bad, {secret})
    assert secret not in failed_result.model_dump_json()
