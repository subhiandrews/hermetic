"""SQL AccountStore: the accounts tables of migration 0005, on any database SqlRunStore reads.

Like the run store it never creates tables (`hermetic db upgrade` does) and a failure never quotes
the statement, its parameters or the URL.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any, cast

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from hermetic.history.accounts import (
    MAX_TOKENS,
    AccountError,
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
    TokenAuth,
    TokenKind,
    UserRecord,
    same_token_hash,
)
from hermetic.history.sql_models import (
    ApiTokenRow,
    AuditRow,
    EmailTokenRow,
    InvitationRow,
    MembershipRow,
    OrgRow,
    RunRow,
    ServiceRow,
    SessionRow,
    UserRow,
)
from hermetic.history.sql_store import make_engine

TOUCH_EVERY = timedelta(seconds=60)  # a session's last-seen time is written at most this often
_HINT = "is the database initialised? run `hermetic db upgrade`"
OWNER_PROTECTED = "the Owner cannot be changed or removed: transfer ownership first"
SELF_REMOVAL = "you cannot remove yourself: ask another Admin or the Owner"
OWNER_CANNOT_LEAVE = "the Owner cannot leave the workspace: transfer ownership first"
GRANT_OWNER = "Owner is granted only by transferring ownership"
NOT_ADMIN = "only an Admin or the Owner can do this"
NOT_DEVELOPER = "only a Developer, an Admin or the Owner can do this"
NOT_OWNER = "only the Owner can do this"
TOO_MANY_TOKENS = f"a person may hold {MAX_TOKENS} open tokens: revoke one first"


@contextmanager
def _accounts(action: str) -> Iterator[None]:
    try:
        yield
    except SQLAlchemyError as exc:
        raise AccountError(f"cannot {action} ({type(exc).__name__}): {_HINT}") from None


def _user(row: UserRow) -> UserRecord:
    return UserRecord(
        id=row.id,
        email=row.email,
        name=row.name,
        password_hash=row.password_hash,
        verified_at=row.verified_at,
    )


def _audit(session: Session, entry: AuditEntry, now: datetime) -> None:
    session.add(
        AuditRow(
            org_id=entry.org_id,
            actor_user_id=entry.actor_user_id,
            action=entry.action,
            target=entry.target,
            detail=entry.detail,
            source_ip=entry.source_ip,
            created_at=now,
        )
    )


def _first_org(session: Session) -> int | None:
    return session.scalar(select(OrgRow.id).order_by(OrgRow.id).limit(1))


def _claim(
    session: Session, token_hash: str, kind: TokenKind, now: datetime
) -> EmailTokenRow | None:
    """Mark a token used if it exists, is of `kind`, is unused and not expired; the single
    UPDATE is what makes a link single use even under concurrent requests."""
    claimed = session.execute(
        update(EmailTokenRow)
        .where(
            EmailTokenRow.token_hash == token_hash,
            EmailTokenRow.kind == kind,
            EmailTokenRow.used_at.is_(None),
            EmailTokenRow.expires_at > now,
        )
        .values(used_at=now)
    )
    if claimed.rowcount == 0:  # type: ignore[attr-defined]
        return None
    row = session.scalars(select(EmailTokenRow).where(EmailTokenRow.token_hash == token_hash)).one()
    assert same_token_hash(row.token_hash, token_hash)
    return row


def _void_resets(session: Session, user_id: int, now: datetime) -> None:
    """Mark every unused reset link of the user used, so none outlives a password change."""
    session.execute(
        update(EmailTokenRow)
        .where(
            EmailTokenRow.user_id == user_id,
            EmailTokenRow.kind == "reset",
            EmailTokenRow.used_at.is_(None),
        )
        .values(used_at=now)
    )


def _member(membership: MembershipRow, user: UserRow) -> MemberRecord:
    return MemberRecord(
        user_id=user.id,
        email=user.email,
        name=user.name,
        role=Role(membership.role),
        joined_at=membership.created_at,
        last_active_at=membership.last_active_at,
    )


def _invitation(row: InvitationRow) -> InvitationRecord:
    return InvitationRecord(
        id=row.id,
        email=row.email,
        role=Role(row.role),
        invited_by=row.invited_by,
        created_at=row.created_at,
        expires_at=row.expires_at,
    )


def _lock(session: Session, org_id: int, user_ids: set[int]) -> dict[int, MembershipRow]:
    """The memberships of these people in the workspace, locked for the rest of the transaction
    (in id order, so two changes cannot wait on each other): the rules below are checked against
    what is current, not what the request read earlier."""
    rows = session.scalars(
        select(MembershipRow)
        .where(MembershipRow.org_id == org_id, MembershipRow.user_id.in_(user_ids))
        .order_by(MembershipRow.id)
        .with_for_update()
    ).all()
    return {row.user_id: row for row in rows}


def _admin(members: dict[int, MembershipRow], actor_user_id: int) -> MembershipRow:
    """The actor's membership, which must still be an Admin's or the Owner's."""
    row = members.get(actor_user_id)
    if row is None or not Role(row.role).at_least(Role.admin):
        raise MemberRuleError("forbidden", NOT_ADMIN)
    return row


