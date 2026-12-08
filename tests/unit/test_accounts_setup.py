"""`hermetic serve` and accounts: which histories have them, and what the server prints."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import text
from typer.testing import CliRunner

from hermetic.cli import app
from hermetic.history.accounts import AccountError
from hermetic.history.migrate import _config, upgrade
from hermetic.history.sql_accounts import SqlAccountStore
from hermetic.history.sql_store import make_engine
from hermetic.web.auth.mail import LogMailer, SmtpMailer, SmtpSettings
from hermetic.web.auth.setup import (
    AccountOptions,
    AccountSetupError,
    plan_accounts,
    smtp_settings,
)

runner = CliRunner()


def database(tmp_path: Path, migrate: bool = True) -> str:
    url = f"sqlite:///{tmp_path / 'h.db'}"
    if migrate:
        upgrade(url)
    return url


# --- plan_accounts ---


def test_a_file_history_has_no_accounts_and_no_complaint(tmp_path: Path) -> None:
    plan = plan_accounts(str(tmp_path), AccountOptions())
    assert plan.accounts is None and plan.notes == []


def test_asking_for_accounts_on_a_file_history_is_an_error_not_a_silent_no_op(
    tmp_path: Path,
) -> None:
    for options in (
        AccountOptions(public_url="https://h.example.test"),
        AccountOptions(log_mail_links=True),
        AccountOptions(trusted_proxy=True),
        AccountOptions(smtp=SmtpSettings(host="m", sender="a@b.test")),
    ):
        with pytest.raises(AccountSetupError, match="need a database history"):
            plan_accounts(str(tmp_path), options)


def test_an_unreadable_database_is_a_setup_error_that_hides_the_url(tmp_path: Path) -> None:
    for location in (f"sqlite:///{tmp_path / 'no-dir' / 'hunter2.db'}", "mysql://u:hunter2@h/db"):
        with pytest.raises(AccountSetupError) as raised:
            plan_accounts(location, AccountOptions())
        assert "hunter2" not in str(raised.value)


def test_a_database_behind_head_is_refused_whatever_flags_are_given(tmp_path: Path) -> None:
    url = database(tmp_path, migrate=False)
    command.upgrade(_config(url), "0004")
    for options in (
        AccountOptions(),
        AccountOptions(log_mail_links=True, public_url="http://localhost:8080"),
    ):
        with pytest.raises(AccountSetupError, match="revision 0004, this version needs 0010") as e:
            plan_accounts(url, options)
        assert "run `hermetic db upgrade`" in str(e.value)


def test_a_database_from_a_newer_release_is_served_with_a_note(tmp_path: Path) -> None:
    url = database(tmp_path)
    with make_engine(url).begin() as connection:
        connection.execute(text("UPDATE alembic_version SET version_num = '9999'"))
    plan = plan_accounts(url, AccountOptions())
    assert any("revision 9999, newer than" in note for note in plan.notes)


def test_an_uninitialised_database_is_refused_with_the_upgrade_hint(tmp_path: Path) -> None:
    with pytest.raises(
        AccountSetupError, match=r"none \(no tables yet\).*run `hermetic db upgrade`"
    ):
        plan_accounts(database(tmp_path, migrate=False), AccountOptions())


def test_serve_refuses_a_database_behind_head_and_never_listens(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The run store needs migration 0005 too, so ingest and reads would fail on 0004."""
    calls = fake_uvicorn(monkeypatch)
    url = database(tmp_path, migrate=False)
    command.upgrade(_config(url), "0004")
    result = runner.invoke(app, ["serve", "--history-dir", url])
    assert result.exit_code == 2 and calls == []
    assert "error: the database is at revision 0004" in result.output
    assert "hermetic db upgrade" in result.output


def test_a_database_at_head_without_a_workspace_is_in_setup_mode_with_a_code(
    tmp_path: Path,
) -> None:
    plan = plan_accounts(database(tmp_path), AccountOptions())
    assert plan.accounts is not None
    setup, mail = plan.notes
    assert plan.accounts.setup_code in setup and "setup mode" in setup
    assert "--smtp-host" in mail and "--log-mail-links" in mail


def test_with_mail_configured_there_is_no_mail_note_and_the_mailer_is_the_one_asked_for(
    tmp_path: Path,
) -> None:
    url = database(tmp_path)
    log = plan_accounts(
        url, AccountOptions(log_mail_links=True, public_url="http://localhost:8080")
    )
    assert log.accounts is not None and isinstance(log.accounts.mailer, LogMailer)
    assert len(log.notes) == 1  # only the setup code
    smtp = plan_accounts(
        url,
        AccountOptions(
            smtp=SmtpSettings(host="m", sender="a@b.test"), public_url="https://h.example.test/"
        ),
    )
    assert smtp.accounts is not None and isinstance(smtp.accounts.mailer, SmtpMailer)
    assert smtp.accounts.public_url == "https://h.example.test"
    # Without it, mail is off by default.
    assert plan_accounts(url, AccountOptions()).accounts.mailer is None  # type: ignore[union-attr]


