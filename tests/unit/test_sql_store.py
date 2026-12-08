"""What is particular to SqlRunStore and its migrations; the shared contract is in
test_run_store.py, which runs against this store too."""

from __future__ import annotations

import ast
from collections.abc import Callable
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import func, select, text

from hermetic.contract.record import CanaryBreak, CanaryProbeReport, CanaryReport
from hermetic.history import RunRecord, RunStoreError, open_store
from hermetic.history.location import is_database_url
from hermetic.history.migrate import (
    MigrationError,
    _config,
    current_revision,
    head_revision,
    is_newer,
    upgrade,
)
from hermetic.history.sql_models import Base, PayloadRow, RunRow, ServiceRow, TestResultRow
from hermetic.history.sql_store import SqlRunStore, make_engine, sqlalchemy_url
from tests.factories import make_record, make_result


def database(tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'history.db'}"


@pytest.fixture
def url(tmp_path: Path) -> str:
    location = database(tmp_path)
    upgrade(location)
    return location


def rich_record(run_id: str = "r1", **overrides: object) -> RunRecord:
    failing = {
        "test_id": "t::failing",
        "operation_id": "getOwner",
        "status": "failed",
        "duration_ms": 12.5,
        "message": "boom",
        "exchanges": [
            {
                "method": "GET",
                "url": "http://svc/owners/7",
                "request_headers": {"Accept": "application/json"},
                "request_body": None,
                "status_code": 200,
                "response_headers": {"Content-Type": "application/json"},
                "response_body": '{"telephone": null}',
                "duration_ms": 3.0,
            }
        ],
        "curl": "curl http://svc/owners/7",
        "warnings": ["slow"],
        "started_at": "2026-01-01T00:00:00+00:00",
        "finished_at": "2026-01-01T00:00:01+00:00",
        "logs": [{"source": "docker:api", "text": "line", "marks": [{"line": 0, "test_id": "x"}]}],
        "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
        "cause": "schema",
        "cause_detail": "GET /owners/{id} 200",
        "cause_operation": "GET /owners/{id}",
        "cause_status": 200,
        "cause_signature": "sig",
    }
    fields: dict[str, object] = {
        "service_version": "3.2.1",
        "results": [make_result("passed"), failing, make_result("skipped")],
        "changes": [{"kind": "added", "test_id": "a", "reason": "new"}],
        "auth": [{"scheme": "bearer", "variables": ["TOKEN"]}],
        "cause_groups": [
            {"cause": "schema", "status": 200, "operations": 1, "tests": 1, "test_ids": ["t"]}
        ],
        "cause_groups_omitted": 2,
        "doc_hashes": {"docs/a.md": "abc"},
    }
    fields.update(overrides)
    return make_record(run_id, **fields)


def test_a_full_record_reads_back_exactly_as_it_was_saved(url: str) -> None:
    record = rich_record()
    store = SqlRunStore(url)
    store.save(record)
    assert store.get("default", "r1") == record


def test_results_keep_their_order(url: str) -> None:
    record = rich_record()
    store = SqlRunStore(url)
    store.save(record)
    assert [r.test_id for r in store.get("default", "r1").results] == [
        r.test_id for r in record.results
    ]


def test_the_service_version_is_listed_and_older_records_have_none(url: str) -> None:
    store = SqlRunStore(url)
    store.save(rich_record("with"))
    store.save(make_record("without"))
    versions = {s.run_id: s.service_version for s in store.list()}
    assert versions == {"with": "3.2.1", "without": None}


def test_a_run_is_stored_with_its_status_and_counts(url: str) -> None:
    store = SqlRunStore(url)
    store.save(rich_record("bad"))
    store.save(make_record("good", results=[make_result("passed")], service="other"))
    with make_engine(url).connect() as connection:
        rows = connection.execute(
            select(RunRow.run_id, RunRow.status, RunRow.passed, RunRow.failed, RunRow.skipped)
        ).all()
    assert sorted(tuple(r) for r in rows) == [
        ("bad", "failed", 1, 1, 1),
        ("good", "passed", 1, 0, 0),
    ]


def test_saving_a_run_again_leaves_no_orphans(url: str) -> None:
    store = SqlRunStore(url)
    store.save(rich_record())
    store.save(make_record("r1", results=[make_result("passed")]))
    with make_engine(url).connect() as connection:
        counts = [
            connection.scalar(select(func.count()).select_from(table))
            for table in (ServiceRow, RunRow, TestResultRow, PayloadRow)
        ]
    assert counts == [1, 1, 1, 1]  # one service, one run, and only the new run's one result


