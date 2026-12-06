"""The account flows: registration, verification, sign-in and out, reset, password change.

`Accounts` is what `create_app` is given to turn accounts on. It holds the account store, the
mailer and the settings, and every flow lives here so the routes stay thin. Replies never say
whether an address has an account: resend, reset and sign-in answer the same for both.
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial

from fastapi import BackgroundTasks
from starlette.concurrency import run_in_threadpool

from hermetic.history.accounts import (
    AccountStore,
    ApiTokenRecord,
    AuditEntry,
    AuditFilter,
    AuditRecord,
    InvitationPreview,
    InvitationRecord,
    MemberRecord,
    MemberRuleError,
    Role,
    SessionContext,
    TokenKind,
)
from hermetic.web.auth.mail import MAIL_HELP, Mailer, MailMessage
from hermetic.web.auth.network import throttle_key
from hermetic.web.auth.passwords import Passwords
from hermetic.web.auth.provider import AuthProvider, LocalPasswordProvider
from hermetic.web.auth.throttle import RateLimiter, SignInThrottle, Throttled
from hermetic.web.auth.tokens import (
    DISPLAY_PREFIX,
    hash_token,
    new_api_token,
    new_token,
    same,
)
from hermetic.web.errors import RULE_CODES, ErrorCode, Refusal

_logger = logging.getLogger("hermetic.web")

IDLE_LIMIT = timedelta(hours=12)  # a session ends after this long unused
ABSOLUTE_LIMIT = timedelta(days=7)  # and after this long in any case
VERIFY_LINK = timedelta(hours=24)
RESET_LINK = timedelta(hours=1)
INVITE_LINK = timedelta(days=7)
RESEND_EVERY = 60.0  # seconds between links to one address
INVITES_PER_PERSON = (
    100,
    3600.0,
)  # invitation mails (invites and resends) one Admin sends per hour
ACCEPT_PER_SOURCE = (10, 600.0)  # invitation previews, and acceptances, per source per 10 minutes
# Per source per 10 minutes, for each of: register (setup-code tries), resend, reset.
PER_SOURCE = (10, 600.0)
CONFIRM_PER_SOURCE = (10, 600.0)  # password-reset confirmations per source per 10 minutes
TOKEN_CHANGES = (30, 3600.0)  # personal tokens one person creates per hour
AUDIT_PAGE = 1000  # events read at a time while an export streams
DEFAULT_AUDIT_RETENTION_DAYS = 400
HASHING_SLOTS = 4  # argon2 hashes or checks at once (each holds 64 MiB): more are answered 503

WRONG_CREDENTIALS = "wrong email or password"
SLOW_DOWN = "too many attempts: wait before trying again"
BUSY = "the server is busy checking passwords: try again in a moment"
LINK_SENT = "if that address can use it, a link was sent"
BAD_LINK = "this link is not valid, has expired or was already used: ask for a new one"
# One reply for an unknown, expired, revoked and used invitation, so a link says nothing more.
BAD_INVITATION = "this invitation is not valid, has expired or was already used: ask an admin"
REMOVED = "this account is no longer a member of the workspace: ask an admin"
WRONG_CURRENT = "the current password is wrong"
RULE_STATUS = {
    "not_found": 404,
    "forbidden": 403,
    "owner_protected": 403,
    "already_member": 409,
    "not_an_admin": 409,
    "limit": 409,
}


@dataclass(frozen=True)
class IngestActor:
    """Who a run was sent by: a person through a personal token, or the legacy shared token
    (both None)."""

    user_id: int | None
    token_id: int | None


def utcnow() -> datetime:
    return datetime.now(UTC)


def _slow(wait: float) -> Refusal:
    seconds = max(1, int(wait + 0.999))
    return Refusal(429, SLOW_DOWN, ErrorCode.throttled, {"Retry-After": str(seconds)})


class Accounts:
    """Accounts switched on: the store, how mail is sent, and the runtime state of the flows."""

    def __init__(
        self,
        store: AccountStore,
        *,
        mailer: Mailer | None = None,
        public_url: str | None = None,
        trusted_proxy: bool = False,
        proxy_hops: int = 1,
        setup_code: str | None = None,
        provider: AuthProvider | None = None,
        passwords: Passwords | None = None,
        hashing_slots: int = HASHING_SLOTS,
        clock: Callable[[], datetime] = utcnow,
        audit_retention_days: int = DEFAULT_AUDIT_RETENTION_DAYS,
    ) -> None:
        self.store = store
        self.audit_retention_days = audit_retention_days
        # Whether the server was started with HERMETIC_API_TOKEN (set by `create_app`); the
        # Owner's switch is about that token and means nothing without it.
        self.legacy_configured = False
        self.mailer = mailer
        self.public_url = public_url.rstrip("/") if public_url else None
        self.trusted_proxy = trusted_proxy
        self.proxy_hops = proxy_hops
        # Printed to the server log at startup: whoever can read it controls the server. It is
        # not HERMETIC_API_TOKEN, which CI jobs and developers who record runs also hold.
        self.setup_code = setup_code or secrets.token_urlsafe(16)
        self.passwords = passwords or Passwords()
        self.provider = provider or LocalPasswordProvider(store, self.passwords)
        self.clock = clock
        self.throttle = SignInThrottle(lambda: clock().timestamp())
        # Two tables, so addresses a source makes up cannot crowd out the per-source entries.
        self.limits = RateLimiter(lambda: clock().timestamp())  # per source
        self.addresses = RateLimiter(lambda: clock().timestamp())  # per address
        # Signed-in Admins' invitation keys, apart from the public routes' tables above, so
        # neither side can fill the other's table.
        self.invites = RateLimiter(lambda: clock().timestamp())
        self._workspace = False  # once true it stays true: accounts are never removed
        self._hashing_slots = hashing_slots
        self._hashing_now = 0

    @contextmanager
    def _hashing(self) -> Iterator[None]:
        """Hold one of the few places for an argon2 hash or check. Each costs 64 MiB and a worker
        thread, and several routes are open to anyone, so when they are all taken the request is
        refused at once (503, `Retry-After`) instead of queueing without bound. Nothing awaits
        between the check and the increment, so on the one event loop it cannot be overrun."""
        if self._hashing_now >= self._hashing_slots:
            raise Refusal(503, BUSY, ErrorCode.busy, {"Retry-After": "1"})
        self._hashing_now += 1
        try:
            yield
        finally:
            self._hashing_now -= 1

    # --- state ---

    async def has_workspace(self) -> bool:
        """Whether the install has accounts (is out of setup mode). Cached once true."""
        if not self._workspace:
            self._workspace = await run_in_threadpool(self.store.has_workspace)
        return self._workspace

    async def session(self, cookie: str | None) -> SessionContext | None:
        """Who a session cookie belongs to, or None (unknown, idle too long, or expired)."""
        if not cookie:
            return None
        return await run_in_threadpool(
            lambda: self.store.session(
                token_hash=hash_token(cookie), now=self.clock(), idle=IDLE_LIMIT
            )
        )

    # --- mail ---

    def need_mail(self) -> Mailer:
        """Every flow that issues a link is refused, the same for everyone, without a mailer."""
        if self.mailer is None or self.public_url is None:
            raise Refusal(503, MAIL_HELP, ErrorCode.no_mail)
        return self.mailer

    def _queue(self, background: BackgroundTasks, to: str, kind: TokenKind, token: str) -> None:
        """Send after the reply, so how long a request took does not say whether it sent mail."""
        mailer = self.need_mail()
        if kind == "verification":
            subject = "Confirm your email for Hermetic"
            lead = "Open this link to confirm your email address (valid for 24 hours, one use):"
            link = f"{self.public_url}/verify-email#token={token}"
        else:
            subject = "Reset your Hermetic password"
            lead = "Open this link to choose a new password (valid for 1 hour, one use):"
            link = f"{self.public_url}/reset-password#token={token}"
        body = f"{lead}\n\n{link}\n\nIf you did not ask for this, ignore this message.\n"
        self._send_later(background, mailer, MailMessage(to, subject, body))

    def _queue_invitation(
        self,
        background: BackgroundTasks,
        mailer: Mailer,
        record: InvitationRecord,
        token: str,
        workspace: str,
    ) -> None:
        link = f"{self.public_url}/accept-invitation#token={token}"
        body = (
            f"You were invited to join the workspace {workspace} on Hermetic as "
            f"{record.role.value}.\n\nOpen this link to choose your name and password "
            f"(valid for 7 days, one use):\n\n{link}\n\n"
            "If you did not expect this, ignore this message.\n"
        )
        message = MailMessage(record.email, "You are invited to Hermetic", body)
        self._send_later(background, mailer, message)

    @staticmethod
    def _send_later(background: BackgroundTasks, mailer: Mailer, message: MailMessage) -> None:
        async def deliver() -> None:
            try:
                await run_in_threadpool(mailer.send, message)
            except Exception as exc:  # the reply is the same whatever happened: log the kind only
                _logger.error("could not send a mail (%s)", type(exc).__name__)

        background.add_task(deliver)

    def _limit(self, key: object, limit: int, window: float, *, table: RateLimiter) -> None:
        wait = table.hit(key, limit, window)
        if wait > 0:
            raise _slow(wait)

    def _limit_source(self, kind: str, source_ip: str | None, limit: tuple[int, float]) -> None:
        """Count a request against its source (`throttle_key`: a /56 is one source)."""
        self._limit((kind, throttle_key(source_ip)), *limit, table=self.limits)

    # --- flows ---

    async def register(
        self,
        *,
        email: str,
        password: str,
        workspace: str,
        setup_code: str,
        source_ip: str | None,
        background: BackgroundTasks,
    ) -> None:
        self.need_mail()
        self._limit_source("register", source_ip, PER_SOURCE)  # also bounds guesses at the code
        if await self.has_workspace():
            raise Refusal(
                403,
                "registration is closed: people join by invitation",
                ErrorCode.registration_closed,
            )
        if not same(self.setup_code, setup_code):
            raise Refusal(
                403,
                "the setup code is wrong: it is printed in the server log",
                ErrorCode.setup_code,
            )
        token = new_token()
        now = self.clock()
        with self._hashing():
            password_hash = await run_in_threadpool(self.passwords.hash, password)
        started = await run_in_threadpool(
            lambda: self.store.start_registration(
                email=email,
                password_hash=password_hash,
                workspace=workspace,
                token_hash=hash_token(token),
                now=now,
                expires_at=now + VERIFY_LINK,
                source_ip=source_ip,
            )
        )
        if not started:  # another registration finished first
            raise Refusal(
                403,
                "registration is closed: people join by invitation",
                ErrorCode.registration_closed,
            )
        self._queue(background, email, "verification", token)

    async def verify_email(self, token: str, source_ip: str | None) -> None:
        user = await run_in_threadpool(
            lambda: self.store.verify_email(
                token_hash=hash_token(token), now=self.clock(), source_ip=source_ip
            )
        )
        if user is None:
            raise Refusal(400, BAD_LINK, ErrorCode.bad_link)
        self._workspace = True

    async def resend_verification(
        self, email: str, source_ip: str | None, background: BackgroundTasks
    ) -> None:
        await self._issue(email, source_ip, background, "verification")

    async def request_reset(
        self, email: str, source_ip: str | None, background: BackgroundTasks
    ) -> None:
        await self._issue(email, source_ip, background, "reset")

    async def _issue(
        self, email: str, source_ip: str | None, background: BackgroundTasks, kind: TokenKind
    ) -> None:
        """Send a verification or reset link to a known address that needs one; do nothing,
        and answer identically, for any other."""
        self.need_mail()
        # The source first: a refused source adds no address entry, and a source can add at most
        # PER_SOURCE of them per kind per window (up to 20 for resend plus reset), so it cannot
        # fill the address table by itself.
        self._limit_source(kind, source_ip, PER_SOURCE)
        self._limit((kind, email), 1, RESEND_EVERY, table=self.addresses)
        user = await run_in_threadpool(self.store.user_by_email, email)
        if user is None:
            return
        # A verified account has nothing to verify; an unverified one has no password to reset.
        needs_it = user.verified_at is None if kind == "verification" else user.verified_at
        if not needs_it:
            return
        token = new_token()
        now = self.clock()
        ttl = VERIFY_LINK if kind == "verification" else RESET_LINK
        await run_in_threadpool(
            lambda: self.store.issue_token(
                user_id=user.id,
                kind=kind,
                token_hash=hash_token(token),
                now=now,
                expires_at=now + ttl,
                source_ip=source_ip,
            )
        )
        self._queue(background, email, kind, token)

    async def confirm_reset(self, token: str, password: str, source_ip: str | None) -> None:
        self._limit_source("confirm", source_ip, CONFIRM_PER_SOURCE)
        token_hash = hash_token(token)
        # A made-up token costs a lookup, not an argon2 hash.
        if not await run_in_threadpool(
            lambda: self.store.reset_token_valid(token_hash=token_hash, now=self.clock())
        ):
            raise Refusal(400, BAD_LINK, ErrorCode.bad_link)
        with self._hashing():
            password_hash = await run_in_threadpool(self.passwords.hash, password)
        done = await run_in_threadpool(
            lambda: self.store.reset_password(
                token_hash=token_hash,
                password_hash=password_hash,
                now=self.clock(),
                source_ip=source_ip,
            )
        )
        if not done:
            raise Refusal(400, BAD_LINK, ErrorCode.bad_link)

    async def sign_in(
        self, *, email: str, password: str, source_ip: str | None, old_cookie: str | None
    ) -> tuple[str, SessionContext]:
        """Check the credentials and open a new session (the id of any session the request came
        with is ended). Returns the cookie value and who it belongs to."""
        source = throttle_key(source_ip)
        wait = self.throttle.wait(email, source)
        if wait > 0:
            raise _slow(wait)
        # Counted before the slow check and taken back if it passes, so concurrent guesses
        # cannot all see an unpaused account before the first failure is recorded.
        with self._hashing():
            paused = self.throttle.attempt(email, source)
            user = await self.provider.authenticate({"email": email, "password": password})
        if user is None:
            await self._paused(email, paused, source_ip)
            raise Refusal(401, WRONG_CREDENTIALS, ErrorCode.wrong_credentials)
        self.throttle.succeeded(email, source)
        if user.verified_at is None:
            raise Refusal(
                403,
                "verify your email first: open the link we sent, or ask for a new one",
                ErrorCode.unverified,
            )
        if not await run_in_threadpool(self.store.is_member, user.id):
            raise Refusal(
                403, REMOVED, ErrorCode.removed
            )  # removed from the workspace: no session to open
        cookie = new_token()
        now = self.clock()
        await run_in_threadpool(
            lambda: self.store.open_session(
                user_id=user.id,
                token_hash=hash_token(cookie),
                now=now,
                expires_at=now + ABSOLUTE_LIMIT,
                source_ip=source_ip,
                replaces=hash_token(old_cookie) if old_cookie else None,
            )
        )
        context = await self.session(cookie)
        assert context is not None  # the session was just opened
        return cookie, context

    async def _paused(self, account: str, paused: Throttled | None, source_ip: str | None) -> None:
        """When a failed attempt started a pause, write one audit event: the source IP, and the
        user id only if the address has an account (never the address itself)."""
        if paused is None:
            return
        user = await run_in_threadpool(self.store.user_by_email, account)
        await run_in_threadpool(
            self.store.record,
            AuditEntry(
                "auth.sign_in_throttled",
                actor_user_id=user.id if user else None,
                detail={"limit": paused},
                source_ip=source_ip,
            ),
            self.clock(),
        )

    async def sign_out(self, cookie: str | None, source_ip: str | None) -> None:
        if cookie:
            await run_in_threadpool(
                lambda: self.store.close_session(
                    token_hash=hash_token(cookie), now=self.clock(), source_ip=source_ip
                )
            )

    async def _confirm_password(
        self, context: SessionContext, password: str, source_ip: str | None
    ) -> None:
        """Check the signed-in person's own password for a sensitive action. A wrong one is
        counted like a failed sign-in (the same throttle, pause and audit event), so a stolen
        session cannot be used to guess it."""
        account = context.user.email
        source = throttle_key(source_ip)
        wait = self.throttle.wait(account, source)
        if wait > 0:
            raise _slow(wait)
        with self._hashing():
            paused = self.throttle.attempt(account, source)  # counted first, as in sign-in
            right = await run_in_threadpool(
                self.passwords.verify, context.user.password_hash, password
            )
        if not right:
            await self._paused(account, paused, source_ip)
            raise Refusal(403, WRONG_CURRENT, ErrorCode.wrong_password)
        self.throttle.succeeded(account, source)

    async def change_password(
        self, context: SessionContext, current: str, new: str, source_ip: str | None
    ) -> None:
        """Set a new password and end every other session. A wrong current password is counted
        like a failed sign-in, so a stolen session cannot be used to guess it."""
        await self._confirm_password(context, current, source_ip)
        with self._hashing():
            password_hash = await run_in_threadpool(self.passwords.hash, new)
        await run_in_threadpool(
            lambda: self.store.change_password(
                user_id=context.user.id,
                password_hash=password_hash,
                keep_token_hash=context.token_hash,
                now=self.clock(),
                source_ip=source_ip,
            )
        )

    # --- members and invitations ---

    @staticmethod
    async def _rules[T](call: Callable[[], T]) -> T:
        """Run a store call that can refuse for a rule of the roles, as the HTTP answer."""
        try:
            return await run_in_threadpool(call)
        except MemberRuleError as exc:
            raise Refusal(RULE_STATUS[exc.rule], str(exc), RULE_CODES[exc.rule]) from None

    async def members(
        self, context: SessionContext
    ) -> tuple[Sequence[MemberRecord], Sequence[InvitationRecord]]:
        return await run_in_threadpool(lambda: self.store.list_members(org_id=context.org_id))

    async def invite(
        self,
        context: SessionContext,
        emails: Sequence[str],
        role: Role,
        source_ip: str | None,
        background: BackgroundTasks,
    ) -> Sequence[InvitationRecord]:
        """Invite each address (once) and mail it a link valid 7 days. All or none: an address
        that is already a member refuses the request before anything is sent."""
        mailer = self.need_mail()
        tokens = {email: new_token() for email in dict.fromkeys(emails)}
        for _ in tokens:  # a mail each: one person cannot make the server a mail cannon
            self._limit(("invite", context.user.id), *INVITES_PER_PERSON, table=self.invites)
        now = self.clock()
        records = await self._rules(
            lambda: self.store.invite(
                org_id=context.org_id,
                actor_user_id=context.user.id,
                token_hashes={email: hash_token(token) for email, token in tokens.items()},
                role=role,
                now=now,
                expires_at=now + INVITE_LINK,
                source_ip=source_ip,
            )
        )
        for record in records:
            token = tokens[record.email]
            self._queue_invitation(background, mailer, record, token, context.org_name)
        return records

    async def resend_invitation(
        self,
        context: SessionContext,
        invitation_id: int,
        source_ip: str | None,
        background: BackgroundTasks,
    ) -> InvitationRecord:
        """A new link (valid 7 days) replaces the earlier one, which stops working."""
        mailer = self.need_mail()
        # The person's cap first (a resend is a mail too), then the one-a-minute key: a made-up
        # id adds a key only after the person has passed their own limit.
        self._limit(("invite", context.user.id), *INVITES_PER_PERSON, table=self.invites)
        self._limit(("resend-invitation", invitation_id), 1, RESEND_EVERY, table=self.invites)
        token = new_token()
        now = self.clock()
        record = await self._rules(
            lambda: self.store.resend_invitation(
                org_id=context.org_id,
                actor_user_id=context.user.id,
                invitation_id=invitation_id,
                token_hash=hash_token(token),
                now=now,
                expires_at=now + INVITE_LINK,
                source_ip=source_ip,
            )
        )
        self._queue_invitation(background, mailer, record, token, context.org_name)
        return record

    async def revoke_invitation(
        self, context: SessionContext, invitation_id: int, source_ip: str | None
    ) -> None:
        await self._rules(
            lambda: self.store.revoke_invitation(
                org_id=context.org_id,
                actor_user_id=context.user.id,
                invitation_id=invitation_id,
                now=self.clock(),
                source_ip=source_ip,
            )
        )

    async def preview_invitation(self, token: str, source_ip: str | None) -> InvitationPreview:
        """What the invitation page shows. Unknown, expired, revoked and used links get one
        reply."""
        self._limit_source("preview", source_ip, ACCEPT_PER_SOURCE)
        preview = await run_in_threadpool(
            lambda: self.store.invitation_preview(token_hash=hash_token(token), now=self.clock())
        )
        if preview is None:
            raise Refusal(400, BAD_INVITATION, ErrorCode.bad_link)
        return preview

    async def accept_invitation(
        self, token: str, name: str, password: str, source_ip: str | None
    ) -> tuple[str, SessionContext]:
        """Join the workspace: create the account with the invited role (the invitation counts
        as verifying the address) and sign the person in. Returns the session cookie and who it
        belongs to. A link that is not usable costs a lookup, not an argon2 hash."""
        self._limit_source("accept", source_ip, ACCEPT_PER_SOURCE)
        token_hash = hash_token(token)
        usable = await run_in_threadpool(
            lambda: self.store.invitation_preview(token_hash=token_hash, now=self.clock())
        )
        if usable is None:
            raise Refusal(400, BAD_INVITATION, ErrorCode.bad_link)
        with self._hashing():
            password_hash = await run_in_threadpool(self.passwords.hash, password)
        cookie = new_token()
        now = self.clock()
        user = await run_in_threadpool(
            lambda: self.store.accept_invitation(
                token_hash=token_hash,
                name=name,
                password_hash=password_hash,
                session_token_hash=hash_token(cookie),
                now=now,
                session_expires_at=now + ABSOLUTE_LIMIT,
                source_ip=source_ip,
            )
        )
        if user is None:  # used or revoked between the lookup and now
            raise Refusal(400, BAD_INVITATION, ErrorCode.bad_link)
        context = await self.session(cookie)
        assert context is not None  # the session was just opened
        return cookie, context

    async def change_role(
        self, context: SessionContext, user_id: int, role: Role, source_ip: str | None
    ) -> MemberRecord:
        """Takes effect on the person's next request: sessions are looked up every time."""
        return await self._rules(
            lambda: self.store.change_role(
                org_id=context.org_id,
                actor_user_id=context.user.id,
                user_id=user_id,
                role=role,
                now=self.clock(),
                source_ip=source_ip,
            )
        )

    async def remove_member(
        self, context: SessionContext, user_id: int, source_ip: str | None
    ) -> None:
        await self._rules(
            lambda: self.store.remove_member(
                org_id=context.org_id,
                actor_user_id=context.user.id,
                user_id=user_id,
                now=self.clock(),
                source_ip=source_ip,
            )
        )

    async def leave(self, context: SessionContext, password: str, source_ip: str | None) -> None:
        """The person's own password first (a wrong one is a failed sign-in), then the same
        removal an Admin would do, with the person as the actor. The store refuses the Owner."""
        await self._confirm_password(context, password, source_ip)
        await self._rules(
            lambda: self.store.leave(
                org_id=context.org_id,
                user_id=context.user.id,
                now=self.clock(),
                source_ip=source_ip,
            )
        )

    async def transfer_ownership(
        self, context: SessionContext, user_id: int, password: str, source_ip: str | None
    ) -> None:
        """The Owner's own password first (a wrong one is a failed sign-in), then the swap. The
        route needs the Owner role and the store checks it again inside the transaction."""
        await self._confirm_password(context, password, source_ip)
        await self._rules(
            lambda: self.store.transfer_ownership(
                org_id=context.org_id,
                actor_user_id=context.user.id,
                user_id=user_id,
                now=self.clock(),
                source_ip=source_ip,
            )
        )

    # --- personal API tokens ---

    async def create_token(
        self, context: SessionContext, name: str, source_ip: str | None
    ) -> tuple[ApiTokenRecord, str]:
        """A new token for the person. The secret is returned here and nowhere else: only its
        hash is kept."""
        self._limit(("token", context.user.id), *TOKEN_CHANGES, table=self.invites)
        secret = new_api_token()
        record = await self._rules(
            lambda: self.store.create_token(
                org_id=context.org_id,
                actor_user_id=context.user.id,
                name=name,
                token_hash=hash_token(secret),
                prefix=secret[:DISPLAY_PREFIX],
                now=self.clock(),
                source_ip=source_ip,
            )
        )
        return record, secret

    async def tokens(self, context: SessionContext, everyone: bool) -> Sequence[ApiTokenRecord]:
        """The person's open tokens; an Admin or the Owner may ask for everyone's."""
        if everyone and not context.role.at_least(Role.admin):
            raise Refusal(
                403, "only an Admin or the Owner can list everyone's tokens", ErrorCode.forbidden
            )
        owner = None if everyone else context.user.id
        return await run_in_threadpool(
            lambda: self.store.list_tokens(org_id=context.org_id, user_id=owner)
        )

    async def revoke_token(
        self, context: SessionContext, token_id: int, source_ip: str | None
    ) -> None:
        # Not rate limited: revoking is the emergency action, and it is audited.
        await self._rules(
            lambda: self.store.revoke_token(
                org_id=context.org_id,
                actor_user_id=context.user.id,
                token_id=token_id,
                now=self.clock(),
                source_ip=source_ip,
            )
        )

    async def authenticate_ingest(self, presented: str, legacy: str | None) -> IngestActor | None:
        """Who a bearer value is for the ingest route, or None (the same for an unknown, a
        revoked and a wrong one). A personal token is looked up by the hash of its value and its
        owner's role is read now; the shared token is compared in constant time and counts only
        while the Owner has not turned it off. Every step runs whatever the earlier ones found,
        so an unknown token costs what a known one does."""
        found = await run_in_threadpool(
            lambda: self.store.authenticate_token(
                token_hash=hash_token(presented), now=self.clock()
            )
        )
        allowed = await run_in_threadpool(self.store.legacy_token_enabled)
        # An unset (or empty) shared token matches nothing, not even a request with no bearer value.
        shared = bool(legacy and presented) and same(legacy or "", presented)
        if found is not None:
            return IngestActor(found.user_id, found.token_id)
        if shared and allowed:
            return IngestActor(None, None)
        return None

    async def legacy_token(self) -> bool:
        """Whether the shared token may record runs (the Owner's switch)."""
        return await run_in_threadpool(self.store.legacy_token_enabled)

    async def set_legacy_token(
        self, context: SessionContext, enabled: bool, source_ip: str | None
    ) -> bool:
        return await self._rules(
            lambda: self.store.set_legacy_token(
                org_id=context.org_id,
                actor_user_id=context.user.id,
                enabled=enabled,
                now=self.clock(),
                source_ip=source_ip,
            )
        )

    # --- the audit trail ---

    async def audit(
        self, filter: AuditFilter, before_id: int | None, limit: int
    ) -> Sequence[AuditRecord]:
        return await run_in_threadpool(
            lambda: self.store.list_audit(filter=filter, before_id=before_id, limit=limit)
        )

    async def begin_export(
        self,
        context: SessionContext,
        filter: AuditFilter,
        file_format: str,
        source_ip: str | None,
    ) -> int:
        """Write the `audit.exported` event, before any row leaves, and say which events the
        export covers: those up to the newest one that exists now, so the export does not hold
        its own event and cannot grow while it streams."""
        newest = await run_in_threadpool(self.store.newest_audit_id)
        asked = {
            "person": filter.person,
            "action": filter.action,
            "since": filter.since.isoformat() if filter.since else None,
            "until": filter.until.isoformat() if filter.until else None,
        }
        entry = AuditEntry(
            "audit.exported",
            actor_user_id=context.user.id,
            org_id=context.org_id,
            detail={"format": file_format, **{k: v for k, v in asked.items() if v is not None}},
            source_ip=source_ip,
        )
        await run_in_threadpool(lambda: self.store.record(entry, self.clock()))
        return newest

    async def export_rows(self, filter: AuditFilter, newest: int) -> AsyncIterator[AuditRecord]:
        """The events up to id `newest` that match, newest first, a page at a time."""
        before = newest + 1
        while True:
            page = await run_in_threadpool(
                partial(self.store.list_audit, filter=filter, before_id=before, limit=AUDIT_PAGE)
            )
            for record in page:
                yield record
            if len(page) < AUDIT_PAGE:
                return
            before = page[-1].id

    async def purge_audit(self) -> int:
        """Remove the events older than the retention (the only thing that ever does)."""
        now = self.clock()
        cutoff = now - timedelta(days=self.audit_retention_days)
        return await run_in_threadpool(lambda: self.store.purge_audit(older_than=cutoff, now=now))
