from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest
from openapi_spec_validator import validate

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "export-openapi.py"
STALE = "docs/api/openapi.json is stale: run `uv run python scripts/export-openapi.py`"


def _exporter() -> ModuleType:
    spec = importlib.util.spec_from_file_location("export_openapi", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_committed_spec_is_what_the_app_generates() -> None:
    committed = (ROOT / "docs" / "api" / "openapi.json").read_text(encoding="utf-8")
    assert committed == _exporter().render(), STALE


def test_the_spec_is_valid_openapi_and_documents_every_route() -> None:
    spec = json.loads(_exporter().render())
    validate(spec)
    operations = [op for path in spec["paths"].values() for op in path.values()]
    assert len(operations) == 29  # 10 for the run history, 10 for accounts, 9 for members and invitations
    for operation in operations:
        assert operation["summary"] and operation["tags"] and operation["operationId"]
        assert operation["x-access"]  # the declared permission (see test_permissions.py)
    assert spec["components"]["securitySchemes"]["HTTPBearer"]["scheme"] == "bearer"


def test_the_export_script_writes_and_checks_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _exporter()
    target = tmp_path / "api" / "openapi.json"
    monkeypatch.setattr(module, "SPEC_PATH", target)
    assert module.main(["--check"]) == 1  # missing
    assert "run scripts/export-openapi.py" in capsys.readouterr().err
    assert module.main([]) == 0
    assert target.read_text(encoding="utf-8").endswith("}\n")
    assert module.main(["--check"]) == 0
    target.write_text("{}\n", encoding="utf-8")
    assert module.main(["--check"]) == 1
