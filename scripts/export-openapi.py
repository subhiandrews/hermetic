#!/usr/bin/env python3
"""Write docs/api/openapi.json from the real app: `uv run python scripts/export-openapi.py`.

The spec is generated, never edited by hand; tests/unit/test_openapi.py fails when the file is
stale. `--check` only compares and exits 1 on a difference.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

from hermetic.history import FileRunStore
from hermetic.history.file_load_store import FileLoadStore
from hermetic.web import create_app

SPEC_PATH = Path(__file__).resolve().parent.parent / "docs" / "api" / "openapi.json"


def render() -> str:
    """The spec as the committed file holds it: sorted keys, two spaces, a final newline."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        spec = create_app(FileRunStore(root), ingest_token="x", loads=FileLoadStore(root)).openapi()
    return json.dumps(spec, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def main(argv: list[str]) -> int:
    text = render()
    if "--check" in argv:
        current = SPEC_PATH.read_text(encoding="utf-8") if SPEC_PATH.exists() else ""
        if current != text:
            print("docs/api/openapi.json is stale: run scripts/export-openapi.py", file=sys.stderr)
            return 1
        return 0
    SPEC_PATH.parent.mkdir(parents=True, exist_ok=True)
    SPEC_PATH.write_text(text, encoding="utf-8")
    print(f"wrote {SPEC_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