def test_a_nul_character_is_replaced_not_fatal(url: str) -> None:
    # PostgreSQL cannot store U+0000 in text or JSON; one in a response body must not lose the run.
    record = rich_record(
        results=[
            {
                "test_id": "t",
                "operation_id": None,
                "status": "failed",
                "duration_ms": 1.0,
                "message": "bad\x00message",
                "curl": None,
                "exchanges": [
                    {
                        "method": "GET",
                        "url": "http://svc/",
                        "request_headers": {"x\x00": "y"},
                        "request_body": None,
                        "status_code": 200,
                        "response_headers": {},
                        "response_body": "a\x00b",
                        "duration_ms": 1.0,
                    }
                ],
            }
        ]
    )
    store = SqlRunStore(url)
    store.save(record)
    (result,) = store.get("default", "r1").results
    assert result.message == "bad�message"
    assert result.exchanges[0].response_body == "a�b"
    assert result.exchanges[0].request_headers == {"x�": "y"}


def test_a_service_filed_by_another_writer_in_the_meantime_is_reused(
    url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqlRunStore(url)
    store.save(make_record("r1", service="alpha"))
    # The look finds nothing, as when a second writer files the service just after it.
    monkeypatch.setattr("hermetic.history.sql_store.find_service", lambda session, name: None)
    store.save(make_record("r2", service="alpha"))
    assert [s.runs for s in store.services()] == [2]


def test_an_uninitialised_database_says_how_to_initialise_it(tmp_path: Path) -> None:
    store = SqlRunStore(database(tmp_path))
    for call in (
        lambda: store.list(),
        lambda: store.services(),
        lambda: store.get("default", "r1"),
        lambda: store.results("default", "r1", limit=10),
        lambda: store.result("default", "r1", "t"),
        lambda: store.curls("default", "r1"),
        lambda: store.coverage("default", "r1"),
        lambda: store.canary("default", "r1"),
        lambda: store.save(make_record()),
    ):
        with pytest.raises(RunStoreError, match="hermetic db upgrade"):
            call()


def test_a_database_failure_never_quotes_the_data(tmp_path: Path) -> None:
    store = SqlRunStore(database(tmp_path))
    with pytest.raises(RunStoreError) as raised:
        store.save(make_record(target="http://secret-target.example"))
    assert "secret-target" not in str(raised.value)


def test_a_row_that_is_no_longer_a_valid_run_is_reported_corrupt(url: str) -> None:
    store = SqlRunStore(url)
    store.save(make_record("r1", results=[make_result("passed")]))
    with make_engine(url).begin() as connection:
        connection.execute(text("UPDATE test_results SET status = 'bogus'"))
    with pytest.raises(RunStoreError, match="corrupt") as raised:
        store.get("default", "r1")
    assert "bogus" not in str(raised.value)


@pytest.mark.parametrize(
    "column,value,read",
    [
        ("status", "bogus", lambda s: s.results("default", "r1", limit=10)),
        ("status", "bogus", lambda s: s.result("default", "r1", "t::failed")),
        ("cause", "bogus", lambda s: s.curls("default", "r1")),
    ],
)
def test_a_result_row_that_is_not_valid_is_reported_corrupt_by_the_narrow_reads(
    url: str, column: str, value: str, read: Callable[[SqlRunStore], object]
) -> None:
    store = SqlRunStore(url)
    store.save(make_record("r1", results=[make_result("failed", test_id="t::failed", curl="c")]))
    with make_engine(url).begin() as connection:
        connection.execute(text(f"UPDATE test_results SET {column} = '{value}'"))
    with pytest.raises(RunStoreError, match="corrupt") as raised:
        read(store)
    assert value not in str(raised.value)


def test_paging_and_counting_results_never_read_the_payload_table(url: str) -> None:
    store = SqlRunStore(url)
    store.save(make_record("r1", results=[make_result("failed", curl="c"), make_result("passed")]))
    with make_engine(url).begin() as connection:
        connection.execute(text("DROP TABLE test_result_payloads"))
    page = store.results("default", "r1", statuses=["failed"], limit=10)
    assert page.total == 1 and page.counts.passed == 1
    with pytest.raises(RunStoreError):  # the single result and the curls do need it
        store.result("default", "r1", "t::failed")


def test_coverage_reads_neither_the_results_nor_their_payloads(url: str) -> None:
    store = SqlRunStore(url)
    spec = {
        "operations": {"covered": 1, "total": 1},
        "responses": {"covered": 1, "total": 1},
        "parameters": {"covered": 0, "total": 0},
        "body_fields": {"covered": 0, "total": 0},
        "security": {"covered": 0, "total": 0},
    }
    store.save(make_record("r1", spec_coverage=spec, results=[make_result("failed", curl="c")]))
    with make_engine(url).begin() as connection:
        connection.execute(text("DROP TABLE test_result_payloads"))
        connection.execute(text("DROP TABLE test_results"))
    coverage = store.coverage("default", "r1")
    assert coverage.spec is not None and coverage.spec.operations.covered == 1


def test_a_coverage_column_that_is_not_valid_is_reported_corrupt(url: str) -> None:
    store = SqlRunStore(url)
    store.save(make_record("r1"))
    with make_engine(url).begin() as connection:
        connection.execute(text('UPDATE runs SET spec_coverage = \'{"operations": "bogus"}\''))
    with pytest.raises(RunStoreError, match="corrupt") as raised:
        store.coverage("default", "r1")
    assert "bogus" not in str(raised.value)


def test_the_canary_is_read_without_the_results(url: str) -> None:
    store = SqlRunStore(url)
    canary = {"canaries": [{"kind": "strict", "state": "watched", "probes": 2}]}
    store.save(make_record("r1", canary=canary, results=[make_result("failed", curl="c")]))
    with make_engine(url).begin() as connection:
        connection.execute(text("DROP TABLE test_result_payloads"))
        connection.execute(text("DROP TABLE test_results"))
    found = store.canary("default", "r1").canary
    assert found is not None and found.canaries[0].probes == 2


def test_a_canary_column_that_is_not_valid_is_reported_corrupt(url: str) -> None:
    store = SqlRunStore(url)
    store.save(make_record("r1"))
    with make_engine(url).begin() as connection:
        connection.execute(text('UPDATE runs SET canary = \'{"canaries": "bogus"}\''))
    with pytest.raises(RunStoreError, match="corrupt") as raised:
        store.canary("default", "r1")
    assert "bogus" not in str(raised.value)


def test_code_coverage_is_read_without_the_results(url: str) -> None:
    store = SqlRunStore(url)
    code = {"source": "lcov:x", "lines_covered": 1, "lines_total": 2}
    store.save(make_record("r1", code_coverage=code, results=[make_result("failed", curl="c")]))
    with make_engine(url).begin() as connection:
        connection.execute(text("DROP TABLE test_result_payloads"))
        connection.execute(text("DROP TABLE test_results"))
    found = store.coverage("default", "r1").code
    assert found is not None and found.lines_covered == 1


def test_a_code_coverage_column_that_is_not_valid_is_reported_corrupt(url: str) -> None:
    store = SqlRunStore(url)
    store.save(make_record("r1"))
    with make_engine(url).begin() as connection:
        connection.execute(text('UPDATE runs SET code_coverage = \'{"lines_covered": "bogus"}\''))
    with pytest.raises(RunStoreError, match="corrupt") as raised:
        store.coverage("default", "r1")
    assert "bogus" not in str(raised.value)


def test_an_in_memory_database_is_shared_by_every_connection() -> None:
    store = SqlRunStore("sqlite://")
    Base.metadata.create_all(store._engine)  # no migration ran: the tables are made directly
    store.save(make_record("r1"))
    assert [s.run_id for s in store.list()] == ["r1"]


def test_a_missing_driver_is_a_store_error_that_hides_the_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise ImportError("no driver")

    monkeypatch.setattr("hermetic.history.sql_store.create_engine", broken)
    with pytest.raises(RunStoreError, match="invalid database URL") as raised:
        SqlRunStore("postgresql://user:hunter2@localhost/db")
    assert "hunter2" not in str(raised.value)


def test_an_unknown_database_dialect_is_a_store_error_that_hides_the_url() -> None:
    with pytest.raises(RunStoreError, match="invalid database URL") as raised:
        SqlRunStore("sqlite+nosuchdriver://user:hunter2@localhost/db")
    assert "hunter2" not in str(raised.value)


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("postgresql://u:p@h/db", "postgresql+psycopg://u:p@h/db"),
        ("postgres://u:p@h/db", "postgresql+psycopg://u:p@h/db"),
        ("POSTGRESQL://u:p@h/db", "postgresql+psycopg://u:p@h/db"),
        ("postgresql+asyncpg://u@h/db", "postgresql+asyncpg://u@h/db"),
        ("sqlite:///x.db", "sqlite:///x.db"),
    ],
)
def test_a_plain_postgresql_url_means_the_installed_driver(location: str, expected: str) -> None:
    assert sqlalchemy_url(location) == expected


