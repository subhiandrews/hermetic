from __future__ import annotations

import zipfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hermetic.cli import app
from hermetic.config import MAX_CONFIG_BYTES, Config, ConfigError, ServiceConfig, load_config
from hermetic.diffing.manifest import file_name_for
from tests.fakes import FakeAuthor

PETSTORE = Path(__file__).parent.parent / "fixtures" / "petstore" / "openapi.json"
runner = CliRunner()


def write(folder: Path, text: str) -> Path:
    path = folder / "hermetic.toml"
    path.write_text(text)
    return path


def make_suite(root: Path) -> Path:
    (root / ".hermetic").mkdir(parents=True)
    (root / "test_a.py").write_text("# a\n")
    (root / ".hermetic" / "manifest.json").write_text("{}")
    return root


# --- the file ---


def test_without_a_file_there_is_no_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert load_config() is None


def test_a_file_in_the_current_directory_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    write(tmp_path, 'version = 1\n[services.orders]\nsuite = "hermetic/orders"\n')
    found = load_config()
    assert found == Config({"orders": ServiceConfig(suite=Path("hermetic/orders"))})
    assert found is not None and found.only_service() == "orders"


def test_paths_are_resolved_against_the_folder_of_the_file(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        "version = 1\n"
        '[services.orders]\nspec = "api/openapi.yaml"\ndocs = "docs"\n'
        '[services.billing]\nspec = "/srv/billing/openapi.yaml"\n',
    )
    found = load_config(path)
    assert found is not None
    assert found.services["orders"] == ServiceConfig(
        spec=tmp_path / "api/openapi.yaml", docs=tmp_path / "docs"
    )
    assert found.services["billing"].spec == Path("/srv/billing/openapi.yaml")
    assert found.only_service() is None  # two services: neither is the one meant


def test_a_file_that_names_no_service_is_an_empty_configuration(tmp_path: Path) -> None:
    found = load_config(write(tmp_path, "version = 1\n"))
    assert found == Config({})
    assert found is not None and found.only_service() is None


def test_a_named_file_must_exist(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="does not exist"):
        load_config(tmp_path / "other.toml")


def test_a_symlink_is_not_read(tmp_path: Path) -> None:
    real = write(tmp_path, "version = 1\n")
    link = tmp_path / "link.toml"
    link.symlink_to(real)
    with pytest.raises(ConfigError, match="is a symlink"):
        load_config(link)


def test_what_cannot_be_read_is_an_error_not_a_traceback(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="cannot read"):
        load_config(tmp_path)  # a folder


def test_a_file_too_large_to_be_one_is_refused(tmp_path: Path) -> None:
    path = write(tmp_path, "#" * (MAX_CONFIG_BYTES + 1))
    with pytest.raises(ConfigError, match="is larger than"):
        load_config(path)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("version = ", "is not valid TOML"),
        ("a = " + "[" * 5000, "is not valid TOML"),
        ("version = 1\nextra = 2\n", "has an unknown key: 'extra'"),
        ("version = true\n", "must say `version = 1`"),
        ("version = 1.0\n", "must say `version = 1`"),
        ("", "must say `version = 1`"),
        ("version = 2\n", "must say `version = 1`"),
        ('version = 1\nservices = "orders"\n', "`services` must be a table"),
        ('version = 1\n[services."../x"]\n', "is not a service id"),
        ("version = 1\n[services]\norders = 3\n", "services.orders must be a table"),
        (
            'version = 1\n[services.orders]\nrepo = "a/b"\n',
            "services.orders has an unknown key: 'repo'",
        ),
        ("version = 1\n[services.orders]\nspec = 3\n", "services.orders.spec must be a path"),
        ('version = 1\n[services.orders]\nsuite = ""\n', "services.orders.suite must be a path"),
        (
            'version = 1\n[services.orders]\nspec = "a\\u001b[31m.yaml"\n',
            "services.orders.spec must be a path",
        ),
        ('version = 1\n[services.orders]\ndocs = "a\\u0000b"\n', "services.orders.docs must be a"),
    ],
)
def test_a_file_hermetic_does_not_understand_is_refused(
    tmp_path: Path, text: str, message: str
) -> None:
    with pytest.raises(ConfigError, match=message):
        load_config(write(tmp_path, text))


def test_a_file_that_is_not_text_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "hermetic.toml"
    path.write_bytes(b"\xff\xfe")
    with pytest.raises(ConfigError, match="is not valid TOML"):
        load_config(path)


# --- the commands ---


