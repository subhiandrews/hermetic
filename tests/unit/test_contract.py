"""The run contract is a boundary: it imports only the standard library and pydantic."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import hermetic.contract
from hermetic.contract import coverage, record, service, usage
from hermetic.coverage import models as old_coverage_models
from hermetic.history import models as old_history_models
from hermetic.service import resolve_service as old_resolve_service
from hermetic.usage import GenerationUsage as OldUsage

CONTRACT_DIR = Path(hermetic.contract.__file__).parent


def _imported_modules(path: Path) -> set[str]:
    modules: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            # A relative import stays inside the package; record it as such.
            modules.add("hermetic.contract" if node.level else (node.module or ""))
    return modules


def test_contract_imports_only_stdlib_pydantic_and_itself() -> None:
    allowed = set(sys.stdlib_module_names) | {"pydantic"}
    files = sorted(CONTRACT_DIR.glob("*.py"))
    assert {f.name for f in files} >= {"__init__.py", "record.py", "coverage.py", "usage.py"}
    for file in files:
        for module in _imported_modules(file):
            root = module.split(".")[0]
            inside = module == "hermetic.contract" or module.startswith("hermetic.contract.")
            assert root in allowed or inside, f"{file.name} imports {module}"


def test_old_module_paths_still_export_the_same_objects() -> None:
    assert old_history_models.RunRecord is record.RunRecord
    assert old_history_models.summarize is record.summarize
    assert old_coverage_models.CodeCoverage is coverage.CodeCoverage
    assert OldUsage is usage.GenerationUsage
    assert old_resolve_service is service.resolve_service


def test_versions_are_positive_integers() -> None:
    assert hermetic.contract.SCHEMA_VERSION >= 1
    assert hermetic.contract.API_VERSION >= 1


def test_a_record_without_a_version_reads_as_version_one_whatever_the_current_one_is() -> None:
    from hermetic.contract.record import RunRecord

    assert RunRecord.model_fields["schema_version"].default == 1