def test_printing_links_and_sending_them_cannot_both_be_asked_for(tmp_path: Path) -> None:
    both = AccountOptions(
        smtp=SmtpSettings(host="m", sender="a@b.test"),
        log_mail_links=True,
        public_url="https://h.example.test",
    )
    with pytest.raises(AccountSetupError, match="choose one"):
        plan_accounts(database(tmp_path), both)


def test_the_public_url_must_be_http_or_https_and_plain_http_is_warned_about(
    tmp_path: Path,
) -> None:
    url = database(tmp_path)
    bad_urls = (
        "hermetic.example.test",
        "ftp://h.example.test",
        "https://",
        "https://h/#frag",
        "https://h/?x=1",
        "https://h:99999",  # a port out of range
        "https://h:abc",
        "https://user:pw@h",
        "https://user@h",
    )
    for bad in (*bad_urls, "http://[::1"):  # the last one makes urlsplit itself raise
        with pytest.raises(AccountSetupError, match="--public-url"):
            plan_accounts(url, AccountOptions(public_url=bad))
    remote = plan_accounts(url, AccountOptions(public_url="http://h.example.test"))
    assert remote.notes[0].startswith("warning: --public-url is plain http")
    local = plan_accounts(url, AccountOptions(public_url="http://localhost:8080"))
    assert not any(note.startswith("warning") for note in local.notes)


def test_once_a_workspace_exists_no_setup_code_is_printed(tmp_path: Path) -> None:
    url = database(tmp_path)
    first = plan_accounts(url, AccountOptions())
    assert first.accounts is not None
    from datetime import UTC, datetime

    from sqlalchemy.orm import Session

    from hermetic.history.sql_models import OrgRow
    from hermetic.history.sql_store import make_engine
    from tests.accounts_support import make_env  # noqa: F401

    with Session(make_engine(url)) as session, session.begin():
        session.add(OrgRow(name="Acme", created_at=datetime.now(UTC)))
    assert plan_accounts(url, AccountOptions()).notes == []


def test_a_database_that_fails_when_asked_for_the_workspace_is_a_setup_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(self: SqlAccountStore) -> bool:
        raise AccountError("cannot read the workspace")

    monkeypatch.setattr(SqlAccountStore, "has_workspace", broken)
    with pytest.raises(AccountSetupError, match="cannot read the workspace"):
        plan_accounts(database(tmp_path), AccountOptions())


def test_smtp_settings_need_a_sender_and_a_known_security_and_read_the_password_from_the_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert smtp_settings(None, None, port=587, username=None, security="starttls") is None
    for given in (
        {"sender": "a@b.test", "username": None, "security": "starttls"},
        {"sender": None, "username": "u", "security": "starttls"},
        {"sender": None, "username": None, "security": "ssl"},
    ):
        with pytest.raises(AccountSetupError, match="need --smtp-host"):
            smtp_settings(None, port=587, **given)  # type: ignore[arg-type]
    with pytest.raises(AccountSetupError, match="--smtp-from"):
        smtp_settings("m", None, port=587, username=None, security="starttls")
    with pytest.raises(AccountSetupError, match="--smtp-security"):
        smtp_settings("m", "a@b.test", port=587, username=None, security="tls")
    monkeypatch.setenv("HERMETIC_SMTP_PASSWORD", "s3cret")
    found = smtp_settings("m", "a@b.test", port=465, username="u", security="ssl")
    assert found == SmtpSettings("m", "a@b.test", 465, "u", "s3cret", "ssl")
    with pytest.raises(AccountSetupError, match="unencrypted"):
        smtp_settings("m", "a@b.test", port=25, username="u", security="none")
    monkeypatch.delenv("HERMETIC_SMTP_PASSWORD")
    again = smtp_settings("m", "a@b.test", port=587, username=None, security="none")
    assert again is not None and again.password is None


# --- the serve command ---