def test_a_url_for_an_unsupported_database_is_refused_not_taken_for_a_directory() -> None:
    with pytest.raises(RunStoreError) as raised:
        open_store("mysql://user:hunter2@host/db")
    assert "hunter2" not in str(raised.value)


@pytest.mark.parametrize(
    ("location", "is_database"),
    [
        ("postgresql://u@h/db", True),
        ("postgres://u@h/db", True),
        ("postgresql+psycopg://u@h/db", True),
        ("sqlite:///x.db", True),
        ("sqlite://", True),
        (".hermetic/runs", False),
        ("http://localhost:8000", False),
        ("/var/lib/runs", False),
    ],
)
def test_open_store_tells_a_database_from_a_directory_and_a_server(
    location: str, is_database: bool
) -> None:
    assert is_database_url(location) is is_database
    assert isinstance(open_store(location), SqlRunStore) is is_database


# --- migrations ---


def test_a_new_database_is_at_no_revision_until_upgraded(tmp_path: Path) -> None:
    location = database(tmp_path)
    assert current_revision(location) is None
    assert upgrade(location) == head_revision()
    assert current_revision(location) == head_revision()


def test_upgrading_twice_changes_nothing(url: str) -> None:
    store = SqlRunStore(url)
    store.save(rich_record())
    assert upgrade(url) == head_revision()
    assert store.get("default", "r1") == rich_record()  # the data is still there


