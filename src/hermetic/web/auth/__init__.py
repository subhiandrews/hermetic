"""Accounts for the dashboard: sessions, the permission seam, mail, and the routes.

See "Accounts" in docs/architecture.md. Needs the dashboard extra (FastAPI, argon2-cffi).
"""

from hermetic.web.auth.mail import LogMailer, Mailer, MailMessage, SmtpMailer, SmtpSettings
from hermetic.web.auth.passwords import Passwords
from hermetic.web.auth.permissions import (
    AUTHENTICATED,
    DASHBOARD_READ,
    INGEST,
    PUBLIC,
    Permission,
    declare,
    require,
)
from hermetic.web.auth.provider import AuthProvider, LocalPasswordProvider
from hermetic.web.auth.service import Accounts

__all__ = [
    "AUTHENTICATED",
    "DASHBOARD_READ",
    "INGEST",
    "PUBLIC",
    "Accounts",
    "AuthProvider",
    "LocalPasswordProvider",
    "LogMailer",
    "MailMessage",
    "Mailer",
    "Passwords",
    "Permission",
    "SmtpMailer",
    "SmtpSettings",
    "declare",
    "require",
]
