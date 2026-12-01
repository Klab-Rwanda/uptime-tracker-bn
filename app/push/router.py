from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.errors import APIError
from app.checks.result import CheckResult
from app.models.monitor import Monitor
from app.util.database import get_db_session
from app.websocket.events import publish_event
from app.workers.heartbeat import save_heartbeat

router = APIRouter(prefix="/v1/push", tags=["push"])

DatabaseSession = Annotated[AsyncSession, Depends(get_db_session)]


@router.post("/{push_token}", status_code=200)
async def receive_push(push_token: str, session: DatabaseSession) -> dict[str, object]:
    result = await session.execute(
        select(Monitor).where(Monitor.push_token == push_token)
    )
    monitor = result.scalar_one_or_none()
    if monitor is None or not monitor.is_active:
        raise APIError(404, "monitor_not_found", "Push monitor not found")

    now = datetime.now(UTC)
    previous_status = monitor.current_status
    check_result = CheckResult(monitor_id=str(monitor.id), status="up", checked_at=now, response_time_ms=0)
    await save_heartbeat(session, monitor, check_result, now=now)
    await publish_event(
        monitor.organization_id,
        "monitor.checked",
        {
            "monitor_id": monitor.id,
            "status": monitor.current_status,
            "previous_status": previous_status,
            "check_status": "up",
            "response_time_ms": 0,
            "checked_at": now,
        },
    )
    return {"data": {"ok": True, "monitor_id": str(monitor.id)}}
