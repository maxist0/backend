"""The invitation mail: re-keying the token in the worker, and the sending.

The token is created here, not in the request, so it never travels through
the outbox or Redis (ADR 0010); a second mail for the same invitation ends
the first link. See documentation/organizations.md#invitations.
"""

import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlencode

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    Settings,
    bind_org,
    database_now,
    get_logger,
    get_mailer,
    get_settings,
    hash_token,
    mail_delivery_error,
    send_templated_email,
)
from app.modules.organizations import crud

logger = get_logger(__name__)

TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "templates"
INVITATION_SUBJECT = "You have been invited to an organization"


@dataclass(frozen=True)
class InvitationMail:
    """What the mail task needs to send one invitation."""

    recipient: str
    organization_name: str
    role_name: str
    inviter_name: str | None
    expires_at: datetime
    token: str


def invitation_link(settings: Settings, token: str) -> str:
    """Build the absolute frontend link that carries an invitation token.

    Args:
        settings: Settings with `FRONTEND_URL` and `FRONTEND_INVITATION_PATH`.
        token: The raw token; URL-encoded in the query string.

    Returns:
        `{FRONTEND_URL}{FRONTEND_INVITATION_PATH}?token=<token>`.
    """
    base = settings.FRONTEND_URL.rstrip("/")
    return f"{base}{settings.FRONTEND_INVITATION_PATH}?{urlencode({'token': token})}"


async def prepare_invitation_mail(
    db: AsyncSession, invitation_id: uuid.UUID
) -> InvitationMail | None:
    """Give one open invitation a fresh token for one mail.

    One transaction under the invitation's row lock.

    Args:
        db: The task's session; committed or rolled back here.
        invitation_id: The invitation the request created.

    Returns:
        Recipient, the texts of the mail and the raw token, or None if the
        invitation ended or expired meanwhile.
    """
    invitation = await crud.lock_unended_invitation(db, invitation_id)
    if invitation is None or invitation.expires_at <= await database_now(db):
        await db.rollback()
        logger.info(
            "email.not_sent",
            invitation_id=str(invitation_id),
            purpose="invitation",
            reason="not_open",
        )
        return None
    # `org_roles` is isolated by row-level security.
    await bind_org(db, invitation.org_id)
    organization = await crud.get_organization(db, invitation.org_id)
    role = await crud.get_role(db, invitation.org_id, invitation.role_id)
    if organization is None or role is None:  # pragma: no cover - cascaded deletes
        await db.rollback()
        return None
    inviter = (
        (await crud.get_users(db, [invitation.invited_by])).get(invitation.invited_by)
        if invitation.invited_by is not None
        else None
    )
    raw_token = secrets.token_urlsafe(32)
    invitation.token_hash = hash_token(raw_token)
    mail = InvitationMail(
        recipient=invitation.email,
        organization_name=organization.name,
        role_name=role.name,
        inviter_name=(inviter.display_name or inviter.username) if inviter else None,
        expires_at=invitation.expires_at,
        token=raw_token,
    )
    await db.commit()
    return mail


async def send_invitation_mail(db: AsyncSession, invitation_id: str) -> None:
    """Re-key one open invitation and mail its link.

    Raises:
        MailDeliveryError: Rendering or sending failed; the transient
            subclass is retried.
    """
    log = logger.bind(invitation_id=invitation_id, purpose="invitation")
    if get_mailer() is None:
        log.warning("email.not_sent", reason="mail_not_configured")
        return
    mail = await prepare_invitation_mail(db, uuid.UUID(invitation_id))
    if mail is None:
        return
    context = {
        "organization_name": mail.organization_name,
        "role_name": mail.role_name,
        "inviter_name": mail.inviter_name,
        "expires_at": f"{mail.expires_at.astimezone(UTC):%Y-%m-%d %H:%M} UTC",
        "invitation_url": invitation_link(get_settings(), mail.token),
    }
    try:
        sent = await send_templated_email(
            to=mail.recipient,
            subject=INVITATION_SUBJECT,
            template_name="invitation.html",
            context=context,
            template_dir=TEMPLATE_DIR,
        )
    except Exception as exc:  # noqa: BLE001 - every failure leaves as MailDeliveryError
        # Only the type: SMTP errors can echo the recipient address.
        log.error("email.send_failed", error_type=type(exc).__name__)
        raise mail_delivery_error(exc) from None
    if sent:
        log.info("email.sent")
    else:  # pragma: no cover - the mailer was checked above
        log.warning("email.not_sent", reason="mail_not_configured")