def test_a_run_saved_before_spec_coverage_reads_without_it(tmp_path: Path) -> None:
    location = database(tmp_path)
    command.upgrade(_config(location), "0001")
    assert current_revision(location) == "0001"
    with make_engine(location).begin() as connection:
        connection.execute(text("INSERT INTO services (id, name) VALUES (1, 'default')"))
        connection.execute(
            text(
                "INSERT INTO runs (service_id, run_id, started_at, finished_at, target, "
                "tool_version, schema_version, unauthenticated, status, passed, failed, errors, "
                "skipped, added, modified, dropped, cause_groups_omitted, doc_hashes, changes, "
                "auth, outages, cause_groups) VALUES (1, 'old', 'a', 'b', 'http://svc', '0', 1, "
                "0, 'passed', 0, 0, 0, 0, 0, 0, 0, 0, '{}', '[]', '[]', '[]', '[]')"
            )
        )
    assert upgrade(location) == head_revision() == "0010"
    store = SqlRunStore(location)
    assert store.get("default", "old").spec_coverage is None
    (summary,) = store.list()
    assert summary.operations_percent is None and summary.responses_percent is None
    assert store.get("default", "old").code_coverage is None
    assert store.coverage("default", "old").code is None
    assert summary.lines_percent is None
    assert store.get("default", "old").canary is None


def test_a_run_saved_before_the_canary_reads_without_one_and_the_next_keeps_it(
    tmp_path: Path,
) -> None:
    location = database(tmp_path)
    store = SqlRunStore(location)
    command.upgrade(_config(location), "0003")
    with make_engine(location).begin() as connection:
        connection.execute(text("INSERT INTO services (id, name) VALUES (1, 'default')"))
        connection.execute(
            text(
                "INSERT INTO runs (service_id, run_id, started_at, finished_at, target, "
                "tool_version, schema_version, unauthenticated, status, passed, failed, errors, "
                "skipped, added, modified, dropped, cause_groups_omitted, doc_hashes, changes, "
                "auth, outages, cause_groups) VALUES (1, 'old', 'a', 'b', 'http://svc', '0', 1, "
                "0, 'passed', 0, 0, 0, 0, 0, 0, 0, 0, '{}', '[]', '[]', '[]', '[]')"
            )
        )
    assert upgrade(location) == head_revision()
    assert store.get("default", "old").canary is None
    canary = CanaryReport(
        canaries=[
            CanaryProbeReport(
                kind="tolerant",
                operation="GET /ping/{id}",
                state="watched",
                probes=2,
                breaks=[
                    CanaryBreak(test_id="t", before=404, after=None, detail="no answer: timeout")
                ],
            )
        ]
    )
    store.save(rich_record(run_id="new", canary=canary))
    assert store.get("default", "new").canary == canary


