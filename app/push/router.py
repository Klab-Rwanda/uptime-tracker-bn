from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.incidents.dependencies import get_alert_store
from app.push import service
from app.services.notifications.delivery import DeliveryStore
from app.util.database import get_db_session

router = APIRouter(prefix="/v1/push", tags=["push monitors"])

DatabaseSession = Annotated[AsyncSession, Depends(get_db_session)]
AlertStore = Annotated[DeliveryStore, Depends(get_alert_store)]


class PushReceived(BaseModel):
    ok: bool
    monitor_id: str
    status: str
    received_at: str


class PushEnvelope(BaseModel):
    data: PushReceived


Status = Annotated[str | None, Query(max_length=20, description="up/success/ok or down/fail/error")]
Message = Annotated[str | None, Query(max_length=1000, description="Why it failed, shown on the incident")]
Duration = Annotated[int | None, Query(ge=0, le=86_400_000, description="How long the job ran, in ms")]


async def _receive(
    token: str, session: AsyncSession, alerts: DeliveryStore,
    status: str | None, msg: str | None, duration_ms: int | None,
) -> PushEnvelope:
    heartbeat = await service.receive_push(
        session, token=token, status=status, message=msg, duration_ms=duration_ms, alerts=alerts
    )
    return PushEnvelope(
        data=PushReceived(
            ok=True,
            monitor_id=str(heartbeat.monitor_id),
            status=heartbeat.status,
            received_at=heartbeat.checked_at.isoformat(),
        )
    )


@router.post("/{token}", response_model=PushEnvelope)
async def push_post(
    token: str, session: DatabaseSession, alerts: AlertStore,
    status: Status = None, msg: Message = None, duration_ms: Duration = None,
) -> PushEnvelope:
    """Report a heartbeat. No login: the token in the URL is the secret."""
    return await _receive(token, session, alerts, status, msg, duration_ms)


@router.get("/{token}", response_model=PushEnvelope)
async def push_get(
    token: str, session: DatabaseSession, alerts: AlertStore,
    status: Status = None, msg: Message = None, duration_ms: Duration = None,
) -> PushEnvelope:
    """The same as POST, for tools that can only send GET (e.g. curl in cron)."""
    return await _receive(token, session, alerts, status, msg, duration_ms)
