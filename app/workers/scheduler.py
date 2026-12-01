import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.monitor import Monitor
from app.services.notifications.sql_store import SqlDeliveryStore
from app.util.database import engine, sessionLocal
from app.websocket.events import publish_event
from app.workers.check_worker import run_due_monitors

logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 30


async def _expire_push_monitors(session: AsyncSession) -> None:
    now = datetime.now(UTC)
    result = await session.execute(
        select(Monitor).where(
            Monitor.monitor_type == "push",
            Monitor.is_active.is_(True),
            Monitor.current_status != "down",
            Monitor.last_checked_at.isnot(None),
        )
    )
    monitors = result.scalars().all()
    for monitor in monitors:
        last_checked_at = monitor.last_checked_at
        if isinstance(last_checked_at, datetime):
            deadline = last_checked_at + timedelta(seconds=monitor.check_interval_seconds)
            if now > deadline:
                monitor.current_status = "down"
                await publish_event(
                    monitor.organization_id,
                    "monitor.checked",
                    {
                        "monitor_id": monitor.id,
                        "status": "down",
                        "previous_status": "up",
                        "check_status": "down",
                        "response_time_ms": None,
                        "checked_at": now,
                    },
                )
    await session.commit()


async def run_scheduler() -> None:
    logger.info("Scheduler started")
    alerts = SqlDeliveryStore(engine)

    while True:
        try:
            checked = await run_due_monitors(sessionLocal, alerts=alerts)
            if checked:
                logger.info("monitors checked", extra={"count": checked})
            async with sessionLocal() as session:
                await _expire_push_monitors(session)
        except Exception:
            logger.exception("Scheduler encountered an error")

        await asyncio.sleep(POLL_INTERVAL_SECONDS)