def test_an_unreachable_database_is_a_migration_error_that_hides_the_url(tmp_path: Path) -> None:
    location = f"sqlite:///{tmp_path / 'missing-dir' / 'hunter2.db'}"
    calls: list[Callable[[], object]] = [
        lambda: current_revision(location),
        lambda: upgrade(location),
    ]
    for call in calls:
        with pytest.raises(MigrationError) as raised:
            call()
        assert "hunter2" not in str(raised.value)


def test_an_unknown_revision_is_a_migration_error(tmp_path: Path) -> None:
    location = database(tmp_path)
    upgrade(location)
    with make_engine(location).begin() as connection:
        connection.execute(text("UPDATE alembic_version SET version_num = 'from_the_future'"))
    with pytest.raises(MigrationError) as raised:
        upgrade(location)
    assert "from_the_future" not in str(raised.value)


def test_this_version_works_against_a_newer_releases_database(tmp_path: Path) -> None:
    location = database(tmp_path)
    upgrade(location)
    with make_engine(location).begin() as connection:  # what a later release might add
        connection.execute(text("ALTER TABLE runs ADD COLUMN from_later TEXT"))
        connection.execute(text("CREATE TABLE later_things (id INTEGER PRIMARY KEY)"))
        connection.execute(text("UPDATE alembic_version SET version_num = '9999'"))
    assert upgrade(location) == current_revision(location) == "9999"  # left as it is
    store = SqlRunStore(location)
    store.save(rich_record())
    assert [run.run_id for run in store.list("default")] == ["r1"]


def test_only_a_later_number_is_a_newer_revision() -> None:
    assert is_newer("9999")
    for revision in (None, head_revision(), "0001", "from_the_future", ""):
        assert not is_newer(revision)


def test_a_long_service_version_is_kept(url: str) -> None:
    store = SqlRunStore(url)
    store.save(rich_record(service_version="1.0.0-" + "x" * 500))
    assert store.get("default", "r1").service_version == "1.0.0-" + "x" * 500


def test_a_password_with_an_unencoded_at_sign_is_a_store_error_that_hides_it() -> None:
    with pytest.raises(RunStoreError) as raised:
        make_engine("postgresql://user:pa@ss:word@host/db")
    assert "pa@ss" not in str(raised.value) and "word" not in str(raised.value)


def test_the_migrations_build_exactly_the_tables_the_store_uses(url: str) -> None:
    with make_engine(url).connect() as connection:
        differences = compare_metadata(MigrationContext.configure(connection), Base.metadata)
    assert differences == []


# Tables no release deletes rows from, so a reference to one never refuses a delete.
NEVER_DELETED = ("services", "orgs")
# Shipped before the rule on references, and in every release that works with a newer database.
REFERENCES_USERS = ("0006_members.py", "0007_tokens.py")