def _revoke_issued(
    session: Session,
    org_id: int,
    inviter_id: int,
    actor_user_id: int,
    now: datetime,
    source_ip: str | None,
) -> None:
    """End the open invitations a person issued when they stop being an Admin (removed or
    demoted): a link they sent would otherwise grant a role they can no longer grant."""
    for row in session.scalars(
        select(InvitationRow)
        .where(
            InvitationRow.org_id == org_id,
            InvitationRow.invited_by == inviter_id,
            InvitationRow.accepted_at.is_(None),
            InvitationRow.revoked_at.is_(None),
        )
        .order_by(InvitationRow.id)
        .with_for_update()
    ):
        row.revoked_at = now
        _audit(
            session,
            AuditEntry(
                "invite.revoked",
                actor_user_id=actor_user_id,
                org_id=org_id,
                target=f"invitation:{row.id}",
                detail={"email": row.email, "role": row.role},
                source_ip=source_ip,
            ),
            now,
        )


def _end_membership(
    session: Session,
    org_id: int,
    target: MembershipRow,
    actor_user_id: int,
    now: datetime,
    source_ip: str | None,
    action: str,
    token_reason: str,
) -> None:
    """Take a person out of the workspace, whether an Admin removed them or they left: end their
    sessions, revoke what they issued and their tokens, delete the membership and write the
    event. The person, their audit events and the runs they recorded stay; their access goes."""
    user_id = target.user_id
    session.execute(delete(SessionRow).where(SessionRow.user_id == user_id))
    _revoke_issued(session, org_id, user_id, actor_user_id, now, source_ip)
    _revoke_tokens_of(session, org_id, user_id, actor_user_id, now, source_ip, token_reason)
    session.delete(target)
    _audit(
        session,
        AuditEntry(
            action,
            actor_user_id=actor_user_id,
            org_id=org_id,
            target=f"user:{user_id}",
            detail={"role": target.role},
            source_ip=source_ip,
        ),
        now,
    )


def _open_invitation(session: Session, org_id: int, invitation_id: int) -> InvitationRow:
    row = session.scalars(
        select(InvitationRow)
        .where(
            InvitationRow.id == invitation_id,
            InvitationRow.org_id == org_id,
            InvitationRow.accepted_at.is_(None),
            InvitationRow.revoked_at.is_(None),
        )
        .with_for_update()
    ).one_or_none()
    if row is None:
        raise MemberRuleError("not_found", "there is no open invitation with that id")
    return row


def _token(row: ApiTokenRow, email: str) -> ApiTokenRecord:
    return ApiTokenRecord(
        id=row.id,
        user_id=row.user_id,
        owner_email=email,
        name=row.name,
        prefix=row.prefix,
        created_at=row.created_at,
        last_used_at=row.last_used_at,
    )


def _revoke_tokens_of(
    session: Session,
    org_id: int,
    owner_id: int,
    actor_user_id: int,
    now: datetime,
    source_ip: str | None,
    reason: str,
) -> None:
    """End a person's open tokens when they are removed or demoted below Developer: were they
    invited again or promoted later, tokens from before must not wake up with the new role."""
    for row in session.scalars(
        select(ApiTokenRow)
        .where(
            ApiTokenRow.org_id == org_id,
            ApiTokenRow.user_id == owner_id,
            ApiTokenRow.revoked_at.is_(None),
        )
        .order_by(ApiTokenRow.id)
        .with_for_update()
    ):
        row.revoked_at = now
        _audit(
            session,
            AuditEntry(
                "token.revoked",
                actor_user_id=actor_user_id,
                org_id=org_id,
                target=f"token:{row.id}",
                detail={"name": row.name, "owner": owner_id, "reason": reason},
                source_ip=source_ip,
            ),
            now,
        )


class _WorkspaceTaken(Exception):
    """Another verification created the one workspace first."""


class _EmailTaken(Exception):
    """Another registration of the same address was written first."""


def _unverified(session: Session) -> list[int]:
    return list(session.scalars(select(UserRow.id).where(UserRow.verified_at.is_(None))))


