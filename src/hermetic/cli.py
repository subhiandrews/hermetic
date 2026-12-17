"""Command-line entry point."""

from __future__ import annotations

import ipaddress
import os
import socket
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Annotated

import typer

from hermetic import __version__
from hermetic.agent import DEFAULT_MODEL, ClaudeAuthor, ClaudeInferrer, choose_model
from hermetic.config import CONFIG_NAME, ConfigError, load_config
from hermetic.coverage.sources import CoverageSourceError, load_coverage_source
from hermetic.db_cli import DATABASE_URL_ENV, KeepBodiesOption, db_app, keep_choice
from hermetic.discover import (
    DependenciesError,
    DependencyInferrer,
    DiscoverError,
    load_dependencies,
    write_dependencies,
)
from hermetic.discover import discover as run_discovery
from hermetic.execute import ExecuteError, check_target, resolve_target
from hermetic.execute.auth import (
    Auth,
    AuthError,
    check_identity_name,
    parse_identities,
    resolve_auth,
)
from hermetic.execute.identities import check_identities
from hermetic.execute.mocks import MockError, check_mock, check_mock_name
from hermetic.generate import (
    GenerateError,
    ManifestError,
    MockSurface,
    OperationFailure,
    SuiteAuthor,
    generate_suite,
    mock_surface,
    pending_changes,
)
from hermetic.generate.access import ACCESS_NAME, AccessError, load_access, save_access
from hermetic.generate.seed import Seeded, seed_access
from hermetic.history import (
    API_TOKEN_ENV,
    GenerationUsage,
    RunRecord,
    RunStoreError,
    SuiteChange,
    open_load_store,
    open_store,
)
from hermetic.history.extras import DashboardExtraError, needs_dashboard_extra
from hermetic.history.location import is_database_url
from hermetic.ingest import IngestError, ServiceModel
from hermetic.ingest import ingest as run_ingest
from hermetic.keep import DEFAULT_KEEP, trim_load
from hermetic.load import command as load_command
from hermetic.load import races
from hermetic.load import report as load_report
from hermetic.load.profile import GENERATOR_LIMIT, UNHEALTHY
from hermetic.logs import LogSourceError, load_log_sources
from hermetic.net import LOOPBACK_NAMES, is_header_token
from hermetic.provision import (
    COMPOSE_NAME,
    MOCKS_DIR,
    ComposeError,
    ProvisionError,
    StackError,
    build_stubs,
    check_compose,
    generate_compose,
    project_name,
    read_compose_file,
    refuse_links,
    write_compose,
    write_stubs,
)
from hermetic.provision import down as stop_stack
from hermetic.provision import up as start_stack
from hermetic.provision.validate import printable
from hermetic.publish import (
    ExportError,
    PublisherError,
    load_publisher,
    require_tests,
    write_suite_zip,
)
from hermetic.redact import mask_prose, redact_url, url_secrets
from hermetic.report import SinkContext, SinkError, load_sinks
from hermetic.runner import first_break, run_suite
from hermetic.service import InvalidServiceError, resolve_service
from hermetic.service_checks import MAX_HEALTH, is_named_path

# Where `run` and `serve` read the history location from when --history-dir is not given: the
# first one set wins. The second is the variable `hermetic db` reads, so one URL serves both.
HISTORY_ENV = "HERMETIC_HISTORY"
HISTORY_ENVVARS = [HISTORY_ENV, DATABASE_URL_ENV]

app = typer.Typer(
    name="hermetic",
    help="Agentic tester for REST microservices.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_show_locals=False,  # a traceback must never print a credential
)


app.add_typer(db_app, name="db")


@app.callback()
def main() -> None:
    """Hermetic command group."""


ConfigOption = Annotated[
    Path | None,
    typer.Option(
        "--config",
        help=f"The file that says where each service's spec, documents and suite are; default "
        f"{CONFIG_NAME} in the current directory, when there is one.",
    ),
]


@dataclass(frozen=True)
class _Inputs:
    service: str | None
    spec: Path | None
    docs: Path | None
    suite: Path | None


def _inputs(
    config: Path | None,
    service: str | None,
    *,
    spec: Path | None = None,
    docs: Path | None = None,
    suite: Path | None = None,
) -> _Inputs:
    """What a command works on: what its options say, then what the configuration file says.

    Without `--service`, a file that names one service means that one, unless the file names a
    spec for it and the spec given here is a different one: that spec is another service's, and
    its title says which. A service the file does not name gets nothing from it. The file's
    documents come with a spec: without one they are left out, since they are read with it.
    """
    found = load_config(config)
    if found is None:
        return _Inputs(service, spec, docs, suite)
    only = found.only_service()
    if service is None and only is not None:
        named = found.services[only].spec
        if spec is None or named is None or spec.resolve() == named.resolve():
            service = only
    entry = found.services.get(service) if service else None
    if entry is None:
        return _Inputs(service, spec, docs, suite)
    spec = spec or entry.spec
    return _Inputs(service, spec, docs or (entry.docs if spec else None), suite or entry.suite)


@app.command()
def version() -> None:
    """Print the Hermetic version."""
    typer.echo(__version__)


@app.command()
def ingest(
    spec: Annotated[Path, typer.Argument(help="OpenAPI 3.x or Swagger 2.0 file (JSON or YAML).")],
    docs: Annotated[
        Path | None, typer.Option(help="Directory of design/architecture documents.")
    ] = None,
) -> None:
    """Parse the spec and docs and print the resulting service model as JSON."""
    try:
        model = run_ingest(spec, docs)
    except IngestError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(model.model_dump_json(indent=2))


def _check_model(value: str | None) -> str | None:
    """Refuse a blank `--model` before a command does anything."""
    if value is not None:
        try:
            choose_model(value)
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc
    return value


def make_author(model: str | None = None) -> SuiteAuthor:
    """The author `generate` and `run --generate` use. Tests replace this with a fake."""
    return ClaudeAuthor(model)  # pragma: no cover  (needs the real API)


def _usage_of(author: SuiteAuthor | None) -> GenerationUsage | None:
    """What an author reports it used, if it reports anything (a fake does not)."""
    reported = getattr(author, "usage", None)
    return reported if isinstance(reported, GenerationUsage) else None


def _echo_usage(usage: GenerationUsage | None) -> None:
    if usage is None:
        return
    cost = "cost not reported" if usage.cost_usd is None else f"about ${usage.cost_usd:.2f}"
    typer.echo(
        f"authored by {', '.join(usage.models) or 'an unnamed model'}: {usage.calls} calls "
        f"({usage.retries} retries), {usage.input_tokens:,} tokens in "
        f"(+{usage.cached_tokens:,} cached), {usage.output_tokens:,} out, {cost} (the SDK's "
        f"estimate), {usage.seconds:.0f} s of model time"
    )


def make_inferrer(model: str | None = None) -> DependencyInferrer:
    """The inferrer `discover` uses. Tests replace this with a fake."""
    return ClaudeInferrer(model)  # pragma: no cover  (needs the real API)