def _breaks_older_releases(source: str) -> list[str]:
    """What in a migration would lose an older release data or refuse its writes."""
    found = [
        name
        for name in (
            "drop_",
            "alter_column",
            "rename_table",
            "execute(",
            "def downgrade",
            "batch_alter_table",
            "create_unique_constraint",
            "create_foreign_key",
            "create_check_constraint",
            "create_primary_key",
            "create_exclude_constraint",
        )
        if name in source
    ]
    calls = [node for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Call)]

    def named(call: ast.Call) -> str:
        return str(getattr(call.func, "attr", getattr(call.func, "id", "")))

    def argument(call: ast.Call, position: int, name: str) -> ast.expr | None:
        if len(call.args) > position:
            return call.args[position]
        return next((k.value for k in call.keywords if k.arg == name), None)

    def not_literally(call: ast.Call, name: str, value: str) -> bool:
        """Whether `name` is given and is anything but `value`: a variable is not read."""
        return any(k.arg == name and ast.unparse(k.value) != value for k in call.keywords)

    # A table the same script creates has no older writer, so a unique index on it is fine.
    created = {
        ast.unparse(table)
        for call in calls
        if named(call) == "create_table" and (table := argument(call, 0, "name")) is not None
    }
    # But a reference from it can refuse an older release's delete of the row referred to.
    safe = {*created, *(repr(table) for table in NEVER_DELETED)}
    for call in calls:
        if named(call) == "ForeignKeyConstraint":
            found.append("a table-level foreign key")
        if named(call) == "ForeignKey":
            target = argument(call, 0, "column")
            text_of = target.value if isinstance(target, ast.Constant) else None
            referred = str(text_of).split(".")[0]
            ondelete = argument(call, 99, "ondelete")
            removes = ondelete is not None and ast.unparse(ondelete) in ("'CASCADE'", "'SET NULL'")
            if repr(referred) not in safe and not removes:
                found.append("a reference that can refuse a delete")
        if named(call) == "create_index" and not_literally(call, "unique", "False"):
            table = argument(call, 1, "table_name")
            if table is None or ast.unparse(table) not in created:
                found.append("a unique index on an existing table")
        if named(call) != "add_column":
            continue
        column = argument(call, 1, "column")
        if not isinstance(column, ast.Call) or named(column) != "Column":
            found.append("a column this check cannot read")
            continue
        inner = {named(node) for node in ast.walk(column) if isinstance(node, ast.Call)}
        if inner & {"ForeignKey", "UniqueConstraint", "CheckConstraint"} or not_literally(
            column, "unique", "False"
        ):
            found.append("a column with a constraint")
        # An older release inserts rows without the column.
        required = not_literally(column, "nullable", "True")
        if required and not any(k.arg == "server_default" for k in column.keywords):
            found.append("a required column with no default")
    return found


def test_migrations_only_add() -> None:
    # The upgrade rule (docs/architecture.md, Database): a release never drops, renames or
    # retypes, so an older version keeps working against a newer schema and a failed upgrade
    # loses nothing. Destructive changes are made in a later release, once nothing reads the old.
    versions = Path(__file__).parents[2] / "src/hermetic/history/migrations/versions"
    scripts = sorted(versions.glob("[0-9]*.py"))
    assert scripts
    for script in scripts:
        found = _breaks_older_releases(script.read_text())
        if script.name in REFERENCES_USERS:
            found = [what for what in found if what != "a reference that can refuse a delete"]
        assert found == [], script.name


@pytest.mark.parametrize(
    "body",
    [
        'op.create_index("i", "runs", ["a"], unique=True)',
        'op.create_index("i", table_name="runs", columns=["a"], unique=True)',
        'op.add_column("runs", sa.Column("a", sa.Integer, sa.ForeignKey("t.id")))',
        'op.add_column("runs", sa.Column("a", sa.Integer, unique=True))',
        'op.add_column("runs", sa.Column("a", sa.Integer, sa.CheckConstraint("a > 0")))',
        'op.add_column("runs", column=sa.Column("a", sa.Integer, nullable=False))',
        'op.add_column("runs", make_column())',
        'with op.batch_alter_table("runs") as table: pass',
        'op.create_unique_constraint("u", "runs", ["a"])',
        'op.create_index("i", "runs", ["a"], unique=flag)',
        'op.create_table("t", sa.Column("r", sa.Integer, sa.ForeignKey("runs.id")))',
        'op.create_table("t", sa.Column("r", sa.ForeignKey("runs.id", ondelete="RESTRICT")))',
        'op.create_table("t", sa.ForeignKeyConstraint(["r"], ["runs.id"]))',
        'op.create_table("t")\nop.create_index("i", "runs", ["a"], unique=True)',
    ],
)
def test_the_migration_check_refuses_what_would_break_an_older_release(body: str) -> None:
    assert _breaks_older_releases(body)


def test_the_migration_check_allows_additions() -> None:
    assert not _breaks_older_releases(
        'op.create_table("t", sa.Column("a", sa.Integer, unique=True))\n'
        'op.create_index("i", "t", ["a"], unique=True)\n'
        'op.create_index("j", "runs", ["a"])\n'
        'op.create_table("u", sa.Column("t", sa.ForeignKey("t.a")))\n'
        'op.create_table("v", sa.Column("s", sa.ForeignKey("services.id")))\n'
        'op.create_table("w", sa.Column("r", sa.ForeignKey("runs.id", ondelete="CASCADE")))\n'
        'op.add_column("runs", sa.Column("b", sa.Integer, nullable=False, server_default="0"))\n'
    )
