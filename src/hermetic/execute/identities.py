"""The identities a suite asks for by name, found without running it."""

from __future__ import annotations

import ast
from pathlib import Path

from hermetic.execute.auth import Auth, AuthError
from hermetic.identity import DEFAULT_IDENTITY, FIXTURE


def literal_identities(suite: Path) -> set[str]:
    """The names a suite passes to `hermetic_as` as string literals, as in `hermetic_as("admin")`.

    A name built at run time is not found here; the fixture checks it when the test runs.
    """
    files = [suite] if suite.is_file() else sorted(suite.rglob("*.py"))
    names: set[str] = set()
    for path in files:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, SyntaxError, ValueError, RecursionError):
            continue  # pytest reports a file it cannot read, in its own words
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == FIXTURE
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                names.add(node.args[0].value)
    return names


def check_identities(suite: Path, auth: Auth | None) -> None:
    """Stop the run, before any test or paid step, when the suite names an identity it lacks.

    A run with no credentials at all (`auth` is None, as with `--no-auth`) is not stopped: its
    tests that need an identity are skipped, with the reason (see `hermetic_as`).
    """
    if auth is None or not suite.exists():
        return
    missing = literal_identities(suite) - {DEFAULT_IDENTITY} - set(auth.identities)
    if missing:
        names = ", ".join(ascii(name) for name in sorted(missing))
        raise AuthError(
            f"the suite uses identities this run was not given: {names}. "
            "Pass --identity NAME=<an --auth value> for each"
        )