@app.command()
def discover(
    spec: Annotated[
        Path | None,
        typer.Argument(
            help="OpenAPI 3.x or Swagger 2.0 file (JSON or YAML); default: the service's `spec` "
            f"in {CONFIG_NAME}."
        ),
    ] = None,
    docs: Annotated[
        Path | None,
        typer.Option(
            help="Directory of design/architecture documents to read; default: the service's "
            f"`docs` in {CONFIG_NAME}."
        ),
    ] = None,
    suite: Annotated[
        Path | None,
        typer.Option(help="Where dependencies.json is kept; default tests/<service>."),
    ] = None,
    service: Annotated[
        str | None,
        typer.Option(help="The microservice to find dependencies for; default: the spec's title."),
    ] = None,
    model_id: Annotated[
        str | None,
        typer.Option(
            "--model",
            callback=_check_model,
            help="The model that reads the documents: a Claude model id or alias. By default "
            f"`{DEFAULT_MODEL}`.",
        ),
    ] = None,
    config: ConfigOption = None,
) -> None:
    """Find the databases, caches and HTTP services a service depends on, and save them.

    The result is tests/<service>/.hermetic/dependencies.json: commit it and edit it. An entry
    whose origin you change to "manual" is kept as it is whenever this runs again.
    """
    try:
        given = _inputs(config, service, spec=spec, docs=docs, suite=suite)
        spec = _spec(given)
        if given.docs is None:
            raise ConfigError(f"name the design documents with --docs or in {CONFIG_NAME}")
        model = run_ingest(spec, given.docs)
        service_id = resolve_service(model.title, given.service)
        suite_dir = given.suite or _default_suite(service_id)
        found = run_discovery(
            model, service_id, make_inferrer(model_id), load_dependencies(suite_dir)
        )
        path = write_dependencies(suite_dir, found.dependencies)
    except (
        ConfigError,
        IngestError,
        InvalidServiceError,
        DiscoverError,
        DependenciesError,
        OSError,
    ) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    for kind, name in found.changes:
        typer.echo(f"{kind}: {name}")
    for note in found.notes:
        typer.echo(f"note: {note}")
    count = len(found.dependencies.dependencies)
    typer.echo(f"wrote {path} ({count} dependencies)")


@app.command()
def compose(
    service: Annotated[
        str | None, typer.Option(help="The microservice to write the mock stack for.")
    ] = None,
    suite: Annotated[
        Path | None,
        typer.Option(help="Where dependencies.json is kept; default tests/<service>."),
    ] = None,
    output: Annotated[
        Path | None,
        typer.Option(
            help=f"Where to write the file; default .hermetic/provision/<service>/{COMPOSE_NAME}."
        ),
    ] = None,
    config: ConfigOption = None,
) -> None:
    """Write the compose file that serves a service's dependencies, from dependencies.json.

    The file is made by code from templates, then checked against the allowlist. Nothing is
    started: this only writes the file.
    """
    try:
        given = _inputs(config, service, suite=suite)
        service_id = resolve_service(None, given.service)
        suite_dir = given.suite or _default_suite(service_id)
        found = load_dependencies(suite_dir)
        if found is None:
            raise ProvisionError(f"no dependencies in {suite_dir}; run `hermetic discover` first")
        if found.service != service_id:
            raise ProvisionError(
                f"{suite_dir} holds the dependencies of {found.service!r}, not {service_id!r}"
            )
        destination = output or Path(".hermetic") / "provision" / service_id / COMPOSE_NAME
        text = generate_compose(found, destination.parent)
        write_compose(destination, text)
    except (
        ConfigError,
        InvalidServiceError,
        DependenciesError,
        ProvisionError,
        ComposeError,
        OSError,
    ) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(f"wrote {destination} ({len(found.dependencies)} services)")