class SqlAccountStore:
    def __init__(self, location: str) -> None:
        self._engine = make_engine(location)

    def has_workspace(self) -> bool:
        with _accounts("read the workspace"), Session(self._engine) as session:
            return _first_org(session) is not None

    def user_by_email(self, email: str) -> UserRecord | None:
        with _accounts("read the account"), Session(self._engine) as session:
            row = session.scalars(select(UserRow).where(UserRow.email == email)).one_or_none()
            return None if row is None else _user(row)

    def start_registration(
        self,
        *,
        email: str,
        password_hash: str,
        workspace: str,
        token_hash: str,
        now: datetime,
        expires_at: datetime,
        source_ip: str | None,
    ) -> bool:
        """Record an unverified registration, replacing earlier unverified ones; False when the
        workspace exists (or appeared meanwhile). Two registrations of one address at once (a
        double click) race on `users.email`: the loser tries once more, so the last one stands."""
        for _ in range(2):
            try:
                return self._start_registration(
                    email, password_hash, workspace, token_hash, now, expires_at, source_ip
                )
            except _WorkspaceTaken:
                return False
            except _EmailTaken:
                continue
        return False

    def _start_registration(
        self,
        email: str,
        password_hash: str,
        workspace: str,
        token_hash: str,
        now: datetime,
        expires_at: datetime,
        source_ip: str | None,
    ) -> bool:
        with _accounts("register"), Session(self._engine) as session, session.begin():
            if _first_org(session) is not None:
                return False
            # With no workspace every user is an unverified registration: only the latest
            # stands. Only unverified ones: a user a verification just made the Owner stays.
            earlier = _unverified(session)
            session.execute(delete(EmailTokenRow).where(EmailTokenRow.user_id.in_(earlier)))
            session.execute(delete(UserRow).where(UserRow.id.in_(earlier)))
            user = UserRow(email=email, password_hash=password_hash, created_at=now)
            session.add(user)
            try:
                session.flush()
            except IntegrityError:  # `users.email`: a concurrent registration of this address
                raise _EmailTaken from None
            session.add(
                EmailTokenRow(
                    user_id=user.id,
                    kind="verification",
                    token_hash=token_hash,
                    data={"workspace": workspace},
                    created_at=now,
                    expires_at=expires_at,
                )
            )
            _audit(
                session,
                AuditEntry(
                    "account.registration_started",
                    actor_user_id=user.id,
                    target=f"user:{user.id}",
                    source_ip=source_ip,
                ),
                now,
            )
            if _first_org(session) is not None:  # a verification committed meanwhile: its link
                raise _WorkspaceTaken  # could never be used, so write nothing
            return True

    def issue_token(
        self,
        *,
        user_id: int,
        kind: TokenKind,
        token_hash: str,
        now: datetime,
        expires_at: datetime,
        source_ip: str | None,
    ) -> None:
        with _accounts("issue a link"), Session(self._engine) as session, session.begin():
            of_kind = EmailTokenRow.user_id == user_id, EmailTokenRow.kind == kind
            data = session.scalar(
                select(EmailTokenRow.data)
                .where(*of_kind)
                .order_by(EmailTokenRow.id.desc())
                .limit(1)
            )
            session.execute(
                update(EmailTokenRow)
                .where(*of_kind, EmailTokenRow.used_at.is_(None))
                .values(used_at=now)
            )
            session.add(
                EmailTokenRow(
                    user_id=user_id,
                    kind=kind,
                    token_hash=token_hash,
                    data=data,
                    created_at=now,
                    expires_at=expires_at,
                )
            )
            action = "verification.resent" if kind == "verification" else "password.reset_requested"
            _audit(
                session,
                AuditEntry(
                    action, actor_user_id=user_id, target=f"user:{user_id}", source_ip=source_ip
                ),
                now,
            )

    def verify_email(
        self, *, token_hash: str, now: datetime, source_ip: str | None
    ) -> UserRecord | None:
        try:
            return self._verify_email(token_hash, now, source_ip)
        except _WorkspaceTaken:  # lost a race: nothing was written, the link stays unused
            return None

    def _verify_email(
        self, token_hash: str, now: datetime, source_ip: str | None
    ) -> UserRecord | None:
        with _accounts("verify the email"), Session(self._engine) as session, session.begin():
            if _first_org(session) is not None:  # the workspace exists: nobody else may create one
                return None
            row = _claim(session, token_hash, "verification", now)
            if row is None:
                return None
            user = session.get_one(UserRow, row.user_id)
            user.verified_at = now
            data = cast("dict[str, Any]", row.data or {})
            org = OrgRow(name=str(data.get("workspace") or "Workspace"), created_at=now)
            session.add(org)
            try:
                session.flush()
            except IntegrityError:  # the `orgs.singleton` key: a concurrent verification won
                raise _WorkspaceTaken from None
            session.add(
                MembershipRow(user_id=user.id, org_id=org.id, role=Role.owner, created_at=now)
            )
            # What was recorded before the first workspace belongs to it.
            session.execute(
                update(ServiceRow).where(ServiceRow.org_id.is_(None)).values(org_id=org.id)
            )
            session.execute(update(RunRow).where(RunRow.org_id.is_(None)).values(org_id=org.id))
            _audit(
                session,
                AuditEntry(
                    "email.verified",
                    actor_user_id=user.id,
                    target=f"user:{user.id}",
                    source_ip=source_ip,
                ),
                now,
            )
            _audit(
                session,
                AuditEntry(
                    "account.created",
                    actor_user_id=user.id,
                    org_id=org.id,
                    target=f"org:{org.id}",
                    detail={"workspace": org.name},
                    source_ip=source_ip,
                ),
                now,
            )
            return _user(user)

    def reset_token_valid(self, *, token_hash: str, now: datetime) -> bool:
        with _accounts("check the reset link"), Session(self._engine) as session:
            found = session.scalar(
                select(EmailTokenRow.id).where(
                    EmailTokenRow.token_hash == token_hash,
                    EmailTokenRow.kind == "reset",
                    EmailTokenRow.used_at.is_(None),
                    EmailTokenRow.expires_at > now,
                )
            )
            return found is not None

    def reset_password(
        self, *, token_hash: str, password_hash: str, now: datetime, source_ip: str | None
    ) -> bool:
        with _accounts("reset the password"), Session(self._engine) as session, session.begin():
            row = _claim(session, token_hash, "reset", now)
            if row is None:
                return False
            session.get_one(UserRow, row.user_id).password_hash = password_hash
            session.execute(delete(SessionRow).where(SessionRow.user_id == row.user_id))
            _void_resets(session, row.user_id, now)
            _audit(
                session,
                AuditEntry(
                    "password.reset",
                    actor_user_id=row.user_id,
                    org_id=_first_org(session),
                    target=f"user:{row.user_id}",
                    source_ip=source_ip,
                ),
                now,
            )
            return True

    def open_session(
        self,
        *,
        user_id: int,
        token_hash: str,
        now: datetime,
        expires_at: datetime,
        source_ip: str | None,
        replaces: str | None,
    ) -> None:
        with _accounts("start the session"), Session(self._engine) as session, session.begin():
            if replaces is not None:
                session.execute(delete(SessionRow).where(SessionRow.token_hash == replaces))
            session.execute(
                delete(SessionRow).where(
                    SessionRow.user_id == user_id, SessionRow.expires_at <= now
                )
            )
            session.add(
                SessionRow(
                    token_hash=token_hash,
                    user_id=user_id,
                    created_at=now,
                    last_seen_at=now,
                    expires_at=expires_at,
                )
            )
            session.execute(
                update(MembershipRow)
                .where(MembershipRow.user_id == user_id)
                .values(last_active_at=now)
            )
            _audit(
                session,
                AuditEntry(
                    "auth.sign_in",
                    actor_user_id=user_id,
                    org_id=_first_org(session),
                    target=f"user:{user_id}",
                    source_ip=source_ip,
                ),
                now,
            )

    def session(self, *, token_hash: str, now: datetime, idle: timedelta) -> SessionContext | None:
        with _accounts("read the session"), Session(self._engine) as session, session.begin():
            found = session.execute(
                select(SessionRow, UserRow, MembershipRow, OrgRow)
                .join(UserRow, UserRow.id == SessionRow.user_id)
                .join(MembershipRow, MembershipRow.user_id == UserRow.id)
                .join(OrgRow, OrgRow.id == MembershipRow.org_id)
                .where(
                    SessionRow.token_hash == token_hash,
                    SessionRow.expires_at > now,
                    SessionRow.last_seen_at > now - idle,
                    UserRow.verified_at.is_not(None),
                )
                .order_by(MembershipRow.id)
                .limit(1)
            ).first()
            if found is None:
                return None
            row, user, membership, org = found
            if now - row.last_seen_at >= TOUCH_EVERY:
                row.last_seen_at = now
                membership.last_active_at = now
            return SessionContext(
                user=_user(user),
                org_id=org.id,
                org_name=org.name,
                role=Role(membership.role),
                token_hash=row.token_hash,
            )

    def close_session(self, *, token_hash: str, now: datetime, source_ip: str | None) -> None:
        with _accounts("end the session"), Session(self._engine) as session, session.begin():
            row = session.scalars(
                select(SessionRow).where(SessionRow.token_hash == token_hash)
            ).one_or_none()
            if row is None:
                return
            session.delete(row)
            _audit(
                session,
                AuditEntry(
                    "auth.sign_out",
                    actor_user_id=row.user_id,
                    org_id=_first_org(session),
                    target=f"user:{row.user_id}",
                    source_ip=source_ip,
                ),
                now,
            )

    def change_password(
        self,
        *,
        user_id: int,
        password_hash: str,
        keep_token_hash: str,
        now: datetime,
        source_ip: str | None,
    ) -> None:
        with _accounts("change the password"), Session(self._engine) as session, session.begin():
            session.get_one(UserRow, user_id).password_hash = password_hash
            ended = session.execute(
                delete(SessionRow).where(
                    SessionRow.user_id == user_id, SessionRow.token_hash != keep_token_hash
                )
            )
            _void_resets(session, user_id, now)
            _audit(
                session,
                AuditEntry(
                    "password.changed",
                    actor_user_id=user_id,
                    org_id=_first_org(session),
                    target=f"user:{user_id}",
                    detail={"other_sessions_ended": ended.rowcount},  # type: ignore[attr-defined]
                    source_ip=source_ip,
                ),
                now,
            )

    # --- members and invitations ---

    def is_member(self, user_id: int) -> bool:
        with _accounts("read the membership"), Session(self._engine) as session:
            found = session.scalar(select(MembershipRow.id).where(MembershipRow.user_id == user_id))
            return found is not None

    def list_members(
        self, *, org_id: int
    ) -> tuple[Sequence[MemberRecord], Sequence[InvitationRecord]]:
        with _accounts("read the members"), Session(self._engine) as session:
            people = session.execute(
                select(MembershipRow, UserRow)
                .join(UserRow, UserRow.id == MembershipRow.user_id)
                .where(MembershipRow.org_id == org_id)
                .order_by(MembershipRow.id)
            ).all()
            invitations = session.scalars(
                select(InvitationRow)
                .where(
                    InvitationRow.org_id == org_id,
                    InvitationRow.accepted_at.is_(None),
                    InvitationRow.revoked_at.is_(None),
                )
                .order_by(InvitationRow.id)
            ).all()
            return [_member(m, u) for m, u in people], [_invitation(i) for i in invitations]

    def invite(
        self,
        *,
        org_id: int,
        actor_user_id: int,
        token_hashes: Mapping[str, str],
        role: Role,
        now: datetime,
        expires_at: datetime,
        source_ip: str | None,
    ) -> Sequence[InvitationRecord]:
        if role is Role.owner:
            raise MemberRuleError("owner_protected", GRANT_OWNER)
        with _accounts("invite"), Session(self._engine) as session, session.begin():
            _admin(_lock(session, org_id, {actor_user_id}), actor_user_id)
            taken = session.scalar(
                select(UserRow.email)
                .join(MembershipRow, MembershipRow.user_id == UserRow.id)
                .where(MembershipRow.org_id == org_id, UserRow.email.in_(list(token_hashes)))
                .order_by(UserRow.id)
                .limit(1)
            )
            if taken is not None:  # all or none: nothing was written yet
                raise MemberRuleError("already_member", f"{taken} is already a member")
            sent: list[InvitationRecord] = []
            for email, token_hash in sorted(token_hashes.items()):  # one lock order for all callers
                row = session.scalars(
                    select(InvitationRow)
                    .where(
                        InvitationRow.org_id == org_id,
                        InvitationRow.email == email,
                        InvitationRow.accepted_at.is_(None),
                        InvitationRow.revoked_at.is_(None),
                    )
                    .with_for_update()
                ).one_or_none()
                action = "invite.resent"
                if row is None:
                    action = "invite.sent"
                    row = InvitationRow(
                        org_id=org_id,
                        email=email,
                        invited_by=actor_user_id,
                        created_at=now,
                        role=role.value,
                        token_hash=token_hash,
                        expires_at=expires_at,
                    )
                    session.add(row)
                else:  # the open invitation takes the new role and link; the old link is dead
                    row.invited_by = actor_user_id  # the link now stands on their right to grant
                    row.role = role.value
                    row.token_hash = token_hash
                    row.expires_at = expires_at
                session.flush()
                _audit(
                    session,
                    AuditEntry(
                        action,
                        actor_user_id=actor_user_id,
                        org_id=org_id,
                        target=f"invitation:{row.id}",
                        detail={"email": email, "role": role.value},
                        source_ip=source_ip,
                    ),
                    now,
                )
                sent.append(_invitation(row))
            return sent

    def resend_invitation(
        self,
        *,
        org_id: int,
        actor_user_id: int,
        invitation_id: int,
        token_hash: str,
        now: datetime,
        expires_at: datetime,
        source_ip: str | None,
    ) -> InvitationRecord:
        with _accounts("resend the invitation"), Session(self._engine) as session, session.begin():
            _admin(_lock(session, org_id, {actor_user_id}), actor_user_id)
            row = _open_invitation(session, org_id, invitation_id)
            row.invited_by = actor_user_id  # the new link stands on their right to grant
            row.token_hash = token_hash
            row.expires_at = expires_at
            _audit(
                session,
                AuditEntry(
                    "invite.resent",
                    actor_user_id=actor_user_id,
                    org_id=org_id,
                    target=f"invitation:{row.id}",
                    detail={"email": row.email, "role": row.role},
                    source_ip=source_ip,
                ),
                now,
            )
            return _invitation(row)

    def revoke_invitation(
        self,
        *,
        org_id: int,
        actor_user_id: int,
        invitation_id: int,
        now: datetime,
        source_ip: str | None,
    ) -> None:
        with _accounts("revoke the invitation"), Session(self._engine) as session, session.begin():
            _admin(_lock(session, org_id, {actor_user_id}), actor_user_id)
            row = _open_invitation(session, org_id, invitation_id)
            row.revoked_at = now
            _audit(
                session,
                AuditEntry(
                    "invite.revoked",
                    actor_user_id=actor_user_id,
                    org_id=org_id,
                    target=f"invitation:{row.id}",
                    detail={"email": row.email, "role": row.role},
                    source_ip=source_ip,
                ),
                now,
            )

    def invitation_preview(self, *, token_hash: str, now: datetime) -> InvitationPreview | None:
        with _accounts("read the invitation"), Session(self._engine) as session:
            found = session.execute(
                select(InvitationRow, OrgRow.name)
                .join(OrgRow, OrgRow.id == InvitationRow.org_id)
                .where(
                    InvitationRow.token_hash == token_hash,
                    InvitationRow.accepted_at.is_(None),
                    InvitationRow.revoked_at.is_(None),
                    InvitationRow.expires_at > now,
                )
            ).first()
            if found is None:
                return None
            row, org_name = found
            return InvitationPreview(org_name=org_name, email=row.email, role=Role(row.role))

    def accept_invitation(
        self,
        *,
        token_hash: str,
        name: str,
        password_hash: str,
        session_token_hash: str,
        now: datetime,
        session_expires_at: datetime,
        source_ip: str | None,
    ) -> UserRecord | None:
        with _accounts("accept the invitation"), Session(self._engine) as session, session.begin():
            # The one UPDATE is what makes the link single use under concurrent requests.
            claimed = session.execute(
                update(InvitationRow)
                .where(
                    InvitationRow.token_hash == token_hash,
                    InvitationRow.accepted_at.is_(None),
                    InvitationRow.revoked_at.is_(None),
                    InvitationRow.expires_at > now,
                )
                .values(accepted_at=now)
            )
            if claimed.rowcount == 0:  # type: ignore[attr-defined]
                return None
            invitation = session.scalars(
                select(InvitationRow).where(InvitationRow.token_hash == token_hash)
            ).one()
            user = session.scalars(
                select(UserRow).where(UserRow.email == invitation.email)
            ).one_or_none()
            if user is None:
                user = UserRow(email=invitation.email, created_at=now)
                session.add(user)
            else:
                # A person removed earlier (or a stale unverified registration): the same
                # account, with the new password. Whatever they could have used is ended.
                session.execute(delete(SessionRow).where(SessionRow.user_id == user.id))
                session.execute(
                    update(EmailTokenRow)
                    .where(EmailTokenRow.user_id == user.id, EmailTokenRow.used_at.is_(None))
                    .values(used_at=now)
                )
            user.name = name
            user.password_hash = password_hash
            user.verified_at = user.verified_at or now  # the link proves the address
            session.flush()
            session.add(
                MembershipRow(
                    user_id=user.id,
                    org_id=invitation.org_id,
                    role=invitation.role,
                    created_at=now,
                    last_active_at=now,
                )
            )
            session.add(
                SessionRow(
                    token_hash=session_token_hash,
                    user_id=user.id,
                    created_at=now,
                    last_seen_at=now,
                    expires_at=session_expires_at,
                )
            )
            _audit(
                session,
                AuditEntry(
                    "invite.accepted",
                    actor_user_id=user.id,
                    org_id=invitation.org_id,
                    target=f"invitation:{invitation.id}",
                    detail={"email": invitation.email, "role": invitation.role},
                    source_ip=source_ip,
                ),
                now,
            )
            return _user(user)

    def change_role(
        self,
        *,
        org_id: int,
        actor_user_id: int,
        user_id: int,
        role: Role,
        now: datetime,
        source_ip: str | None,
    ) -> MemberRecord:
        if role is Role.owner:
            raise MemberRuleError("owner_protected", GRANT_OWNER)
        with _accounts("change the role"), Session(self._engine) as session, session.begin():
            members = _lock(session, org_id, {actor_user_id, user_id})
            _admin(members, actor_user_id)
            target = members.get(user_id)
            if target is None:
                raise MemberRuleError("not_found", "there is no such member")
            before = Role(target.role)
            if before is Role.owner:
                raise MemberRuleError("owner_protected", OWNER_PROTECTED)
            if before is not role:
                target.role = role.value
                if before.at_least(Role.admin) and not role.at_least(Role.admin):
                    _revoke_issued(session, org_id, user_id, actor_user_id, now, source_ip)
                if before.at_least(Role.developer) and not role.at_least(Role.developer):
                    _revoke_tokens_of(
                        session, org_id, user_id, actor_user_id, now, source_ip, "owner demoted"
                    )
                _audit(
                    session,
                    AuditEntry(
                        "member.role_changed",
                        actor_user_id=actor_user_id,
                        org_id=org_id,
                        target=f"user:{user_id}",
                        detail={"from": before.value, "to": role.value},
                        source_ip=source_ip,
                    ),
                    now,
                )
            return _member(target, session.get_one(UserRow, user_id))

    def remove_member(
        self,
        *,
        org_id: int,
        actor_user_id: int,
        user_id: int,
        now: datetime,
        source_ip: str | None,
    ) -> None:
        with _accounts("remove the member"), Session(self._engine) as session, session.begin():
            members = _lock(session, org_id, {actor_user_id, user_id})
            _admin(members, actor_user_id)
            target = members.get(user_id)
            if target is None:
                raise MemberRuleError("not_found", "there is no such member")
            if Role(target.role) is Role.owner:
                raise MemberRuleError("owner_protected", OWNER_PROTECTED)
            if user_id == actor_user_id:
                raise MemberRuleError("forbidden", SELF_REMOVAL)
            _end_membership(
                session,
                org_id,
                target,
                actor_user_id,
                now,
                source_ip,
                "member.removed",
                "owner removed",
            )

    def leave(
        self,
        *,
        org_id: int,
        user_id: int,
        now: datetime,
        source_ip: str | None,
    ) -> None:
        with _accounts("leave the workspace"), Session(self._engine) as session, session.begin():
            target = _lock(session, org_id, {user_id}).get(user_id)
            if target is None:
                raise MemberRuleError("not_found", "there is no such member")
            if Role(target.role) is Role.owner:
                raise MemberRuleError("owner_protected", OWNER_CANNOT_LEAVE)
            _end_membership(
                session, org_id, target, user_id, now, source_ip, "member.left", "member left"
            )

    def transfer_ownership(
        self,
        *,
        org_id: int,
        actor_user_id: int,
        user_id: int,
        now: datetime,
        source_ip: str | None,
    ) -> None:
        with _accounts("transfer ownership"), Session(self._engine) as session, session.begin():
            members = _lock(session, org_id, {actor_user_id, user_id})
            giver = members.get(actor_user_id)
            if giver is None or Role(giver.role) is not Role.owner:
                raise MemberRuleError("forbidden", "only the Owner can transfer ownership")
            receiver = members.get(user_id)
            if receiver is None:
                raise MemberRuleError("not_found", "there is no such member")
            if Role(receiver.role) is not Role.admin:
                raise MemberRuleError(
                    "not_an_admin", "ownership can only go to an Admin: make them one first"
                )
            # The old Owner steps down first, so the one-Owner index is never broken, and each
            # change is its own statement because the order SQLAlchemy would flush them in is not.
            giver.role = Role.admin.value
            session.flush()
            receiver.role = Role.owner.value
            session.flush()
            _audit(
                session,
                AuditEntry(
                    "ownership.transferred",
                    actor_user_id=actor_user_id,
                    org_id=org_id,
                    target=f"user:{user_id}",
                    detail={"from": actor_user_id, "to": user_id},
                    source_ip=source_ip,
                ),
                now,
            )

    def record(self, entry: AuditEntry, now: datetime) -> None:
        with _accounts("write the audit event"), Session(self._engine) as session, session.begin():
            _audit(session, entry, now)

    # --- personal API tokens ---

    def create_token(
        self,
        *,
        org_id: int,
        actor_user_id: int,
        name: str,
        token_hash: str,
        prefix: str,
        now: datetime,
        source_ip: str | None,
    ) -> ApiTokenRecord:
        with _accounts("create the token"), Session(self._engine) as session, session.begin():
            owner = _lock(session, org_id, {actor_user_id}).get(actor_user_id)
            if owner is None or not Role(owner.role).at_least(Role.developer):
                raise MemberRuleError("forbidden", NOT_DEVELOPER)
            held = session.scalar(
                select(func.count())
                .select_from(ApiTokenRow)
                .where(
                    ApiTokenRow.org_id == org_id,
                    ApiTokenRow.user_id == actor_user_id,
                    ApiTokenRow.revoked_at.is_(None),
                )
            )
            if (held or 0) >= MAX_TOKENS:
                raise MemberRuleError("limit", TOO_MANY_TOKENS)
            row = ApiTokenRow(
                org_id=org_id,
                user_id=actor_user_id,
                name=name,
                token_hash=token_hash,
                prefix=prefix,
                created_at=now,
            )
            session.add(row)
            session.flush()
            _audit(
                session,
                AuditEntry(
                    "token.created",
                    actor_user_id=actor_user_id,
                    org_id=org_id,
                    target=f"token:{row.id}",
                    detail={"name": name},
                    source_ip=source_ip,
                ),
                now,
            )
            return _token(row, session.get_one(UserRow, actor_user_id).email)

    def list_tokens(self, *, org_id: int, user_id: int | None) -> Sequence[ApiTokenRecord]:
        with _accounts("read the tokens"), Session(self._engine) as session:
            query = (
                select(ApiTokenRow, UserRow.email)
                .join(UserRow, UserRow.id == ApiTokenRow.user_id)
                .where(ApiTokenRow.org_id == org_id, ApiTokenRow.revoked_at.is_(None))
                .order_by(ApiTokenRow.id.desc())
            )
            if user_id is not None:
                query = query.where(ApiTokenRow.user_id == user_id)
            return [_token(row, email) for row, email in session.execute(query)]

    def revoke_token(
        self,
        *,
        org_id: int,
        actor_user_id: int,
        token_id: int,
        now: datetime,
        source_ip: str | None,
    ) -> None:
        with _accounts("revoke the token"), Session(self._engine) as session, session.begin():
            actor = _lock(session, org_id, {actor_user_id}).get(actor_user_id)
            if actor is None or not Role(actor.role).at_least(Role.developer):
                raise MemberRuleError("forbidden", NOT_DEVELOPER)
            row = session.scalars(
                select(ApiTokenRow)
                .where(
                    ApiTokenRow.id == token_id,
                    ApiTokenRow.org_id == org_id,
                    ApiTokenRow.revoked_at.is_(None),
                )
                .with_for_update()
            ).one_or_none()
            mine = row is not None and row.user_id == actor_user_id
            if row is None or not (mine or Role(actor.role).at_least(Role.admin)):
                # Another person's token is not found to a Developer: they learn nothing of it.
                raise MemberRuleError("not_found", "there is no open token with that id")
            row.revoked_at = now
            _audit(
                session,
                AuditEntry(
                    "token.revoked",
                    actor_user_id=actor_user_id,
                    org_id=org_id,
                    target=f"token:{row.id}",
                    detail={"name": row.name, "owner": row.user_id},
                    source_ip=source_ip,
                ),
                now,
            )

    def authenticate_token(self, *, token_hash: str, now: datetime) -> TokenAuth | None:
        with _accounts("check the token"), Session(self._engine) as session, session.begin():
            found = session.execute(
                select(ApiTokenRow, MembershipRow)
                .join(
                    MembershipRow,
                    (MembershipRow.user_id == ApiTokenRow.user_id)
                    & (MembershipRow.org_id == ApiTokenRow.org_id),
                )
                .where(ApiTokenRow.token_hash == token_hash, ApiTokenRow.revoked_at.is_(None))
            ).first()
            if found is None:
                return None
            token, membership = found
            assert same_token_hash(token.token_hash, token_hash)
            role = Role(membership.role)  # what the owner may do now, not when it was made
            if not role.at_least(Role.developer):
                return None
            if token.last_used_at is None or now - token.last_used_at >= TOUCH_EVERY:
                token.last_used_at = now
            return TokenAuth(
                token_id=token.id, user_id=token.user_id, org_id=token.org_id, role=role
            )

    # --- the legacy shared token ---

    def legacy_token_enabled(self) -> bool:
        with _accounts("read the legacy token setting"), Session(self._engine) as session:
            found = session.scalar(select(OrgRow.legacy_token_enabled).order_by(OrgRow.id).limit(1))
            return True if found is None else bool(found)

    def set_legacy_token(
        self,
        *,
        org_id: int,
        actor_user_id: int,
        enabled: bool,
        now: datetime,
        source_ip: str | None,
    ) -> bool:
        with (
            _accounts("change the legacy token"),
            Session(self._engine) as session,
            session.begin(),
        ):
            actor = _lock(session, org_id, {actor_user_id}).get(actor_user_id)
            if actor is None or Role(actor.role) is not Role.owner:
                raise MemberRuleError("forbidden", NOT_OWNER)
            org = session.get_one(OrgRow, org_id, with_for_update=True)
            if bool(org.legacy_token_enabled) is not enabled:
                org.legacy_token_enabled = enabled
                _audit(
                    session,
                    AuditEntry(
                        "legacy_token.changed",
                        actor_user_id=actor_user_id,
                        org_id=org_id,
                        target=f"org:{org_id}",
                        detail={"enabled": enabled},
                        source_ip=source_ip,
                    ),
                    now,
                )
            return bool(org.legacy_token_enabled)

    # --- the audit trail ---

    def list_audit(
        self, *, filter: AuditFilter, before_id: int | None, limit: int
    ) -> Sequence[AuditRecord]:
        with _accounts("read the audit trail"), Session(self._engine) as session:
            query = (
                select(AuditRow, UserRow.name, UserRow.email)
                .outerjoin(UserRow, UserRow.id == AuditRow.actor_user_id)
                .order_by(AuditRow.id.desc())
                .limit(limit)
            )
            if filter.person is not None:
                query = query.where(AuditRow.actor_user_id == filter.person)
            if filter.action is not None:
                query = query.where(AuditRow.action == filter.action)
            if filter.since is not None:
                query = query.where(AuditRow.created_at >= filter.since)
            if filter.until is not None:
                query = query.where(AuditRow.created_at < filter.until)
            if before_id is not None:
                query = query.where(AuditRow.id < before_id)
            return [
                AuditRecord(
                    id=row.id,
                    created_at=row.created_at,
                    action=row.action,
                    actor_user_id=row.actor_user_id,
                    actor_name=name,
                    actor_email=email,
                    target=row.target,
                    detail=cast("dict[str, Any]", row.detail),
                    source_ip=row.source_ip,
                )
                for row, name, email in session.execute(query)
            ]

    def newest_audit_id(self) -> int:
        with _accounts("read the audit trail"), Session(self._engine) as session:
            return session.scalar(select(func.max(AuditRow.id))) or 0

    def purge_audit(self, *, older_than: datetime, now: datetime) -> int:
        with _accounts("purge the audit trail"), Session(self._engine) as session, session.begin():
            removed = session.execute(delete(AuditRow).where(AuditRow.created_at < older_than))
            count: int = removed.rowcount  # type: ignore[attr-defined]
            if count:
                _audit(
                    session,
                    AuditEntry(
                        "audit.purged",
                        org_id=_first_org(session),
                        detail={"removed": count, "older_than": older_than.isoformat()},
                    ),
                    now,
                )
            return count
