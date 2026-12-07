import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.monitor import Monitor
from app.services.notifications.sql_store import SqlDeliveryStore
from app.util.database import engine, sessionLocal
from app.util.metrics import SCHEDULER_LAST_RUN, SCHEDULER_RUN_DURATION
from app.util.redis import get_redis_client
from app.websocket.events import publish_event
from app.workers.check_worker import run_due_monitors

logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 30
SCHEDULER_LOCK_KEY = "scheduler:lock"
SCHEDULER_LOCK_TTL_MS = 25_000


@asynccontextmanager
async def _scheduler_lock() -> AsyncIterator[bool]:
    redis = get_redis_client()
    acquired = await redis.set(SCHEDULER_LOCK_KEY, "1", nx=True, px=SCHEDULER_LOCK_TTL_MS)
    try:
        yield bool(acquired)
    finally:
        if acquired:
            await redis.delete(SCHEDULER_LOCK_KEY)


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
        started = time.perf_counter()
        try:
            async with _scheduler_lock() as acquired:
                if acquired:
                    checked = await run_due_monitors(sessionLocal, alerts=alerts)
                    if checked:
                        logger.info("monitors checked", extra={"count": checked})
                    async with sessionLocal() as session:
                        await _expire_push_monitors(session)
        except Exception:
            logger.exception("Scheduler encountered an error")
        else:
            SCHEDULER_LAST_RUN.set_to_current_time()
            SCHEDULER_RUN_DURATION.observe(time.perf_counter() - started)

        await asyncio.sleep(POLL_INTERVAL_SECONDS)
