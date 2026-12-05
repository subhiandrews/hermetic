"""The account flows: registration, verification, sign-in and out, reset, password change.

`Accounts` is what `create_app` is given to turn accounts on. It holds the account store, the
mailer and the settings, and every flow lives here so the routes stay thin. Replies never say
whether an address has an account: resend, reset and sign-in answer the same for both.
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from fastapi import BackgroundTasks, HTTPException
from starlette.concurrency import run_in_threadpool

from hermetic.history.accounts import AccountStore, AuditEntry, SessionContext, TokenKind
from hermetic.web.auth.mail import MAIL_HELP, Mailer, MailMessage
from hermetic.web.auth.network import throttle_key
from hermetic.web.auth.passwords import Passwords
from hermetic.web.auth.provider import AuthProvider, LocalPasswordProvider
from hermetic.web.auth.throttle import RateLimiter, SignInThrottle, Throttled
from hermetic.web.auth.tokens import hash_token, new_token, same

_logger = logging.getLogger("hermetic.web")

IDLE_LIMIT = timedelta(hours=12)  # a session ends after this long unused
ABSOLUTE_LIMIT = timedelta(days=7)  # and after this long in any case
VERIFY_LINK = timedelta(hours=24)
RESET_LINK = timedelta(hours=1)
RESEND_EVERY = 60.0  # seconds between links to one address
# Per source per 10 minutes, for each of: register (setup-code tries), resend, reset.
PER_SOURCE = (10, 600.0)
CONFIRM_PER_SOURCE = (10, 600.0)  # password-reset confirmations per source per 10 minutes
HASHING_SLOTS = 4  # argon2 hashes or checks at once (each holds 64 MiB): more are answered 503

WRONG_CREDENTIALS = "wrong email or password"
SLOW_DOWN = "too many attempts: wait before trying again"
BUSY = "the server is busy checking passwords: try again in a moment"
LINK_SENT = "if that address can use it, a link was sent"
BAD_LINK = "this link is not valid, has expired or was already used: ask for a new one"


def utcnow() -> datetime:
    return datetime.now(UTC)


def _slow(wait: float) -> HTTPException:
    seconds = max(1, int(wait + 0.999))
    return HTTPException(429, SLOW_DOWN, headers={"Retry-After": str(seconds)})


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
    ) -> None:
        self.store = store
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
            raise HTTPException(503, BUSY, headers={"Retry-After": "1"})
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
            raise HTTPException(503, MAIL_HELP)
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

        async def deliver() -> None:
            try:
                await run_in_threadpool(mailer.send, MailMessage(to, subject, body))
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
            raise HTTPException(403, "registration is closed: people join by invitation")
        if not same(self.setup_code, setup_code):
            raise HTTPException(403, "the setup code is wrong: it is printed in the server log")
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
            raise HTTPException(403, "registration is closed: people join by invitation")
        self._queue(background, email, "verification", token)

    async def verify_email(self, token: str, source_ip: str | None) -> None:
        user = await run_in_threadpool(
            lambda: self.store.verify_email(
                token_hash=hash_token(token), now=self.clock(), source_ip=source_ip
            )
        )
        if user is None:
            raise HTTPException(400, BAD_LINK)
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
            raise HTTPException(400, BAD_LINK)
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
            raise HTTPException(400, BAD_LINK)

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
            raise HTTPException(401, WRONG_CREDENTIALS)
        self.throttle.succeeded(email, source)
        if user.verified_at is None:
            raise HTTPException(
                403, "verify your email first: open the link we sent, or ask for a new one"
            )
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

    async def change_password(
        self, context: SessionContext, current: str, new: str, source_ip: str | None
    ) -> None:
        """Set a new password and end every other session. A wrong current password is counted
        like a failed sign-in, so a stolen session cannot be used to guess it."""
        account = context.user.email
        source = throttle_key(source_ip)
        wait = self.throttle.wait(account, source)
        if wait > 0:
            raise _slow(wait)
        with self._hashing():
            paused = self.throttle.attempt(account, source)  # counted first, as in sign-in
            right = await run_in_threadpool(
                self.passwords.verify, context.user.password_hash, current
            )
        if not right:
            await self._paused(account, paused, source_ip)
            raise HTTPException(403, "the current password is wrong")
        self.throttle.succeeded(account, source)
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