def fake_uvicorn(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []
    monkeypatch.setattr("uvicorn.run", lambda served, **kwargs: calls.append(served))
    return calls


def status(served: Any) -> dict[str, Any]:
    reply = TestClient(served, base_url="http://localhost").get("/api/auth/status")
    return dict(reply.json())


def test_serve_over_a_directory_runs_exactly_as_before_without_accounts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = fake_uvicorn(monkeypatch)
    result = runner.invoke(app, ["serve", "--history-dir", str(tmp_path)])
    assert result.exit_code == 0 and "setup" not in result.output and "account" not in result.output
    assert status(calls[0])["accounts"] is False


def test_serve_over_a_database_starts_in_setup_mode_and_prints_the_setup_code(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = fake_uvicorn(monkeypatch)
    url = database(tmp_path)
    result = runner.invoke(
        app,
        [
            "serve",
            "--history-dir",
            url,
            "--log-mail-links",
            "--public-url",
            "http://localhost:8080",
            "--trusted-proxy",
        ],
    )
    assert result.exit_code == 0, result.output
    accounts = calls[0].state.accounts
    assert f"setup code to do it (printed here only): {accounts.setup_code}" in result.output
    assert accounts.trusted_proxy is True and accounts.proxy_hops == 1
    assert status(calls[0]) == {
        "accounts": True,
        "setup": True,
        "registration_open": True,
        "email": True,
        "signed_in": False,
    }


def test_serve_reads_the_smtp_flags_and_the_password_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = fake_uvicorn(monkeypatch)
    monkeypatch.setenv("HERMETIC_SMTP_PASSWORD", "s3cret")
    url = database(tmp_path)
    result = runner.invoke(
        app,
        [
            "serve",
            *("--history-dir", url),
            *("--smtp-host", "mail.example.test", "--smtp-port", "2525"),
            *("--smtp-from", "hermetic@example.test", "--smtp-user", "u"),
            *("--smtp-security", "ssl"),
            *("--public-url", "https://hermetic.example.test"),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "s3cret" not in result.output
    mailer = calls[0].state.accounts.mailer
    assert isinstance(mailer, SmtpMailer)
    assert mailer._settings == SmtpSettings(
        "mail.example.test", "hermetic@example.test", 2525, "u", "s3cret", "ssl"
    )


@pytest.mark.parametrize(
    "flags",
    [
        ["--smtp-host", "m"],  # no --smtp-from
        ["--log-mail-links", "--smtp-host", "m", "--smtp-from", "a@b.test"],
        ["--public-url", "not a url"],
    ],
)
def test_serve_refuses_account_flags_that_cannot_work(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, flags: list[str]
) -> None:
    calls = fake_uvicorn(monkeypatch)
    result = runner.invoke(app, ["serve", "--history-dir", database(tmp_path), *flags])
    assert result.exit_code == 2 and result.output.startswith("error:") and calls == []


@pytest.mark.parametrize("flags", [["--smtp-from", "a@b.test"], ["--smtp-security", "none"]])
def test_serve_refuses_smtp_flags_without_a_host_over_a_directory_too(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, flags: list[str]
) -> None:
    calls = fake_uvicorn(monkeypatch)
    for history in (database(tmp_path), str(tmp_path / "files")):
        result = runner.invoke(app, ["serve", "--history-dir", history, *flags])
        assert result.exit_code == 2 and "need --smtp-host" in result.output and calls == []


def test_serve_refuses_account_flags_over_a_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = fake_uvicorn(monkeypatch)
    result = runner.invoke(app, ["serve", "--history-dir", str(tmp_path), "--trusted-proxy"])
    assert result.exit_code == 2 and "need a database history" in result.output and calls == []


def test_empty_account_variables_from_the_compose_file_count_as_unset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = fake_uvicorn(monkeypatch)
    empty = dict.fromkeys(
        (
            "HERMETIC_PUBLIC_URL",
            "HERMETIC_SMTP_HOST",
            "HERMETIC_SMTP_USER",
            "HERMETIC_SMTP_PASSWORD",
            "HERMETIC_SMTP_FROM",
            "HERMETIC_LOG_MAIL_LINKS",
        ),
        "",
    )
    result = runner.invoke(
        app,
        ["serve", "--history-dir", database(tmp_path)],
        env={**empty, "HERMETIC_SMTP_PORT": "587", "HERMETIC_SMTP_SECURITY": "starttls"},
    )
    assert result.exit_code == 0, result.output
    accounts = calls[0].state.accounts
    assert accounts.mailer is None and accounts.public_url is None  # off unless asked for
    assert accounts.trusted_proxy is False
    result = runner.invoke(
        app,
        ["serve", "--history-dir", database(tmp_path)],
        env={**empty, "HERMETIC_TRUSTED_PROXY": "true"},
    )
    assert calls[1].state.accounts.trusted_proxy is True
    assert result.exit_code == 0, result.output
    assert calls[1].state.accounts.proxy_hops == 1
    result = runner.invoke(
        app,
        ["serve", "--history-dir", database(tmp_path)],
        env={**empty, "HERMETIC_PROXY_HOPS": ""},
    )
    assert result.exit_code == 0, result.output
    assert calls[2].state.accounts.proxy_hops == 1  # an empty HERMETIC_PROXY_HOPS is unset


def test_proxy_hops_come_from_the_flag_or_the_environment_and_must_be_positive(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = fake_uvicorn(monkeypatch)
    url = database(tmp_path)
    result = runner.invoke(
        app, ["serve", "--history-dir", url, "--trusted-proxy", "--proxy-hops", "2"]
    )
    assert result.exit_code == 0, result.output
    assert calls[0].state.accounts.proxy_hops == 2
    result = runner.invoke(
        app,
        ["serve", "--history-dir", url, "--trusted-proxy"],
        env={"HERMETIC_PROXY_HOPS": "3"},
    )
    assert result.exit_code == 0, result.output
    assert calls[1].state.accounts.proxy_hops == 3
    for bad in ("0", "-1", "two"):
        result = runner.invoke(
            app, ["serve", "--history-dir", url, "--trusted-proxy", "--proxy-hops", bad]
        )
        assert result.exit_code == 2 and len(calls) == 2
