"""The routes under /api/members and /api/invitations. Thin: the flows are in `service.Accounts`.

Admin or Owner unless a route says otherwise; a Viewer or Developer gets 403 and never sees the
members list. Accepting (and previewing) an invitation is public: the token is in the body, the
person has no account yet. Without accounts on the server they answer 404, like the others.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Annotated, cast

from fastapi import BackgroundTasks, FastAPI, Path, Request, Response

from hermetic.history.accounts import InvitationRecord, MemberRecord, Role
from hermetic.web.auth.models import (
    BIGGEST_ID,
    AcceptInvitationRequest,
    ChangeRoleRequest,
    GrantableRole,
    InvitationOut,
    InvitationPreviewOut,
    InvitedOut,
    InviteRequest,
    LeaveRequest,
    Me,
    MemberOut,
    MembersOut,
    Message,
    PreviewInvitationRequest,
    TransferOwnershipRequest,
)
from hermetic.web.auth.network import SESSION_COOKIE, clear_cookie, client_ip
from hermetic.web.auth.permissions import AUTHENTICATED, NO_ACCOUNTS, PUBLIC, declare, require
from hermetic.web.auth.routes import (
    NO_ACCOUNTS_RESPONSE,
    NO_MAIL_RESPONSES,
    SESSION_RESPONSES,
    TAG,
    Responses,
    Signed,
    account_state,
    body_schema,
    me_of,
    start_session,
)
from hermetic.web.auth.service import BAD_INVITATION, Accounts
from hermetic.web.body import parse_json

_BODY: Responses = {
    413: {"description": "The body is larger than 64 KiB."},
    422: {"description": "The body is not valid JSON of the shape this route takes."},
}
_RULES: Responses = {
    403: {"description": "A role that is too low, a CSRF failure, or the Owner rules."},
    409: {"description": "The change breaks a rule: the message says which."},
}
# One 404 for these routes: it must name both causes, since a merge would keep only one.
_NOT_FOUND: Responses = {
    404: {"description": f"{NO_ACCOUNTS}; or there is no such member or open invitation."}
}
_LIST: Responses = {  # a GET: no CSRF token to get wrong
    401: SESSION_RESPONSES[401],
    403: {"description": "A role that is too low."},
}
_USER = Path(ge=1, le=BIGGEST_ID, description="The user id (not the email).")
_INVITATION = Path(ge=1, le=BIGGEST_ID, description="The invitation id.")


def _grantable(role: Role) -> GrantableRole:
    """An invitation never carries Owner (only a transfer grants it), so the stored role is one
    of the three the response type allows."""
    return cast(GrantableRole, role.value)


def _member(record: MemberRecord) -> MemberOut:
    return MemberOut(
        user_id=record.user_id,
        email=record.email,
        name=record.name,
        role=record.role,
        joined_at=record.joined_at,
        last_active_at=record.last_active_at,
    )


def _invitation(record: InvitationRecord, now: datetime) -> InvitationOut:
    return InvitationOut(
        id=record.id,
        email=record.email,
        role=_grantable(record.role),
        status="expired" if record.expires_at <= now else "invited",
        invited_by=record.invited_by,
        created_at=record.created_at,
        expires_at=record.expires_at,
    )


def _invitations(records: Sequence[InvitationRecord], now: datetime) -> list[InvitationOut]:
    return [_invitation(record, now) for record in records]


def _source(request: Request, accounts: Accounts) -> str | None:
    return client_ip(request, accounts.trusted_proxy, accounts.proxy_hops)


def add_member_routes(router: FastAPI) -> None:
    """Declared on the app itself, like the account routes, so the permission test sees them."""

    @router.get(
        "/api/members",
        tags=[TAG],
        summary="List the members and the open invitations",
        operation_id="listMembers",
        responses=_LIST | NO_ACCOUNTS_RESPONSE,
        **declare(require(Role.admin)),
    )
    async def list_members(request: Request, context: Signed) -> MembersOut:
        """Everyone in the workspace with role, status (always `active`) and last activity,
        and the invitations not yet accepted or revoked (`expired` after 7 days)."""
        accounts = account_state(request)
        members, invitations = await accounts.members(context)
        return MembersOut(
            members=[_member(m) for m in members],
            invitations=_invitations(invitations, accounts.clock()),
        )

    @router.patch(
        "/api/members/{user_id}",
        tags=[TAG],
        summary="Change a member's role",
        operation_id="changeMemberRole",
        responses=SESSION_RESPONSES | _RULES | _BODY | _NOT_FOUND,
        **declare(require(Role.admin), extra=body_schema(ChangeRoleRequest)),
    )
    async def change_role(
        request: Request, context: Signed, user_id: Annotated[int, _USER]
    ) -> MemberOut:
        """Admin, Developer or Viewer, never Owner (that is granted only by a transfer). The
        Owner's role cannot be changed. An Admin may change their own role. Takes effect on the
        person's next request."""
        accounts = account_state(request)
        body = await parse_json(request, ChangeRoleRequest)
        record = await accounts.change_role(
            context, user_id, Role(body.role), _source(request, accounts)
        )
        return _member(record)

    @router.delete(
        "/api/members/{user_id}",
        tags=[TAG],
        summary="Remove a member",
        operation_id="removeMember",
        responses=SESSION_RESPONSES | _RULES | _NOT_FOUND,
        **declare(require(Role.admin)),
    )
    async def remove_member(
        request: Request, context: Signed, user_id: Annotated[int, _USER]
    ) -> Message:
        """Ends all their sessions and removes their membership. The Owner cannot be removed,
        and nobody removes themselves. Their audit events and the runs they recorded stay."""
        accounts = account_state(request)
        await accounts.remove_member(context, user_id, _source(request, accounts))
        return Message(detail="member removed: they are signed out everywhere")

    @router.post(
        "/api/members/leave",
        tags=[TAG],
        summary="Leave the workspace",
        operation_id="leaveWorkspace",
        responses=SESSION_RESPONSES
        | _RULES
        | _BODY
        | _NOT_FOUND
        | {429: NO_MAIL_RESPONSES[429], 503: {"description": "The server is busy: try again."}},
        **declare(AUTHENTICATED, extra=body_schema(LeaveRequest)),
    )
    async def leave(request: Request, response: Response, context: Signed) -> Message:
        """Any signed-in member except the Owner (403 `owner_protected`: transfer ownership
        first). Needs the person's own password: a wrong one counts against the same throttle as
        a wrong sign-in, with the change-password reply (403 `wrong_password`). Ends all their
        sessions, revokes their personal tokens and the invitations they issued, and deletes
        their membership, in one transaction; writes `member.left`. Their audit events and the
        runs they recorded stay, and an Admin can invite them again. The session cookie is
        cleared."""
        accounts = account_state(request)
        body = await parse_json(request, LeaveRequest)
        await accounts.leave(context, body.password, _source(request, accounts))
        clear_cookie(response, request, accounts, SESSION_COOKIE)
        return Message(detail="you left the workspace: you are signed out everywhere")

    @router.post(
        "/api/members/transfer-ownership",
        tags=[TAG],
        summary="Hand the workspace to an Admin",
        operation_id="transferOwnership",
        responses=SESSION_RESPONSES
        | _RULES
        | _BODY
        | _NOT_FOUND
        | {429: NO_MAIL_RESPONSES[429], 503: {"description": "The server is busy: try again."}},
        **declare(require(Role.owner), extra=body_schema(TransferOwnershipRequest)),
    )
    async def transfer_ownership(request: Request, context: Signed) -> Message:
        """Owner only. Needs the Owner's own password: a wrong one counts against the same
        throttle as a wrong sign-in, but the reply is the change-password one (403, "the current
        password is wrong"), not the sign-in 401. The target must be an Admin;
        in one transaction they become the Owner and the old Owner becomes an Admin."""
        accounts = account_state(request)
        body = await parse_json(request, TransferOwnershipRequest)
        await accounts.transfer_ownership(
            context, body.user_id, body.password, _source(request, accounts)
        )
        return Message(detail="ownership transferred: you are now an Admin")

    @router.post(
        "/api/invitations",
        status_code=202,
        tags=[TAG],
        summary="Invite people by email",
        operation_id="inviteMembers",
        responses=SESSION_RESPONSES | _RULES | _BODY | NO_MAIL_RESPONSES | NO_ACCOUNTS_RESPONSE,
        **declare(require(Role.admin), extra=body_schema(InviteRequest)),
    )
    async def invite(request: Request, context: Signed, background: BackgroundTasks) -> InvitedOut:
        """One to 20 addresses and a role (Admin, Developer or Viewer: default Viewer, never
        Owner). Each gets a link valid 7 days, one use. All or none: an address that is already a
        member refuses the request (409) and nothing is sent. Inviting an address that has an
        open invitation replaces its link. Refused (503) when the server cannot send email."""
        accounts = account_state(request)
        body = await parse_json(request, InviteRequest)
        records = await accounts.invite(
            context, body.emails, Role(body.role), _source(request, accounts), background
        )
        return InvitedOut(invitations=_invitations(records, accounts.clock()))

    @router.post(
        "/api/invitations/{invitation_id}/resend",
        status_code=202,
        tags=[TAG],
        summary="Send an open invitation again",
        operation_id="resendInvitation",
        responses=SESSION_RESPONSES | _RULES | NO_MAIL_RESPONSES | _NOT_FOUND,
        **declare(require(Role.admin)),
    )
    async def resend_invitation(
        request: Request,
        context: Signed,
        background: BackgroundTasks,
        invitation_id: Annotated[int, _INVITATION],
    ) -> InvitationOut:
        """A new link, valid 7 days from now, replaces the earlier one, which stops working.
        One a minute per invitation."""
        accounts = account_state(request)
        record = await accounts.resend_invitation(
            context, invitation_id, _source(request, accounts), background
        )
        return _invitation(record, accounts.clock())

    @router.delete(
        "/api/invitations/{invitation_id}",
        tags=[TAG],
        summary="Revoke an open invitation",
        operation_id="revokeInvitation",
        responses=SESSION_RESPONSES | _RULES | _NOT_FOUND,
        **declare(require(Role.admin)),
    )
    async def revoke_invitation(
        request: Request, context: Signed, invitation_id: Annotated[int, _INVITATION]
    ) -> Message:
        accounts = account_state(request)
        await accounts.revoke_invitation(context, invitation_id, _source(request, accounts))
        return Message(detail="invitation revoked: its link no longer works")

    @router.post(
        "/api/invitations/preview",
        tags=[TAG],
        summary="Say what an invitation link is for",
        operation_id="previewInvitation",
        responses={400: {"description": BAD_INVITATION}}
        | _BODY
        | {429: NO_MAIL_RESPONSES[429]}
        | NO_ACCOUNTS_RESPONSE,
        **declare(PUBLIC, extra=body_schema(PreviewInvitationRequest)),
    )
    async def preview_invitation(request: Request) -> InvitationPreviewOut:
        """The workspace, the fixed email and the role, for the page the link opens. The same
        400 for an unknown, expired, revoked and used link."""
        accounts = account_state(request)
        body = await parse_json(request, PreviewInvitationRequest)
        preview = await accounts.preview_invitation(body.token, _source(request, accounts))
        return InvitationPreviewOut(
            workspace=preview.org_name, email=preview.email, role=_grantable(preview.role)
        )

    @router.post(
        "/api/invitations/accept",
        tags=[TAG],
        summary="Accept an invitation",
        operation_id="acceptInvitation",
        responses={
            400: {"description": BAD_INVITATION},
            429: NO_MAIL_RESPONSES[429],
            503: {"description": "The server is busy checking passwords: try again."},
        }
        | _BODY
        | NO_ACCOUNTS_RESPONSE,
        **declare(PUBLIC, extra=body_schema(AcceptInvitationRequest)),
    )
    async def accept_invitation(request: Request, response: Response) -> Me:
        """The invitee sends the token, a name and a password; the email is the one invited.
        Creates the account with the invited role (the invitation counts as email
        verification) and signs the person in, like sign-in does. The same 400 for an unknown,
        expired, revoked and used link."""
        accounts = account_state(request)
        body = await parse_json(request, AcceptInvitationRequest)
        cookie, context = await accounts.accept_invitation(
            body.token, body.name, body.password, _source(request, accounts)
        )
        start_session(response, request, accounts, cookie)
        return me_of(context)