@app.command("check-compose")
def check_compose_command(
    file: Annotated[Path, typer.Argument(help="The compose file to check.")],
) -> None:
    """Check a compose file against the allowlist Hermetic applies before it runs one.

    Mounts are checked against the file's own directory, because that is what Compose resolves
    a relative path against when it runs the file.
    """
    try:
        text = read_compose_file(file)
        document = check_compose(text, file.parent)
    except ComposeError as exc:
        for problem in exc.problems:
            typer.echo(f"refused: {problem}", err=True)
        raise typer.Exit(code=1) from exc
    except OSError as exc:
        typer.echo(f"error: cannot read {file}: {exc.strerror}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(f"ok: {file} ({len(document['services'])} services)")


@app.command()
def up(
    service: Annotated[
        str | None, typer.Option(help="The microservice whose stack to start.")
    ] = None,
    file: Annotated[
        Path | None,
        typer.Option(
            help=f"The compose file; default .hermetic/provision/<service>/{COMPOSE_NAME}."
        ),
    ] = None,
    config: ConfigOption = None,
) -> None:
    """Start a service's mock stack and print where each dependency listens, as NAME=URL lines.

    The file is checked against the allowlist first, and the text that passed is what Docker
    gets. The engines hold nothing between runs: `hermetic down` removes them.
    """
    try:
        # The file is read only for the service's name, so a broken one cannot stop a stack
        # that was named here from being started or stopped.
        service_id = resolve_service(None, service or _inputs(config, None).service)
        path = file or Path(".hermetic") / "provision" / service_id / COMPOSE_NAME
        refuse_links(path)  # before reading anything through it
        endpoints = start_stack(service_id, path, read_compose_file(path))
    except (
        ConfigError,
        InvalidServiceError,
        StackError,
        ProvisionError,
        ComposeError,
        OSError,
    ) as exc:
        typer.echo(f"error: {printable(str(exc))}", err=True)
        raise typer.Exit(code=2) from exc
    except KeyboardInterrupt as interrupt:  # Typer would print only "Aborted!" and drop the notes
        for note in getattr(interrupt, "__notes__", []):
            typer.echo(f"error: {printable(note)}", err=True)
        raise
    for endpoint in endpoints:
        typer.echo(f"{endpoint.variable}={endpoint.url}")


@app.command()
def down(
    service: Annotated[
        str | None, typer.Option(help="The microservice whose stack to stop.")
    ] = None,
    config: ConfigOption = None,
) -> None:
    """Stop and remove a service's mock stack, data included."""
    try:
        service_id = resolve_service(None, service or _inputs(config, None).service)
        stop_stack(service_id)
    except (ConfigError, InvalidServiceError, StackError) as exc:
        typer.echo(f"error: {printable(str(exc))}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(f"stopped {project_name(service_id)}")


@app.command()
def stubs(
    name: Annotated[str, typer.Option(help="The HTTP dependency to write stubs for.")],
    spec: Annotated[Path, typer.Option(help="The OpenAPI file of that dependency.")],
    service: Annotated[str | None, typer.Option(help="The microservice the mock is for.")] = None,
    suite: Annotated[
        Path | None,
        typer.Option(help="Where dependencies.json is kept; default tests/<service>."),
    ] = None,
    output: Annotated[
        Path | None,
        typer.Option(
            help="Where to write the stubs; default .hermetic/provision/<service>/mocks/<name>."
        ),
    ] = None,
    config: ConfigOption = None,
) -> None:
    """Write WireMock stubs for an HTTP dependency from its OpenAPI spec.

    Each operation with a 2xx response gets one stub answering with an example from the spec.
    A declared 4xx or 5xx response also gets a stub, in a WireMock scenario state named after
    its status; the mock answers the 2xx until something switches the state.
    Stubs a former run wrote are replaced; files you wrote yourself are left alone.
    """
    try:
        given = _inputs(config, service, suite=suite)
        service_id = resolve_service(None, given.service)
        found = load_dependencies(given.suite or _default_suite(service_id))
        if found is None or found.service != service_id:
            raise ProvisionError(f"no dependencies for {service_id!r}; run `hermetic discover`")
        match = next((d for d in found.dependencies if d.name == name), None)
        if match is None or match.kind != "http":
            raise ProvisionError(f"{name!r} is not an HTTP dependency of {service_id!r}")
        built, skipped = build_stubs(run_ingest(spec, None))
        folder = output or Path(".hermetic") / "provision" / service_id / MOCKS_DIR / name
        write_stubs(folder, built)
    except (
        ConfigError,
        InvalidServiceError,
        DependenciesError,
        ProvisionError,
        IngestError,
        OSError,
    ) as exc:
        typer.echo(f"error: {printable(str(exc))}", err=True)
        raise typer.Exit(code=2) from exc
    for line in skipped:
        typer.echo(f"skipped: {printable(line)}", err=True)
    typer.echo(f"wrote {len(built)} stubs to {folder}")


@app.command()
def generate(
    spec: Annotated[
        Path | None,
        typer.Argument(
            help="OpenAPI 3.x or Swagger 2.0 file (JSON or YAML); default: the service's `spec` "
            f"in {CONFIG_NAME}."
        ),
    ] = None,
    suite: Annotated[
        Path | None,
        typer.Option(help="Directory the test suite is written to; default tests/<service>."),
    ] = None,
    service: Annotated[
        str | None,
        typer.Option(help="The microservice these tests are for; default: the spec's title."),
    ] = None,
    docs: Annotated[
        Path | None, typer.Option(help="Directory of design/architecture documents.")
    ] = None,
    force: Annotated[bool, typer.Option(help="Rewrite every test, not only changed ones.")] = False,
    check: Annotated[
        bool,
        typer.Option(
            "--check",
            help="Write nothing and ask no model: list the tests that would be added, rewritten "
            "or dropped, and exit 1 if there are any. For CI, to notice a spec or a document "
            "that changed without the suite.",
        ),
    ] = False,
    mock_spec: Annotated[
        list[str] | None,
        typer.Option(
            help="A downstream's OpenAPI file, as NAME=FILE (repeatable; NAME is the one given "
            "to `hermetic run --mock`): tests may then switch that mock to an error it "
            "declares. Changing it rewrites no test by itself; use --force."
        ),
    ] = None,
    identity: Annotated[
        list[str] | None,
        typer.Option(
            help="The NAME of an identity the tests may act as (repeatable), the NAME of "
            "`hermetic run --identity NAME=...`. Which of them may call each operation is read "
            "from <suite>/.hermetic/access.json; tests then assert a refusal for the others. "
            "Changing either rewrites no test by itself; use --force."
        ),
    ] = None,
    model_id: Annotated[
        str | None,
        typer.Option(
            "--model",
            callback=_check_model,
            help="The model that writes the tests: a Claude model id or alias. By default "
            f"`{DEFAULT_MODEL}`; what answered is printed after the tests are written. Changing it "
            "rewrites no test by itself; use --force.",
        ),
    ] = None,
    security: Annotated[
        bool,
        typer.Option(
            "--security/--no-security",
            help="Also write the security tests that code derives from the spec (today: that "
            "every protected operation refuses a request with no credential or a junk one). "
            "They cost no model call and are rewritten when the spec changes.",
        ),
    ] = True,
    input_checks: Annotated[
        bool,
        typer.Option(
            "--input-checks/--no-input-checks",
            help="Also write the input checks that code derives from the spec: bad parameters "
            "and bodies that must be refused. They send real requests that can create data if the "
            "service accepts them, and cost no model call.",
        ),
    ] = True,
    idempotency_checks: Annotated[
        bool,
        typer.Option(
            "--idempotency-checks/--no-idempotency-checks",
            help="Also write the idempotency checks that code derives from the spec: each PUT, "
            "DELETE and POST that carries an idempotency key is sent twice, and the second "
            "answer must not be a server error, nor a refusal of what was accepted. They send "
            "real requests that can create data, and cost no model call.",
        ),
    ] = True,
    config: ConfigOption = None,
) -> None:
    """Write or update the test suite for the spec; only changed operations are rewritten."""
    if check and force:
        typer.echo("error: --check with --force would list every test: use one of them", err=True)
        raise typer.Exit(code=2)
    try:
        given = _inputs(config, service, spec=spec, docs=docs, suite=suite)
        model = run_ingest(_spec(given), given.docs)
        service_id = resolve_service(model.title, given.service)
        suite_dir = given.suite or _default_suite(service_id)
        # Read before --check answers, so that it refuses what `generate` would refuse.
        surfaces = _parse_mock_specs(mock_spec or [])
        names = list(dict.fromkeys(check_identity_name(name) for name in identity or []))
        access = load_access(suite_dir / ACCESS_NAME) if names else None
        if check:
            # Building the author asks nothing of the model: only its prompt version is read.
            version = make_author(model_id).prompt_version
            stale = pending_changes(
                model,
                version,
                suite_dir,
                access=access,
                security=security,
                inputs=input_checks,
                idempotency=idempotency_checks,
            )
            _echo_changes(stale)
            raise typer.Exit(code=1 if stale else 0)
        failures: list[OperationFailure] = []
        author = make_author(model_id)
        try:
            changes = generate_suite(
                model,
                author,
                suite_dir,
                force=force,
                mocks=surfaces,
                identities=names,
                access=access,
                failures=failures,
                security=security,
                inputs=input_checks,
                idempotency=idempotency_checks,
            )
        finally:  # the calls are paid for however authoring ends
            _echo_usage(_usage_of(author))
    except (
        ConfigError,
        IngestError,
        InvalidServiceError,
        GenerateError,
        ManifestError,
        AccessError,
        AuthError,
        OSError,
    ) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    _echo_changes(changes, failed=bool(failures))
    if failures:
        _echo_failures(failures)
        raise typer.Exit(code=2)


def _spec(given: _Inputs) -> Path:
    if given.spec is None:
        raise ConfigError(f"give the spec, or name it as the service's `spec` in {CONFIG_NAME}")
    return given.spec


def _default_suite(service: str) -> Path:
    """Generated tests are kept per microservice."""
    return Path("tests") / service


def _parse_mock_specs(values: list[str]) -> list[MockSurface]:
    """`--mock-spec NAME=FILE` values as what the author may tell a test; a mock whose spec
    declares no error has nothing to switch and is reported, not listed."""
    surfaces: list[MockSurface] = []
    seen: set[str] = set()
    for value in values:
        name, separator, path = value.partition("=")
        if not separator or not name or not path:
            raise GenerateError("--mock-spec expects NAME=FILE, for example carts=carts.yaml")
        try:
            check_mock_name(name)
        except MockError as exc:
            raise GenerateError(str(exc)) from exc
        if name in seen:
            raise GenerateError(f"--mock-spec {name!r} was given twice")
        seen.add(name)
        try:
            surface = mock_surface(name, run_ingest(Path(path), None))
        except ProvisionError as exc:  # a spec the stubs cannot be built from
            raise GenerateError(f"--mock-spec {name!r}: {exc}") from exc
        if surface is None:
            typer.echo(f"note: {path} declares no error a mock could answer with", err=True)
        else:
            surfaces.append(surface)
    return surfaces


def _parse_mocks(values: list[str]) -> dict[str, str]:
    """`--mock NAME=URL` values as a dict, refusing a typo before any test is run."""
    mocks: dict[str, str] = {}
    for value in values:
        name, separator, url = value.partition("=")
        if not separator or not name or not url:
            # not echoed: the value may hold a URL with a password
            raise ExecuteError("--mock expects NAME=URL, for example carts=http://127.0.0.1:8080")
        try:
            check_mock(
                name, url
            )  # first, so a name that is really the front of a URL is not echoed
        except MockError as exc:
            raise ExecuteError(str(exc)) from exc
        if name in mocks:
            raise ExecuteError(f"--mock {name!r} was given twice")
        mocks[name] = url
    return mocks


def _echo_seeded(seeded: Seeded) -> None:
    if seeded.dropped:
        typer.echo(f"access file: {seeded.dropped} earlier `found` entry(ies) removed")
    if seeded.reason is not None:
        typer.echo(f"access file: nothing seeded, {seeded.reason}")
        return
    typer.echo(
        f"access file: {seeded.seeded} operation(s) seeded from scopes, "
        f"{seeded.undecided} with scopes left for you to write"
    )


def _echo_failures(failures: list[OperationFailure]) -> None:
    for failure in failures:
        typer.echo(f"error: {failure.message}", err=True)
    typer.echo(
        f"error: {len(failures)} operation(s) have no test; the others were written. "
        "Run again to try these once more.",
        err=True,
    )


def _echo_changes(changes: list[SuiteChange], *, failed: bool = False) -> None:
    if not changes and not failed:  # "up to date" would contradict the failures that follow
        typer.echo("suite is up to date")
    for change in changes:
        typer.echo(f"{change.kind}: {change.test_id} ({change.reason})")


@app.command()
def export(
    service: Annotated[
        str | None, typer.Option(help="The microservice whose tests to export.")
    ] = None,
    suite: Annotated[
        Path | None, typer.Option(help="The suite directory; default tests/<service>.")
    ] = None,
    output: Annotated[
        Path | None,
        typer.Option(help="Where to write the archive; default hermetic-tests-<service>.zip."),
    ] = None,
    config: ConfigOption = None,
) -> None:
    """Pack a service's tests and the files committed beside them into one archive."""
    try:
        given = _inputs(config, service, suite=suite)
        service_id = resolve_service(None, given.service)
        suite_dir = given.suite or _default_suite(service_id)
        destination = output or Path(f"hermetic-tests-{service_id}.zip")
        packed = write_suite_zip(service_id, suite_dir, destination)
    except (ConfigError, InvalidServiceError, ExportError, OSError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(f"wrote {destination} ({len(packed)} files)")


@app.command()
def publish(
    service: Annotated[
        str | None, typer.Option(help="The microservice whose tests to publish.")
    ] = None,
    suite: Annotated[
        Path | None, typer.Option(help="The suite directory; default tests/<service>.")
    ] = None,
    publisher: Annotated[
        str,
        typer.Option(
            help="Where to deliver the suite: 'local' leaves it where it is, 'github-pr' opens "
            "a pull request (see docs/architecture.md); other names come from plugins in the "
            "hermetic.publishers entry-point group."
        ),
    ] = "local",
    config: ConfigOption = None,
) -> None:
    """Deliver a service's generated tests with a publisher."""
    try:
        given = _inputs(config, service, suite=suite)
        service_id = resolve_service(None, given.service)
        suite_dir = given.suite or _default_suite(service_id)
        require_tests(suite_dir)
        chosen = load_publisher(publisher)
        try:
            where = chosen.publish(service_id, suite_dir)
        except Exception as exc:  # a third-party publisher can fail in any way
            raise PublisherError(f"publisher {publisher!r} failed: {exc}") from exc
    except (ConfigError, InvalidServiceError, ExportError, PublisherError, OSError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(f"published {service_id} to {where}")


@app.command()
def run(
    target: Annotated[
        str,
        typer.Option(
            help="Base URL of the service under test. Given without a path "
            "(http://localhost:8080), it keeps the base path the --spec's servers are under, "
            "when they agree on one; a path of its own, a bare `/` included, is used as given."
        ),
    ],
    suite: Annotated[
        Path | None,
        typer.Argument(
            help="A pytest suite: a directory or a test file. Default: tests/<service>."
        ),
    ] = None,
    service: Annotated[
        str | None,
        typer.Option(help="The microservice under test; default: the --spec title."),
    ] = None,
    spec: Annotated[Path | None, typer.Option(help="OpenAPI file, to record its hashes.")] = None,
    docs: Annotated[
        Path | None, typer.Option(help="Design documents, to record their hashes.")
    ] = None,
    history_dir: Annotated[
        str,
        typer.Option(
            envvar=HISTORY_ENVVARS,
            help="Where run history is stored: a directory, or the address of a Hermetic "
            "server (http:// or https://; the token is read from HERMETIC_API_TOKEN), or a "
            "database URL. A command line is visible to other users, so give a password through "
            "HERMETIC_HISTORY or HERMETIC_DATABASE_URL instead.",
        ),
    ] = ".hermetic/runs",
    report_dir: Annotated[Path, typer.Option(help="Where file reports are written.")] = Path(
        "hermetic-reports"
    ),
    report: Annotated[
        list[str] | None,
        typer.Option(help="Sink to publish to (repeatable): markdown, html, json, stdout."),
    ] = None,
    generate_first: Annotated[
        bool, typer.Option("--generate", help="Update the suite from --spec before running it.")
    ] = False,
    timeout: Annotated[float, typer.Option(help="Per-request timeout in seconds.")] = 30.0,
    mock: Annotated[
        list[str] | None,
        typer.Option(
            help="A mock whose declared errors tests may switch on, as NAME=URL (repeatable): "
            "the URL `hermetic up` printed for that dependency."
        ),
    ] = None,
    logs: Annotated[
        list[str] | None,
        typer.Option(
            help="Where the service under test prints its logs, as KIND=WHERE (repeatable): "
            "docker=CONTAINER reads a container by name or id. A failing test then carries "
            "what was printed while it ran, with the run's credentials masked and nothing "
            "else: a log can hold other secrets, and it is kept with the run and shown in "
            "every report."
        ),
    ] = None,
    coverage: Annotated[
        str | None,
        typer.Option(
            help="Where the service under test writes a report of the code it ran, as "
            "KIND=PATH: lcov, cobertura (coverage.py, c8) or jacoco, read once the tests are "
            "over. The service must write the report itself, before the run ends. A report "
            "that cannot be read is noted on the run and never fails it. It shows that code "
            "ran, not that a test checked what it did."
        ),
    ] = None,
    mock_spec: Annotated[
        list[str] | None,
        typer.Option(
            help="With --generate: a downstream's OpenAPI file, as NAME=FILE (repeatable), so "
            "the tests written may switch that mock to an error it declares. Tests already "
            "written are kept: rewrite them with `hermetic generate --force`, and pass --mock "
            "for every mock a kept test switches."
        ),
    ] = None,
    auth: Annotated[
        list[str] | None,
        typer.Option(
            help="A credential every request carries (repeatable), read from environment "
            "variables so no secret is typed on the command line or kept in a file: "
            "bearer=VAR, basic=USER_VAR:PASS_VAR, header:NAME=VAR or query:NAME=VAR; or a login "
            "to the token URL the --spec declares: oauth2-password=USER_VAR:PASS_VAR or "
            "oauth2-client=ID_VAR:SECRET_VAR (add @SCHEME when the spec has several); or a login "
            "to the service's own endpoint that a JSON file describes: login=FILE (the request, "
            "the body with ${VAR} placeholders, where the token is in the reply, and the header "
            "that carries it). Names of variables are recorded with the run, never their values."
        ),
    ] = None,
    no_auth: Annotated[
        bool,
        typer.Option(
            "--no-auth",
            help="Run without credentials. Needed when --spec declares operations that require "
            "them and no --auth is given; the run is recorded as unauthenticated.",
        ),
    ] = False,
    identity: Annotated[
        list[str] | None,
        typer.Option(
            help="Another identity the tests can act as (repeatable): NAME=<an --auth value>, "
            "for example admin=bearer=ADMIN_TOKEN, user=oauth2-password=U_VAR:P_VAR or "
            "user=login=FILE. --auth "
            "is the default identity, which `hermetic_client` sends; a test picks another with "
            '`hermetic_as("admin")`. A name given twice adds a credential to it.'
        ),
    ] = None,
    setup: Annotated[
        list[str] | None,
        typer.Option(
            help="[IDENTITY=]FILE (repeatable): a JSON file with a `request` (POST /users) and a "
            '`body` ({"user": {"email": "${USER_EMAIL}", "password": "${USER_PASS}"}}) '
            "that makes this identity's test user. It is sent once, only when the identity's "
            "login (an OAuth2 flow or a login file) is refused with a 4xx other than 408 or "
            "429, and the login is then tried again; a run whose user exists sends nothing. "
            "Without a name it is for the --auth identity. The user is created in the service "
            "and left there; the run record says so."
        ),
    ] = None,
    seed_access_file: Annotated[
        bool,
        typer.Option(
            "--seed-access",
            help="With --generate: write the access file entries the spec's OAuth2 scopes and "
            "the scopes each login was granted decide, marked `found`. It needs every identity "
            "to log in: a fixed token says nothing of its scopes. Entries written by hand are "
            "never changed; `found` ones from an earlier run are replaced.",
        ),
    ] = False,
    scope: Annotated[
        list[str] | None,
        typer.Option(
            help="A scope to ask for with an OAuth2 login (repeatable). By default none is "
            "asked for and the server decides."
        ),
    ] = None,
    token_origin: Annotated[
        str | None,
        typer.Option(
            help="An OAuth2 login may go only to the target. Name another origin, such as "
            "https://idp.example, to log in there when the spec's token URL is on it; it is "
            "recorded with the run. Plain http is allowed only on this machine."
        ),
    ] = None,
    model_id: Annotated[
        str | None,
        typer.Option(
            "--model",
            callback=_check_model,
            help="With --generate: the model that writes the tests, a Claude model id or alias. "
            f"By default `{DEFAULT_MODEL}`; what answered is recorded with the run.",
        ),
    ] = None,
    security: Annotated[
        bool,
        typer.Option(
            "--security/--no-security",
            help="With --spec: check the fields of the responses the tests receive against the "
            "spec (a writeOnly field, or one a closed schema does not allow, fails; another "
            "unlisted field is a warning). With --generate: also write the security tests that "
            "code derives from the spec (today: that every protected operation refuses a request "
            "with no credential or a junk one). --no-security turns off both.",
        ),
    ] = True,
    input_checks: Annotated[
        bool,
        typer.Option(
            "--input-checks/--no-input-checks",
            help="With --generate: also write the input checks that code derives from the spec "
            "(bad parameters and bodies that must be refused). They send real requests that can "
            "create data if the service accepts them.",
        ),
    ] = True,
    idempotency_checks: Annotated[
        bool,
        typer.Option(
            "--idempotency-checks/--no-idempotency-checks",
            help="With --generate: also write the idempotency checks that code derives from the "
            "spec (each PUT, DELETE and POST with an idempotency key is sent twice). They send "
            "real requests that can create data.",
        ),
    ] = True,
    service_checks: Annotated[
        bool,
        typer.Option(
            "--service-checks/--no-service-checks",
            help="Check health, telemetry and TLS beside the tests: the health probes and /metrics "
            "the spec lists are asked without a credential, and with --logs the trace ids sent "
            "should show up in them. A health probe that does not answer with success fails (one "
            "that answers 401 or 403 both times only warns). On an https target, a certificate "
            "the tests' client rejects (the run stops there: no test is sent) and an accepted TLS "
            "1.0 or 1.1 fail; a certificate close "
            "to expiry and a missing Strict-Transport-Security header warn.",
        ),
    ] = True,
    health: Annotated[
        list[str] | None,
        typer.Option(
            help="A health probe path the spec does not list, as /status, under the --target "
            "and any base path it has (repeatable)."
        ),
    ] = None,
    canary: Annotated[
        bool,
        typer.Option(
            "--canary/--no-canary",
            help="With --spec: send two GETs the spec presents as safe (a strict one whose "
            "parameters the spec gives values for, and a tolerant one for an id that cannot "
            "exist, healthy on any answer below 500) before the first test and after every test, "
            "with the run's credential, and record the first test after which the service stops "
            "answering each. It skips a GET whose name suggests an effect (logout, login, reset, "
            "token, ...), by name only. It adds up to two requests per test (four when a failing "
            "probe is confirmed) and changes no test result. --no-canary turns it off, for a "
            "service where even that is too much, or a rate limit counts it.",
        ),
    ] = True,
    fail_on_break: Annotated[
        bool | None,
        typer.Option(
            "--fail-on-break/--no-fail-on-break",
            help="On by default whenever the canary runs (it needs --spec and no --no-canary; "
            "without them it is simply inactive, and only an explicit --fail-on-break is then "
            "an error). Exit 1 when a canary recorded a break, that is, the service "
            "stopped answering after a test and still did not answer when sent once more, as "
            "tests do. The run is recorded and reported as usual, one line names the first test "
            "it followed, and no test's status changes (the test passed its own assertions). The "
            "break is a finding about timing, not proof the test caused it. --no-fail-on-break "
            "keeps the exit code to the tests' results alone.",
        ),
    ] = None,
    config: ConfigOption = None,
    keep_bodies: KeepBodiesOption = DEFAULT_KEEP,
) -> None:
    """Run a suite against a target, record the run and publish reports.

    Tests reach the target only. With --mock, a test can also make that mock answer with an
    error its spec declares, through the `hermetic_mocks` fixture; whatever it switched is
    reset when the test ends. With --auth, every request carries the credential; a spec whose
    operations declare security needs --auth or --no-auth, so a missing secret cannot pass
    as a result.
    """
    keep = keep_choice(keep_bodies)  # a typo must not cost a run
    try:
        given = _inputs(config, service, spec=spec, docs=docs, suite=suite)
    except ConfigError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    service, spec, docs, suite = given.service, given.spec, given.docs, given.suite
    if docs is not None and spec is None:
        typer.echo("error: --docs needs --spec: the docs are read together with it", err=True)
        raise typer.Exit(code=2)
    if generate_first and spec is None:
        typer.echo("error: --generate needs --spec: the tests are written from it", err=True)
        raise typer.Exit(code=2)
    if mock_spec and not generate_first:
        typer.echo("error: --mock-spec needs --generate: it informs the tests written", err=True)
        raise typer.Exit(code=2)
    if model_id is not None and not generate_first:
        typer.echo("error: --model needs --generate: it picks what writes the tests", err=True)
        raise typer.Exit(code=2)
    if not input_checks and not generate_first:
        typer.echo(
            "error: --no-input-checks needs --generate: it changes what is written", err=True
        )
        raise typer.Exit(code=2)
    if not idempotency_checks and not generate_first:
        typer.echo(
            "error: --no-idempotency-checks needs --generate: it changes what is written",
            err=True,
        )
        raise typer.Exit(code=2)
    if health and not service_checks:
        typer.echo("error: --health with --no-service-checks would check nothing", err=True)
        raise typer.Exit(code=2)
    if len(health or []) > MAX_HEALTH:
        typer.echo(f"error: --health takes at most {MAX_HEALTH} paths", err=True)
        raise typer.Exit(code=2)
    if bad := [path for path in health or [] if not is_named_path(path)]:
        shown = redact_url(bad[0])
        typer.echo(f"error: --health is a path of the target, such as /healthz: {shown}", err=True)
        raise typer.Exit(code=2)
    if fail_on_break is True and not canary:
        typer.echo("error: --fail-on-break needs the canary: drop --no-canary", err=True)
        raise typer.Exit(code=2)
    if fail_on_break is True and spec is None:
        typer.echo("error: --fail-on-break needs --spec: the canary is chosen from it", err=True)
        raise typer.Exit(code=2)
    if seed_access_file and not (generate_first and identity):
        typer.echo(
            "error: --seed-access needs --generate and --identity: it writes what the tests "
            "written next are told",
            err=True,
        )
        raise typer.Exit(code=2)
    record: RunRecord | None = None
    try:
        model: ServiceModel | None = run_ingest(spec, docs) if spec is not None else None
        service_id = resolve_service(model.title if model else None, service)
        suite_dir = suite or _default_suite(service_id)
        # Before any step that costs money: a missing secret or a refused login must stop the
        # run here. The target is checked first, because a login goes to it.
        check_target(target)
        target, base_path_note = resolve_target(target, model.servers if model else [])
        if base_path_note is not None:
            typer.echo(f"target: {base_path_note}")
        credentials = resolve_auth(
            auth or [],
            no_auth=no_auth,
            model=model,
            target=target,
            timeout=timeout,
            scopes=scope or [],
            token_origin=token_origin,
            identities=identity or [],
            setups=setup or [],
        )
        for use in credentials.recorded_uses() if credentials else []:
            if use.provisioned:
                who = f"identity {use.identity}" if use.identity else "the --auth identity"
                typer.echo(f"auth: --setup made the test user of {who}, which stays in the service")
        check_identities(suite_dir, credentials)
        changes: list[SuiteChange] = []
        author = make_author(model_id) if generate_first else None
        # What a typo can break is checked before the step that pays for model calls and
        # rewrites the suite, so a bad `--report` does not cost a generation.
        mocks = _parse_mocks(mock or [])
        surfaces = _parse_mock_specs(mock_spec or [])
        for surface in surfaces:
            if surface.name not in mocks:  # its tests would fail with "no mock named"
                raise GenerateError(
                    f"--mock-spec {surface.name!r} needs a matching --mock {surface.name}=URL"
                )
        sinks = load_sinks(report or ["stdout"], SinkContext(output_dir=report_dir))
        log_sources = load_log_sources(logs or [])
        coverage_source = load_coverage_source(coverage)
        store = open_store(history_dir)
        if model is not None and author is not None:
            names = list(parse_identities(identity or []))
            access = load_access(suite_dir / ACCESS_NAME) if names else None
            if seed_access_file and access is not None:
                seeded = seed_access(model, credentials, access)
                if seeded.access != access:
                    save_access(suite_dir / ACCESS_NAME, seeded.access)
                access = seeded.access
                _echo_seeded(seeded)
            failures: list[OperationFailure] = []
            try:
                changes = generate_suite(
                    model,
                    author,
                    suite_dir,
                    mocks=surfaces,
                    identities=names,
                    access=access,
                    failures=failures,
                    security=security,
                    inputs=input_checks,
                    idempotency=idempotency_checks,
                )
            finally:
                _echo_usage(_usage_of(author))
            _echo_changes(changes, failed=bool(failures))
            if failures:  # a run of a suite with a gap would pass and hide it
                _echo_failures(failures)
                raise typer.Exit(code=2)
        record = run_suite(
            suite_dir,
            target,
            store,
            sinks,
            service=service_id,
            model=model,
            changes=changes,
            prompt_version=author.prompt_version if author else None,
            generation=_usage_of(author),
            timeout=timeout,
            mocks=mocks,
            auth=credentials,
            unauthenticated=no_auth,
            check_responses=security,
            logs=log_sources,
            coverage=coverage_source,
            canary=canary,
            service_checks=service_checks,
            health=health or [],
            fail_on_break=fail_on_break is not False and canary and spec is not None,
            keep=keep,
        )
    except (
        IngestError,
        InvalidServiceError,
        GenerateError,
        ManifestError,
        AccessError,
        ExecuteError,
        AuthError,
        RunStoreError,
        SinkError,
        LogSourceError,
        CoverageSourceError,
        OSError,
    ) as exc:
        typer.echo(f"error: {exc}", err=True)
        # A sink or store failure comes after the run happened: tests that failed still exit 1.
        record = exc.record if isinstance(exc, SinkError | RunStoreError) else None
        if record is None:
            raise typer.Exit(code=2) from exc
        broke = _broke(record, credentials, target)  # always said, even when tests failed too
        raise typer.Exit(code=1 if _any_failed(record) or broke else 2) from exc
    broke = _broke(record, credentials, target)
    if _any_failed(record) or broke:
        raise typer.Exit(code=1)


@app.command()
def load(
    target: Annotated[
        str,
        typer.Option(
            help="Base URL of the service to load. A path is chosen as for `run`. Another "
            "machine needs --allow-remote-load."
        ),
    ],
    spec: Annotated[
        Path | None,
        typer.Option(
            help="OpenAPI file: the load is the GETs it presents as safe (with --profile "
            "concurrency, its POSTs and PUTs)."
        ),
    ] = None,
    service: Annotated[
        str | None, typer.Option(help="The microservice under test; default: the --spec title.")
    ] = None,
    profile: Annotated[
        str,
        typer.Option(
            help="ramp: climb in equal levels from --start-rps to --max-rps. step: hold the "
            "start, then jump to the maximum. soak: hold --max-rps for the whole budget, in "
            "windows of --step-seconds, looking for what drifts. restart: hold --max-rps, kill "
            "the container --chaos names, start it again and see whether the service comes "
            "back within its limits. volume: no load at all; page through each list the spec "
            "lets be paged, one request at a time, and read every other safe GET once. "
            "concurrency: WRITES. Send each create, keyed POST and update the spec allows as a "
            "burst of --max-concurrency requests at once, and look for duplicates, keys not "
            "honoured and updates that mix; the records made are left in the service."
        ),
    ] = "ramp",
    start_rps: Annotated[float, typer.Option(help="Requests a second to start at.")] = 5,
    max_rps: Annotated[float, typer.Option(help="The highest rate to try.")] = 50,
    step_seconds: Annotated[float, typer.Option(help="How long each level lasts.")] = 20,
    hold_seconds: Annotated[
        float, typer.Option(help="With step: how long to hold the maximum; 0 is one step.")
    ] = 0,
    budget: Annotated[
        str | None,
        typer.Option(
            help="The time box for the load, such as 90s, 5m or 1h (the most). Default: 5m, "
            "10m for a soak, 3m for a restart and 2m for concurrency."
        ),
    ] = None,
    max_concurrency: Annotated[
        int | None,
        typer.Option(
            help="The most requests waiting for an answer at once; default 50. With --profile "
            "concurrency, the requests of one burst; default 10."
        ),
    ] = None,
    slo: Annotated[
        str,
        typer.Option(help="The limits a level must stay within; errors default to 1%."),
    ] = "p99=1000ms,errors=1%",
    auth: Annotated[
        list[str] | None, typer.Option(help="A credential, as for `run` (repeatable).")
    ] = None,
    no_auth: Annotated[bool, typer.Option("--no-auth", help="Load without credentials.")] = False,
    scope: Annotated[
        list[str] | None, typer.Option(help="A scope to ask for with an OAuth2 login.")
    ] = None,
    token_origin: Annotated[
        str | None, typer.Option(help="Another origin an OAuth2 login may go to, as for `run`.")
    ] = None,
    allow_remote_load: Annotated[
        str | None,
        typer.Option(help="The host of a target that is not this machine, to say you may load it."),
    ] = None,
    history_dir: Annotated[
        str,
        typer.Option(envvar=HISTORY_ENVVARS, help="Where the load run is stored, as for `run`."),
    ] = ".hermetic/runs",
    report_dir: Annotated[Path, typer.Option(help="Where file reports are written.")] = Path(
        "hermetic-reports"
    ),
    report: Annotated[
        list[str] | None,
        typer.Option(help="Report to give (repeatable): stdout, markdown, json."),
    ] = None,
    config: ConfigOption = None,
    workers: Annotated[
        int | None,
        typer.Option(
            help="Processes that send the load; default: one for every 800 requests a second of "
            "--max-rps, up to 8 and one fewer than the CPUs.",
        ),
    ] = None,
    metrics: Annotated[
        str | None,
        typer.Option(
            help="Read the service's memory and CPU while it is loaded, as KIND=WHERE: "
            "docker=NAME reads a container with `docker stats`. A soak looks for memory that "
            "keeps rising."
        ),
    ] = None,
    chaos: Annotated[
        str | None,
        typer.Option(
            help="With --profile restart: the one container to kill and start again, as "
            "docker=NAME. It may be the service's own or one it depends on."
        ),
    ] = None,
    down_seconds: Annotated[
        float, typer.Option(help="With --profile restart: how long the container stays down.")
    ] = 10,
    keep_bodies: KeepBodiesOption = DEFAULT_KEEP,
) -> None:
    """Find the rate at which a service breaks its limits. Never part of `run`.

    Only the spec's safe reads are sent, to the target only, inside the time box. Exit code 1
    when a limit was broken (one bad step that did not repeat is not), even if the run could then
    not be kept or reported; else 2 when it could not be done, kept or reported, was cut short,
    or could not send as fast as asked.

    `--profile restart --chaos docker=NAME` kills that one container under a steady load and
    starts it again: exit code 1 when the service is not back within its limits by the end, 2
    when it was over them before the kill (nothing is killed then).

    `--profile volume` writes nothing and takes no rate: it reads each list page by page to its
    end, or as far as its share of the time box goes. Exit code 1 when a page failed, the paging
    did not work as the spec says, pages got slower with depth or one was over the latency
    limit, or a list with no paging answered with 1000 items or 1 MB; 2 when a list was not
    read to its end.

    `--profile concurrency` writes: each create, keyed POST and update is sent as a burst of
    identical or competing requests at once. Exit code 1 when a burst got a server error, a
    duplicate was created that a lone request is refused, an idempotency key got different
    answers, or a record holds the values of several updates; 2 when not every write was tried.
    """
    keep = keep_choice(keep_bodies)
    if max_concurrency is None:
        max_concurrency = races.DEFAULT_BURST if profile == races.CONCURRENCY else 50
    formats = report or ["stdout"]
    try:
        given = _inputs(config, service, spec=spec)
        spec = _spec(given)
        if unknown := [name for name in formats if name not in load_report.FORMATS]:
            raise ValueError(f"--report is one of {', '.join(load_report.FORMATS)}: {unknown[0]}")
        load_command.check_ceilings(max_rps, max_concurrency, workers)
        settings = load_command.Settings(
            spec=str(spec),
            target=target,
            shape=profile,
            start_rps=start_rps,
            max_rps=max_rps,
            step_seconds=step_seconds,
            hold_seconds=hold_seconds,
            budget_s=load_command.parse_duration(
                budget
                or {"soak": "10m", "restart": "3m", races.CONCURRENCY: "2m"}.get(profile, "5m")
            ),
            max_concurrency=max_concurrency,
            workers=workers,
            metrics=metrics,
            chaos=chaos,
            down_seconds=down_seconds,
            slo=slo,
            limits=load_command.parse_slo(slo),
            auth=tuple(auth or []),
            no_auth=no_auth,
            scopes=tuple(scope or []),
            token_origin=token_origin,
            allow_remote=allow_remote_load,
            service=given.service,
        )
        load_command.check(settings)  # a run that cannot be done is refused before any request
        model = run_ingest(spec, None)
        service_id = resolve_service(model.title, given.service)
        check_target(target)
        target, base_path_note = resolve_target(target, model.servers)
        if base_path_note is not None:
            typer.echo(f"target: {base_path_note}")
        load_command.check_remote(target, allow_remote_load)  # before a login goes there
        credentials = resolve_auth(
            auth or [],
            no_auth=no_auth,
            model=model,
            target=target,
            scopes=scope or [],
            token_origin=token_origin,
        )
        store = open_load_store(history_dir)  # before the load, so a typo does not waste it
        record = load_command.load(
            replace(settings, target=target), model, service_id, credentials, typer.echo
        )
    except (
        ConfigError,
        IngestError,
        InvalidServiceError,
        ExecuteError,
        AuthError,
        RunStoreError,
        ValueError,
        OSError,
    ) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    except KeyboardInterrupt as exc:  # before the run began there is nothing to keep
        typer.echo("stopped, with nothing to keep", err=True)
        raise typer.Exit(code=2) from exc
    record = trim_load(record, keep)
    failed = False
    try:
        store.save_load(record)
    except (RunStoreError, OSError) as exc:  # the load happened: still report it
        typer.echo(f"error: the load run was not saved: {exc}", err=True)
        failed = True
    try:
        load_report.publish(record, formats, report_dir, typer.echo)
    except OSError as exc:
        typer.echo(f"error: the report was not written: {exc}", err=True)
        failed = True
    if any(finding.kind != "unconfirmed_breach" for finding in record.findings):
        raise typer.Exit(code=1)
    if failed or record.partial or record.stopped_because in (GENERATOR_LIMIT, UNHEALTHY):
        raise typer.Exit(code=2)


@app.command()
def serve(
    history_dir: Annotated[
        str,
        typer.Option(
            envvar=HISTORY_ENVVARS,
            help="Where run history is kept, and accepted runs are saved to: a directory or a "
            "database URL. A command line is visible to other users, so give a password through "
            "HERMETIC_HISTORY or HERMETIC_DATABASE_URL instead.",
        ),
    ] = ".hermetic/runs",
    host: Annotated[
        str, typer.Option(help="Address to listen on; loopback keeps it on this machine.")
    ] = "127.0.0.1",
    port: Annotated[int, typer.Option(min=1, max=65535, help="Port to listen on.")] = 8000,
    allowed_host: Annotated[
        list[str] | None,
        typer.Option(
            "--allowed-host",
            help=(
                "A host name the UI answers to, besides loopback and this machine's own names "
                "(repeatable; a port is ignored). '*' answers to any, which leaves it open to "
                "DNS rebinding."
            ),
        ),
    ] = None,
    public_url: Annotated[
        str | None,
        typer.Option(
            envvar="HERMETIC_PUBLIC_URL",
            help="The address people open the dashboard at (https://hermetic.example.com), "
            "which the links in account mail point to.",
        ),
    ] = None,
    trusted_proxy: Annotated[
        bool,
        typer.Option(
            "--trusted-proxy",
            envvar="HERMETIC_TRUSTED_PROXY",
            help="Reverse proxies in front of this server append the client to X-Forwarded-For: "
            "use it for the source IP of sign-in throttling and the audit trail (the client is "
            "the --proxy-hops-th entry from the right; 1 by default). Without it the socket "
            "peer is used, so only turn it on behind proxies that append the header and that "
            "clients cannot bypass. Everyone behind one source address shares one throttle.",
        ),
    ] = False,
    proxy_hops: Annotated[
        int,
        typer.Option(
            "--proxy-hops",
            envvar="HERMETIC_PROXY_HOPS",
            min=1,
            help="With --trusted-proxy: how many proxies append to X-Forwarded-For, so the "
            "client is this many entries from the right (1: one proxy; 2: a TLS proxy on the "
            "host in front of the bundled nginx).",
        ),
    ] = 1,
    audit_retention_days: Annotated[
        int | None,
        typer.Option(
            "--audit-retention-days",
            envvar="HERMETIC_AUDIT_RETENTION_DAYS",
            min=1,
            max=36500,
            help="Days the audit trail keeps an event (default 400). A job at startup and then "
            "daily removes older ones; nothing else deletes an event. They hold names, ids, the "
            "email an invitation went to and the source IP of a request.",
        ),
    ] = None,
    smtp_host: Annotated[
        str | None,
        typer.Option(
            envvar="HERMETIC_SMTP_HOST",
            help="The SMTP server that sends account mail (verification and reset links). The "
            "password is read from HERMETIC_SMTP_PASSWORD, never a flag.",
        ),
    ] = None,
    smtp_port: Annotated[
        int, typer.Option(envvar="HERMETIC_SMTP_PORT", min=1, max=65535, help="SMTP port.")
    ] = 587,
    smtp_user: Annotated[
        str | None,
        typer.Option(envvar="HERMETIC_SMTP_USER", help="SMTP user name (none: no login)."),
    ] = None,
    smtp_from: Annotated[
        str | None,
        typer.Option(envvar="HERMETIC_SMTP_FROM", help="The address account mail is sent from."),
    ] = None,
    smtp_security: Annotated[
        str,
        typer.Option(
            envvar="HERMETIC_SMTP_SECURITY",
            help="starttls (port 587), ssl (port 465) or none (a trusted local relay only).",
        ),
    ] = "starttls",
    log_mail_links: Annotated[
        bool,
        typer.Option(
            "--log-mail-links",
            envvar="HERMETIC_LOG_MAIL_LINKS",
            help="Development only: print account mail, links included, to the server log "
            "instead of sending it. A link is a bearer credential: anyone who can read the log "
            "can use it. Off by default.",
        ),
    ] = False,
    record_retention_days: Annotated[
        int | None,
        typer.Option(
            "--record-retention-days",
            envvar="HERMETIC_RECORD_RETENTION_DAYS",
            min=0,
            max=36500,
            help="Days run and load records are kept; 0 keeps them for ever. A job at startup "
            "and then daily removes older ones, by when each run began. Default: 90 for a "
            "database history, and for ever for a directory.",
        ),
    ] = None,
    keep_bodies: KeepBodiesOption = DEFAULT_KEEP,
) -> None:
    """Serve the run history as the dashboard's API; with HERMETIC_API_TOKEN, accept runs.

    On a database history the server also keeps accounts (see docs/dashboard.md)."""
    keep = keep_choice(keep_bodies)
    # Only `serve` needs the server (the dashboard extra), so the other commands skip its import.
    try:
        with needs_dashboard_extra():
            import uvicorn

            from hermetic.web import WILDCARD, create_app, hostname
            from hermetic.web.auth.setup import (
                AccountOptions,
                AccountSetupError,
                plan_accounts,
                smtp_settings,
            )
    except DashboardExtraError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from None

    if any(not hostname(entry) for entry in allowed_host or []):
        typer.echo("error: --allowed-host needs a host name, not an empty value", err=True)
        raise typer.Exit(code=2)
    hosts = _allowed_hosts(host, allowed_host or [])
    if host not in LOOPBACK_NAMES:
        typer.echo(
            f"warning: listening on {host}: anyone who can reach this port can read the run "
            "history, including request and response bodies (secrets are redacted)",
            err=True,
        )
    # Compared as the app compares them: a port is dropped, so '*:8000' is still the wildcard.
    if any(hostname(entry) == WILDCARD for entry in hosts):
        typer.echo(
            "warning: --allowed-host '*' turns off the Host check, so a web page you open can "
            "reach this server by rebinding its own domain to it, even if the port is firewalled",
            err=True,
        )
    token = os.environ.get(API_TOKEN_ENV) or None
    if token and not is_header_token(token):  # no client could send it
        typer.echo(
            f"error: {API_TOKEN_ENV} must be printable ASCII without spaces, so clients can send "
            "it",
            err=True,
        )
        raise typer.Exit(code=2)
    if token and len(token) < MIN_TOKEN_LENGTH:  # the only guard on writes, and not rate limited
        typer.echo(
            f"error: {API_TOKEN_ENV} must be at least {MIN_TOKEN_LENGTH} characters; make one with "
            "python -c 'import secrets; print(secrets.token_urlsafe(32))'",
            err=True,
        )
        raise typer.Exit(code=2)
    if token:
        typer.echo(
            "ingest is on: runs are accepted at /api/services/<service>/runs with the "
            f"{API_TOKEN_ENV} bearer token",
            err=True,
        )
        if host not in LOOPBACK_NAMES:
            typer.echo(
                "warning: the token and the runs travel unencrypted unless a TLS proxy fronts "
                "this server",
                err=True,
            )
    try:
        store = open_store(history_dir)
        loads = open_load_store(history_dir)
    except RunStoreError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    try:
        plan = plan_accounts(
            history_dir,
            AccountOptions(
                smtp=smtp_settings(
                    smtp_host, smtp_from, port=smtp_port, username=smtp_user, security=smtp_security
                ),
                log_mail_links=log_mail_links,
                public_url=public_url,
                trusted_proxy=trusted_proxy,
                proxy_hops=proxy_hops,
                audit_retention_days=audit_retention_days,
            ),
        )
    except AccountSetupError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from None
    for note in plan.notes:
        typer.echo(note, err=True)
    retention = record_retention_days
    if retention is None and is_database_url(history_dir):
        retention = DEFAULT_RECORD_RETENTION_DAYS
    retention = retention or None  # 0: for ever
    if retention is not None:
        typer.echo(
            f"retention: run and load records older than {retention} days are removed now and "
            "daily (--record-retention-days; 0 keeps them)",
            err=True,
        )
    uvicorn.run(
        create_app(store, hosts, token, plan.accounts, loads, keep, retention),
        host=host,
        port=port,
    )


MIN_TOKEN_LENGTH = 32
DEFAULT_RECORD_RETENTION_DAYS = 90  # for a database history


def _binds_every_interface(listen: str) -> bool:
    if not listen.strip():  # asyncio treats an empty host as every interface
        return True
    try:
        return ipaddress.ip_address(listen.strip("[]")).is_unspecified
    except ValueError:  # a host name, not an address
        return False


def _allowed_hosts(listen: str, extra: Sequence[str]) -> list[str]:
    """The `Host` values the UI answers to; anything else is refused.

    That is loopback, the names given with --allowed-host and the address it is asked to bind.
    On every interface no client sends the bound address, so this machine's own names stand in
    for it. A web page that rebinds its own domain to this server is not on the list.
    """
    from hermetic.web import LOOPBACK_HOSTS

    hosts = [*LOOPBACK_HOSTS, *extra]
    if _binds_every_interface(listen):
        hosts.extend(_machine_hosts())
    else:
        hosts.append(f"[{listen}]" if ":" in listen else listen)
    return hosts


def _machine_hosts() -> list[str]:
    """What a client on this machine's network may call it: its host name and its addresses."""
    name = socket.gethostname()
    try:
        found = socket.getaddrinfo(name, None)
    except (OSError, UnicodeError):  # unresolvable or unencodable name; the name still counts
        return [name]
    # IPv4 and IPv6 alike; an IPv6 address is bracketed and loses its zone, as in a `Host` header.
    addresses = {str(info[4][0]).partition("%")[0] for info in found}
    return [name, *sorted(f"[{a}]" if ":" in a else a for a in addresses)]


def _broke(record: RunRecord, credentials: Auth | None, target: str) -> bool:
    """Whether `--fail-on-break` fails the run; if so, say why on stderr, in one line.

    The text was masked when the canary was reported; it is masked again with every credential
    the run has now (a token a login fetched included) and made printable, as the other recorded
    text the command prints.
    """
    canary = record.canary
    found = first_break(canary) if canary is not None and canary.fails_run else None
    if canary is None or found is None:
        return False
    probe, culprit = found
    secrets = url_secrets(target).everything() | (
        credentials.all_secrets() if credentials else set()
    )
    line = (
        f"service stopped answering after {culprit.test_id} ({probe.operation}): "
        "failing the run because of --fail-on-break"
    )
    typer.echo(printable(mask_prose(line, secrets)), err=True)
    return True


def _any_failed(record: RunRecord) -> bool:
    return any(result.status in ("failed", "error") for result in record.results)
