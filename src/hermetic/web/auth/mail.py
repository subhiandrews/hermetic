"""Email: a pluggable `Mailer`, SMTP first, and a log-printing one that must be asked for.

A link in a mail is a bearer credential, so printing it to the server log (anyone who can read the
log could use it) is an explicit opt-in (`--log-mail-links`), off by default.
"""

from __future__ import annotations

import logging
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Literal, Protocol

_logger = logging.getLogger("hermetic.mail")

MAIL_HELP = (
    "this server cannot send email, so it cannot issue links: start it with --smtp-host, "
    "--smtp-from and --public-url (or HERMETIC_SMTP_HOST, HERMETIC_SMTP_FROM and "
    "HERMETIC_PUBLIC_URL); for development only, --log-mail-links with --public-url prints the "
    "links to the server log instead"
)


@dataclass(frozen=True)
class MailMessage:
    to: str
    subject: str
    body: str


class Mailer(Protocol):
    def send(self, message: MailMessage) -> None:
        """Deliver the message, or raise. Blocking: the web layer calls it in a thread pool."""
        ...


@dataclass(frozen=True)
class SmtpSettings:
    host: str
    sender: str
    port: int = 587
    username: str | None = None
    password: str | None = None
    security: Literal["starttls", "ssl", "none"] = "starttls"
    timeout: float = 20.0


class SmtpMailer:
    def __init__(self, settings: SmtpSettings) -> None:
        self._settings = settings

    def send(self, message: MailMessage) -> None:
        s = self._settings
        mail = EmailMessage()
        mail["From"] = s.sender
        mail["To"] = message.to
        mail["Subject"] = message.subject
        mail.set_content(message.body)
        if s.security == "ssl":
            client: smtplib.SMTP = smtplib.SMTP_SSL(
                s.host, s.port, timeout=s.timeout, context=ssl.create_default_context()
            )
        else:
            client = smtplib.SMTP(s.host, s.port, timeout=s.timeout)
        with client:
            if s.security == "starttls":
                client.starttls(context=ssl.create_default_context())
            if s.username:
                client.login(s.username, s.password or "")
            client.send_message(mail)


class LogMailer:
    """Writes each message, links included, to the server log. For development."""

    def send(self, message: MailMessage) -> None:
        _logger.warning("mail to %s: %s\n%s", message.to, message.subject, message.body)
