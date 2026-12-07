import logging
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.notification_channels.crypto import ChannelCryptoError, get_cipher
from app.notification_channels.models import NotificationChannel

logger = logging.getLogger(__name__)

DEFAULT_EMAIL_CHANNEL_NAME = "Email"


def add_default_email_channel(
    session: AsyncSession, *, organization_id: UUID, email: str, user_id: UUID
) -> None:
    try:
        encrypted = get_cipher().encrypt({"recipients": [email.strip().lower()]})
    except ChannelCryptoError:
        logger.warning("default email channel not created: encryption is not configured")
        return
    session.add(
        NotificationChannel(
            id=uuid4(),
            organization_id=organization_id,
            name=DEFAULT_EMAIL_CHANNEL_NAME,
            channel_type="email",
            config_encrypted=encrypted,
            created_by_user_id=user_id,
        )
    )


async def default_channel_ids(session: AsyncSession, organization_id: UUID) -> list[str]:
    channel_id = await session.scalar(
        select(NotificationChannel.id)
        .where(
            NotificationChannel.organization_id == organization_id,
            NotificationChannel.channel_type == "email",
        )
        .order_by(NotificationChannel.created_at, NotificationChannel.id)
        .limit(1)
    )
    return [str(channel_id)] if channel_id is not None else []