def test_a_command_takes_the_service_and_its_suite_from_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    write(tmp_path, 'version = 1\n[services.orders]\nsuite = "hermetic/orders"\n')
    make_suite(tmp_path / "hermetic" / "orders")
    result = runner.invoke(app, ["export"])
    assert result.exit_code == 0, result.output
    with zipfile.ZipFile(tmp_path / "hermetic-tests-orders.zip") as archive:
        assert "orders/test_a.py" in archive.namelist()
    published = runner.invoke(app, ["publish"])
    assert published.exit_code == 0, published.output
    assert "published orders to hermetic/orders" in published.output


def test_an_option_wins_over_the_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    write(tmp_path, 'version = 1\n[services.orders]\nsuite = "hermetic/orders"\n')
    make_suite(tmp_path / "elsewhere")
    result = runner.invoke(app, ["publish", "--suite", "elsewhere"])
    assert result.exit_code == 0, result.output
    assert "published orders to elsewhere" in result.output


def test_a_file_with_several_services_needs_the_service_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    write(
        tmp_path,
        'version = 1\n[services.orders]\nsuite = "a"\n[services.billing]\nsuite = "b"\n',
    )
    make_suite(tmp_path / "b")
    unnamed = runner.invoke(app, ["publish"])
    assert unnamed.exit_code == 2
    assert "name the service with --service" in unnamed.output
    named = runner.invoke(app, ["publish", "--service", "billing"])
    assert named.exit_code == 0, named.output
    assert "published billing to b" in named.output


def test_a_service_the_file_does_not_name_keeps_the_default_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    write(tmp_path, 'version = 1\n[services.orders]\nsuite = "hermetic/orders"\n')
    make_suite(tmp_path / "tests" / "petstore")
    result = runner.invoke(app, ["publish", "--service", "petstore"])
    assert result.exit_code == 0, result.output
    assert "published petstore to tests/petstore" in result.output


def test_a_file_named_on_the_command_line_is_read_from_where_it_is(tmp_path: Path) -> None:
    home = tmp_path / "tests-repo"
    make_suite(home / "suites" / "orders")
    path = write(home, 'version = 1\n[services.orders]\nsuite = "suites/orders"\n')
    result = runner.invoke(app, ["publish", "--config", str(path)])
    assert result.exit_code == 0, result.output
    assert f"published orders to {home / 'suites' / 'orders'}" in result.output


def test_a_command_without_a_file_behaves_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["compose"])
    assert result.exit_code == 2
    assert "name the service with --service" in result.output


def test_the_mock_stack_commands_take_the_service_from_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    write(tmp_path, 'version = 1\n[services.orders]\nsuite = "hermetic/orders"\n')
    composed = runner.invoke(app, ["compose"])
    assert composed.exit_code == 2
    assert "no dependencies in hermetic/orders" in composed.output
    stubbed = runner.invoke(app, ["stubs", "--name", "mail", "--spec", str(PETSTORE)])
    assert stubbed.exit_code == 2
    assert "no dependencies for 'orders'" in stubbed.output


@pytest.mark.parametrize(
    "command",
    [
        ["export"],
        ["publish"],
        ["compose"],
        ["up"],
        ["down"],
        ["stubs", "--name", "mail", "--spec", "x.json"],
        ["generate"],
        ["discover"],
        ["run", "--target", "http://127.0.0.1:1"],
    ],
)
def test_every_command_reports_a_bad_file_and_exits_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: list[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    write(tmp_path, "version = 7\n")
    result = runner.invoke(app, command)
    assert result.exit_code == 2
    assert "error: hermetic.toml must say `version = 1`" in result.output


def test_generate_reads_the_spec_and_the_suite_from_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("hermetic.cli.make_author", lambda model=None: FakeAuthor())
    write(
        tmp_path,
        f'version = 1\n[services.pets]\nspec = "{PETSTORE}"\nsuite = "hermetic/pets"\n',
    )
    result = runner.invoke(app, ["generate", "--no-security"])
    assert result.exit_code == 0, result.output
    assert (tmp_path / "hermetic" / "pets" / file_name_for("addPet")).exists()
    assert not (tmp_path / "tests").exists()


def test_generate_without_a_spec_anywhere_says_where_to_give_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    write(tmp_path, 'version = 1\n[services.pets]\nsuite = "hermetic/pets"\n')
    result = runner.invoke(app, ["generate"])
    assert result.exit_code == 2
    assert "give the spec, or name it as the service's `spec` in hermetic.toml" in result.output


def test_discover_without_documents_anywhere_says_where_to_name_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["discover", str(PETSTORE)])
    assert result.exit_code == 2
    assert "name the design documents with --docs or in hermetic.toml" in result.output


