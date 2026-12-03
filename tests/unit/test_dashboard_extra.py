"""The CLI works without the dashboard extra, and the commands that need it say so in one line."""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from typer.testing import CliRunner

import hermetic.history
from hermetic.cli import app
from hermetic.history import FileRunStore, open_store
from hermetic.history.extras import (
    DASHBOARD_HINT,
    DASHBOARD_MODULES,
    DashboardExtraError,
    needs_dashboard_extra,
)
from hermetic.history.store import RunStoreError

runner = CliRunner()

HINT = 'this needs the dashboard extra: pip install "hermetic-agent[dashboard]"'
OWN_MODULES = (
    "hermetic.history.sql_store",
    "hermetic.history.sql_models",
    "hermetic.history.migrate",
    "hermetic.web",
)


@pytest.fixture
def no_dashboard(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the dashboard libraries unimportable, and forget the modules built on them."""
    for name in list(sys.modules):
        if name.startswith(OWN_MODULES):
            monkeypatch.delitem(sys.modules, name)
    for attribute in ("sql_store", "sql_models", "migrate"):
        monkeypatch.delattr(hermetic.history, attribute, raising=False)
    for name in DASHBOARD_MODULES:
        monkeypatch.setitem(sys.modules, name, None)  # `import name` now raises ImportError


def test_the_hint_is_the_one_documented_line() -> None:
    assert HINT == DASHBOARD_HINT


def test_a_missing_dashboard_library_becomes_one_clear_error(no_dashboard: None) -> None:
    with pytest.raises(DashboardExtraError, match="dashboard extra"), needs_dashboard_extra():
        import sqlalchemy  # noqa: F401


def test_the_error_is_a_run_store_error() -> None:
    assert issubclass(DashboardExtraError, RunStoreError)


def test_another_missing_module_is_a_bug_and_propagates() -> None:
    with pytest.raises(ModuleNotFoundError), needs_dashboard_extra():
        import not_a_module_hermetic_knows  # type: ignore[import-not-found]  # noqa: F401


def test_a_missing_module_without_a_name_propagates() -> None:
    with pytest.raises(ModuleNotFoundError), needs_dashboard_extra():
        raise ModuleNotFoundError("no name")


def test_serve_without_the_extra_fails_in_one_line(no_dashboard: None, tmp_path: Path) -> None:
    result = runner.invoke(app, ["serve", "--history-dir", str(tmp_path)])
    assert result.exit_code == 2
    assert result.output.strip() == f"error: {HINT}"


@pytest.mark.parametrize("command", ["upgrade", "status"])
def test_db_commands_without_the_extra_fail_in_one_line(no_dashboard: None, command: str) -> None:
    result = runner.invoke(app, ["db", command, "--database-url", "sqlite:///x.db"])
    assert result.exit_code == 1
    assert result.output.strip() == f"error: {HINT}"


def test_db_import_without_the_extra_fails_in_one_line(no_dashboard: None, tmp_path: Path) -> None:
    result = runner.invoke(app, ["db", "import", str(tmp_path), "--database-url", "sqlite:///x.db"])
    assert result.exit_code == 1
    assert result.output.strip() == f"error: {HINT}"


@pytest.mark.parametrize("url", ["postgresql://u:p@h/db", "sqlite:///x.db", "mysql://u:p@h/db"])
def test_a_database_history_without_the_extra_fails_with_the_hint(
    no_dashboard: None, url: str
) -> None:
    with pytest.raises(DashboardExtraError, match="dashboard extra"):
        open_store(url)


def test_a_directory_history_needs_no_extra(no_dashboard: None, tmp_path: Path) -> None:
    assert isinstance(open_store(tmp_path), FileRunStore)


def test_an_http_history_needs_no_extra(no_dashboard: None) -> None:
    open_store("http://localhost:8000")


# The same, in a real process whose import system refuses the dashboard's libraries from the
# start: nothing in the CLI's own import path may reach for them.
BLOCKED = textwrap.dedent(
    """
    import sys
    from importlib.abc import MetaPathFinder

    class Block(MetaPathFinder):
        def find_spec(self, name, path=None, target=None):
            if name.partition(".")[0] in {names}:
                raise ModuleNotFoundError(f"blocked: {{name}}", name=name)

    sys.meta_path.insert(0, Block())
    from hermetic.cli import app
    sys.exit(app())
    """
).format(names=sorted(DASHBOARD_MODULES))


def cli_without_the_extra(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", BLOCKED, *args], capture_output=True, text=True, check=False
    )


def test_help_and_generate_help_work_with_the_extra_absent() -> None:
    for args in (["--help"], ["generate", "--help"], ["run", "--help"], ["version"]):
        done = cli_without_the_extra(*args)
        assert done.returncode == 0, done.stderr


def test_serve_with_the_extra_absent_is_one_line_and_no_traceback(tmp_path: Path) -> None:
    done = cli_without_the_extra("serve", "--history-dir", str(tmp_path))
    assert done.returncode == 2
    assert done.stderr.strip() == f"error: {HINT}"


def test_run_with_a_database_history_without_the_extra_fails_in_one_line(
    no_dashboard: None, server: str, tmp_path: Path
) -> None:
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_api.py").write_text("def test_a(hermetic_client):\n    pass\n")
    result = runner.invoke(
        app,
        ["run", str(suite), "--target", server, "--service", "svc",
         "--history-dir", "postgresql://u:p@localhost/db"],
    )  # fmt: skip
    assert result.exit_code == 2
    assert result.output.strip() == f"error: {HINT}"
