import asyncio
import logging

from app.services.notifications.sql_store import SqlDeliveryStore
from app.util.database import engine, sessionLocal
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


async def run_scheduler() -> None:
    logger.info("Scheduler started")
    alerts = SqlDeliveryStore(engine)

    while True:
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

        await asyncio.sleep(POLL_INTERVAL_SECONDS)
