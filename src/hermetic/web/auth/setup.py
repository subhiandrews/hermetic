"""Turning accounts on for `hermetic serve`: which histories can have them, and what to print.

Accounts live in the database, so only a database history has them. A file history keeps today's
behaviour exactly (open reads, the shared ingest token); asking for accounts on one is an error,
not a silent no-op, so nobody believes a server is protected when it is not.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Literal, cast
from urllib.parse import urlsplit

from hermetic.history.accounts import AccountError
from hermetic.history.location import is_database_url
from hermetic.history.migrate import MigrationError, current_revision, head_revision, is_newer
from hermetic.history.sql_accounts import SqlAccountStore
from hermetic.history.store import RunStoreError
from hermetic.net import LOOPBACK_NAMES
from hermetic.web.auth.mail import LogMailer, Mailer, SmtpMailer, SmtpSettings
from hermetic.web.auth.service import DEFAULT_AUDIT_RETENTION_DAYS, Accounts

SMTP_PASSWORD_ENV = "HERMETIC_SMTP_PASSWORD"
SECURITY_CHOICES = ("starttls", "ssl", "none")
DEFAULT_SECURITY = "starttls"  # what `--smtp-security` is when not given


class AccountSetupError(Exception):
    """The accounts the server was asked for cannot be set up; the text says why."""


@dataclass(frozen=True)
class AccountOptions:
    """The account flags of `hermetic serve`."""

    smtp: SmtpSettings | None = None
    log_mail_links: bool = False
    public_url: str | None = None
    trusted_proxy: bool = False
    proxy_hops: int = 1  # with trusted_proxy: the client is this many entries from the right
    audit_retention_days: int | None = None  # None: the default, 400 days

    @property
    def asked_for(self) -> bool:
        return bool(
            self.smtp
            or self.log_mail_links
            or self.public_url
            or self.trusted_proxy
            or self.audit_retention_days is not None
        )


@dataclass(frozen=True)
class AccountsPlan:
    accounts: Accounts | None
    notes: list[str] = field(default_factory=list)  # lines for the server log


def _is_database(location: str) -> bool:
    lowered = location.lower()
    # As `open_store` reads it: another scheme is a database it will refuse by name.
    return is_database_url(location) or (
        "://" in lowered and not lowered.startswith(("http://", "https://"))
    )


def _mailer(options: AccountOptions) -> Mailer | None:
    if options.smtp and options.log_mail_links:
        raise AccountSetupError(
            "choose one of --smtp-host and --log-mail-links: the first sends the links, the "
            "second prints them to the server log"
        )
    if options.smtp:
        return SmtpMailer(options.smtp)
    return LogMailer() if options.log_mail_links else None


def _public_url(url: str | None) -> list[str]:
    """Notes about the public URL; refuses one the links could not use."""
    if url is None:
        return []
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 (reading it validates the port: it raises for a bad one)
    except ValueError:  # such as an unclosed `[` in the host or a port that is not a number
        raise AccountSetupError("--public-url must be an http:// or https:// address") from None
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise AccountSetupError("--public-url must be an http:// or https:// address")
    if parts.scheme == "http" and parts.hostname not in LOOPBACK_NAMES:
        return [
            "warning: --public-url is plain http: the links in mail, and sign-in itself, travel "
            "unencrypted unless a TLS proxy fronts this server"
        ]
    return []


def plan_accounts(location: str, options: AccountOptions) -> AccountsPlan:
    """The accounts for a server over the history at `location`, and what to tell the operator.

    No accounts (and no complaint) for a file history unless the flags asked for them.
    """
    if not _is_database(location):
        if options.asked_for:
            raise AccountSetupError(
                "accounts need a database history: give --history-dir a postgresql:// or "
                "sqlite:/// URL (a directory of files has no accounts)"
            )
        return AccountsPlan(None)
    try:
        found, expected = current_revision(location), head_revision()
    except (MigrationError, RunStoreError) as exc:
        raise AccountSetupError(str(exc)) from None
    newer = is_newer(found)
    if found != expected and not newer:
        # Whatever flags were given: the run store itself reads and writes `org_id` (0005), so a
        # database behind head fails on ingest and on every read, not only on accounts.
        raise AccountSetupError(
            f"the database is at revision {found or 'none (no tables yet)'}, this version needs "
            f"{expected}: run `hermetic db upgrade`"
        )
    notes = _public_url(options.public_url)
    if newer:
        notes = [
            *notes,
            f"the database is at revision {found}, newer than this version's {expected}: what the "
            "newer release added is ignored",
        ]
    store = SqlAccountStore(location)
    accounts = Accounts(
        store,
        mailer=_mailer(options),
        public_url=options.public_url,
        trusted_proxy=options.trusted_proxy,
        proxy_hops=options.proxy_hops,
        audit_retention_days=options.audit_retention_days or DEFAULT_AUDIT_RETENTION_DAYS,
    )
    try:
        setup = not store.has_workspace()
    except AccountError as exc:
        raise AccountSetupError(str(exc)) from None
    if setup:
        notes.append(
            "setup mode: this install has no account yet, so reads are open and a banner asks "
            "someone to register the Owner. The one-time setup code to do it (printed here "
            f"only): {accounts.setup_code}"
        )
        if accounts.mailer is None or accounts.public_url is None:
            notes.append(
                "note: registration sends a verification link, and this server cannot send "
                "email yet: set --smtp-host, --smtp-from and --public-url (development: "
                "--log-mail-links with --public-url)"
            )
    return AccountsPlan(accounts, notes)


def smtp_settings(
    host: str | None,
    sender: str | None,
    *,
    port: int,
    username: str | None,
    security: str,
) -> SmtpSettings | None:
    """The SMTP flags as settings (the password only from the environment, never a flag)."""
    if host is None:
        # Flags only an SMTP server gives meaning to: ignoring them would start without mail.
        # This runs before the history is looked at, so a file history is told the same.
        if sender or username or security != DEFAULT_SECURITY:
            raise AccountSetupError("--smtp-from, --smtp-user and --smtp-security need --smtp-host")
        return None
    if not sender:
        raise AccountSetupError("--smtp-host needs --smtp-from, the address mail is sent from")
    if security not in SECURITY_CHOICES:
        raise AccountSetupError("--smtp-security must be starttls, ssl or none")
    if username and security == "none":
        raise AccountSetupError(
            "--smtp-user with --smtp-security none would send the SMTP password unencrypted: "
            "use starttls or ssl, or drop --smtp-user for a trusted local relay"
        )
    return SmtpSettings(
        host=host,
        sender=sender,
        port=port,
        username=username,
        password=os.environ.get(SMTP_PASSWORD_ENV) or None,
        security=cast("Literal['starttls', 'ssl', 'none']", security),
    )