def test_run_takes_the_spec_from_the_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    write(tmp_path, 'version = 1\n[services.pets]\nspec = "missing.json"\n')
    result = runner.invoke(app, ["run", "--target", "http://127.0.0.1:1"])
    assert result.exit_code == 2
    assert "missing.json" in result.output  # the spec the file names was the one looked for


@pytest.mark.parametrize(
    "text",
    [
        'version = 1\n"\\u001b[31mred" = 2\n',  # an unknown key
        'version = 1\n[services.orders]\n"\\u001b[31mred" = "x"\n',  # one inside a service
        'version = 1\n[services."\\u001b[31mred"]\n',  # a service name
        '["\\u001b[31mred"]\n["\\u001b[31mred"]\n',  # the parser quotes a table declared twice
    ],
)
def test_no_message_carries_what_a_terminal_would_act_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    monkeypatch.chdir(tmp_path)
    write(tmp_path, text)
    with pytest.raises(ConfigError) as info:
        load_config()
    assert str(info.value).isprintable()
    for command in (
        ["export"],
        ["publish"],
        ["compose"],
        ["up"],
        ["down"],
        ["stubs", "--name", "mail", "--spec", "x.json"],
        ["generate"],
        ["discover"],
        ["run", "--target", "http://127.0.0.1:1"],
    ):
        result = runner.invoke(app, command)
        assert result.exit_code == 2
        assert "\x1b" not in result.output


def test_a_configuration_error_is_printable_whoever_raises_it() -> None:
    assert str(ConfigError("a \x1b[31m key\r\n")) == "a \\x1b[31m key\\r\\n"


def test_a_spec_that_is_not_the_one_the_file_names_is_another_service_s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("hermetic.cli.make_author", lambda model=None: FakeAuthor())
    (tmp_path / "orders.json").write_text(PETSTORE.read_text())
    (tmp_path / "billing.json").write_text(PETSTORE.read_text())
    write(
        tmp_path,
        'version = 1\n[services.orders]\nspec = "orders.json"\nsuite = "hermetic/orders"\n',
    )
    other = runner.invoke(app, ["generate", "billing.json", "--no-security"])
    assert other.exit_code == 0, other.output
    assert not (tmp_path / "hermetic").exists()  # not written into the orders suite
    assert len(list((tmp_path / "tests").glob("*/test_*.py"))) > 0  # but under its own title

    same = runner.invoke(app, ["generate", "./orders.json", "--no-security"])
    assert same.exit_code == 0, same.output
    assert (tmp_path / "hermetic" / "orders" / file_name_for("addPet")).exists()


def test_a_file_that_names_no_spec_still_gives_its_one_service_to_a_spec_given_here(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("hermetic.cli.make_author", lambda model=None: FakeAuthor())
    write(tmp_path, 'version = 1\n[services.pets]\nsuite = "hermetic/pets"\n')
    result = runner.invoke(app, ["generate", str(PETSTORE), "--no-security"])
    assert result.exit_code == 0, result.output
    assert (tmp_path / "hermetic" / "pets" / file_name_for("addPet")).exists()


def test_a_stack_named_on_the_command_line_is_stopped_whatever_the_file_says(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    write(tmp_path, "version = 7\n")
    stopped: list[str] = []
    monkeypatch.setattr("hermetic.cli.stop_stack", stopped.append)
    down = runner.invoke(app, ["down", "--service", "orders"])
    assert down.exit_code == 0, down.output
    assert stopped == ["orders"]
    up = runner.invoke(app, ["up", "--service", "orders"])
    assert up.exit_code == 2
    assert "hermetic.toml" not in up.output  # the missing compose file is what stops it


def test_documents_the_file_names_are_left_out_of_a_run_that_has_no_spec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    write(tmp_path, 'version = 1\n[services.pets]\ndocs = "docs"\n')
    result = runner.invoke(app, ["run", "--target", "not a url"])
    assert result.exit_code == 2
    assert "--docs needs --spec" not in result.output  # no --docs was given
    asked = runner.invoke(app, ["run", "--target", "not a url", "--docs", "docs"])
    assert "--docs needs --spec" in asked.output  # one given here still needs it


def test_discover_asks_for_the_spec_before_the_documents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    write(tmp_path, 'version = 1\n[services.pets]\nsuite = "hermetic/pets"\n')
    result = runner.invoke(app, ["discover"])  # neither is named anywhere
    assert result.exit_code == 2
    assert "give the spec" in result.output
