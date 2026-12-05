"""Execute stage: run a pytest suite against a target and record every request."""

from __future__ import annotations

import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from hermetic.contract.record import CanaryProbeReport, Outage, TestResult
from hermetic.execute.auth import Auth
from hermetic.execute.canary import CanaryOperation
from hermetic.execute.mocks import MockError, check_mock, reset_all
from hermetic.execute.outage import attach_outage_logs, find_outages
from hermetic.execute.plugin import HermeticPlugin, OriginError
from hermetic.logs import LogSource, attach_logs
from hermetic.logs.attach import LogBudget
from hermetic.redact import redact_url
from hermetic.security.response import ResponseCheck

__all__ = ["ExecuteError", "OriginError", "check_target", "execute_suite", "resolve_target"]


class ExecuteError(Exception):
    """The suite could not be run at all (as opposed to tests failing)."""


def execute_suite(
    suite: Path,
    target: str,
    *,
    timeout: float = 30.0,
    mocks: dict[str, str] | None = None,
    auth: Auth | None = None,
    responses: ResponseCheck | None = None,
    logs: Mapping[str, LogSource] | None = None,
    outages: list[Outage] | None = None,
    canary: Sequence[CanaryOperation] = (),
    canary_reports: list[CanaryProbeReport] | None = None,
) -> list[TestResult]:
    """Run the pytest suite at `suite` against `target` and return one result per test.

    Tests get an `hermetic_client` fixture (an httpx client for the target). It refuses any
    request to another origin, and sends `auth`'s credentials, if any, with every request.
    `mocks` maps a mock's name to its URL; a test can then make it
    answer with a declared error through the `hermetic_mocks` fixture, which is the only way a
    test reaches a mock. With `responses`, the responses the tests receive are checked against
    the spec, and that check's results follow the tests'. With `logs` (a label for each source),
    a failed or errored test carries what each source printed while it ran; a source that cannot
    be read is noted on the test and never fails the run. A list given as `outages` is filled
    with the times the target stopped answering during the run, each with the request it began
    with and, with `logs`, what was printed around it. With `canary` operations (see `canary.py`),
    those reads (ones the spec presents as safe) are sent before the first test and after each
    one, outside the tests' own exchanges, and a list given as `canary_reports` gets its report;
    the test after which the service stopped answering it carries a warning, and no test's status
    changes. Failing tests
    are results, not errors; ExecuteError means the run itself broke (bad path, no tests,
    internal pytest error, a mock name or URL that is unusable).
    """
    check_target(target)
    for name, url in (mocks or {}).items():
        try:
            check_mock(name, url)
        except MockError as exc:
            raise ExecuteError(str(exc)) from exc
    if not suite.exists():
        raise ExecuteError(f"suite not found: {suite}")
    try:  # also finds a mock that is down before the first test, not inside it
        reset_all(mocks or {}, timeout=timeout)
    except MockError as exc:
        raise ExecuteError(str(exc)) from exc
    plugin = HermeticPlugin(
        target, timeout=timeout, mocks=mocks, auth=auth, responses=responses, canary=canary
    )
    root = suite if suite.is_dir() else suite.parent
    args = [
        str(suite),
        "--rootdir",
        str(root),
        "--import-mode=importlib",
        "-p",
        "no:cacheprovider",
        "-p",
        "no:terminal",
    ]
    before = set(sys.modules)
    try:
        code = pytest.main(args, plugins=[plugin])
    finally:
        _forget_new_modules_under(root, before)
    # A collection error also ends the session as INTERRUPTED; that one is reported as a result.
    if code == pytest.ExitCode.INTERRUPTED and not plugin.collection_failed:
        raise ExecuteError("the run was interrupted before every test ran")
    if code == pytest.ExitCode.NO_TESTS_COLLECTED:
        raise ExecuteError(f"no tests found in {suite}")
    if code in (pytest.ExitCode.INTERNAL_ERROR, pytest.ExitCode.USAGE_ERROR):
        raise ExecuteError(f"pytest could not run the suite (exit code {int(code)})")
    reports = plugin.finish_canary()  # before the results are read: it warns on the culprit's
    if canary_reports is not None:
        canary_reports.extend(reports)
    results = [*plugin.results, *plugin.check_results()]
    # After the tests: output the service flushed late has arrived, and every credential a
    # test learned is known, so it is masked in a log line too.
    secrets = plugin.known_secrets()
    budget = LogBudget()  # one for the run: the outages are read first, then the failing tests
    if outages is not None:
        found = find_outages(results)
        outages.extend(attach_outage_logs(found, results, logs or {}, secrets, budget))
    return attach_logs(results, logs or {}, secrets, budget)


# A server path made of plain segments. The spec is untrusted and the path goes into every
# request and onto a terminal, so anything else (a template, a query, a control character) is
# treated as no path at all. `.` and `..` are not plain segments: they would move the base.
_BASE_PATH = re.compile(r"(?:/(?!\.{1,2}(?:/|$))[A-Za-z0-9._~-]+)+")


def _server_path(server: str) -> str | None:
    """The path of a spec's server URL without its last `/`, or None when it cannot be told."""
    try:
        path = urlsplit(server).path.rstrip("/")
    except ValueError:
        return None
    return path if not path or _BASE_PATH.fullmatch(path) else None


def resolve_target(target: str, servers: Sequence[str]) -> tuple[str, str | None]:
    """The URL the tests' paths are added to, and a line for the user when the spec had a say.

    An OpenAPI path is relative to a server URL, and `--target` replaces that server. So when
    the target names no path of its own and every server of the spec is under one, that path is
    kept: without it every request would miss. A target with any path, a bare `/` included, is
    used as given, which is how a run says the service is somewhere else (behind a gateway that
    strips a prefix). Servers that are not all under one path, one whose path cannot be told
    among them, decide nothing; the line then says so.
    """
    parts = urlsplit(target)
    if parts.path:
        return target, None
    # A server whose path cannot be told (None) is still a server: it may be under any path,
    # so the others do not decide for it.
    paths = set(map(_server_path, servers))
    based = sorted(path for path in paths if path)
    if not based:
        return target, None
    if len(paths) > 1:
        return target, (
            f"the spec's servers are not all under one path ({', '.join(based)} among them), "
            "so --target is used as given: add the path the service is under if it has one"
        )
    return parts._replace(path=based[0]).geturl(), (
        f"using the base path {based[0]} from the spec's servers; give --target a path (a bare "
        "`/` for none) to choose another"
    )


def check_target(target: str) -> None:
    try:
        parts = urlsplit(target)
        parts.port  # noqa: B018  (raises ValueError on a bad port)
    except ValueError as exc:
        raise ExecuteError(f"invalid --target {redact_url(target)!r}: {exc}") from exc
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ExecuteError(
            f"invalid --target {redact_url(target)!r}: expected http(s)://host[:port]"
        )


def _forget_new_modules_under(root: Path, before: set[str]) -> None:
    """Drop modules the run imported from the suite so the next run re-imports them.

    Pytest names a test module after its path relative to the rootdir, so two suites that
    both have `test_api.py` would otherwise share one cached module. Modules that were
    loaded before the run (this package, pytest, httpx) and installed packages are kept,
    even when the suite lives inside a project that has an in-tree virtualenv.
    """
    resolved = root.resolve()
    for name, module in list(sys.modules.items()):
        file = getattr(module, "__file__", None)
        if name in before or file is None:
            continue
        path = Path(file).resolve()
        if path.is_relative_to(resolved) and not {"site-packages", "dist-packages"} & set(
            path.parts
        ):
            del sys.modules[name]
