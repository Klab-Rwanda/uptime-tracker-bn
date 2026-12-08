import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from app.services.notifications.sql_store import SqlDeliveryStore
from app.util.database import engine, sessionLocal
from app.util.metrics import SCHEDULER_LAST_RUN, SCHEDULER_RUN_DURATION
from app.util.redis import get_redis_client
from app.workers.check_worker import run_due_monitors

logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 10
SCHEDULER_LOCK_KEY = "scheduler:lock"
SCHEDULER_LOCK_TTL_MS = 25_000


@asynccontextmanager
async def _scheduler_lock() -> AsyncIterator[bool]:
    """Only one worker runs a round at a time, so no monitor is checked twice."""
    redis = get_redis_client()
    acquired = await redis.set(SCHEDULER_LOCK_KEY, "1", nx=True, px=SCHEDULER_LOCK_TTL_MS)
    try:
        yield bool(acquired)
    finally:
        if acquired:
            await redis.delete(SCHEDULER_LOCK_KEY)


async def run_scheduler() -> None:
    """Check due monitors forever. Late push monitors are handled by the worker
    itself (app/checks/push.py): a "down" heartbeat, an incident and alerts."""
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
                    SCHEDULER_RUN_DURATION.observe(time.perf_counter() - started)
                    # Only after a round this worker ran and finished: a stale
                    # "last run" means checks have stopped
                    SCHEDULER_LAST_RUN.set_to_current_time()
        except Exception:
            logger.exception("Scheduler encountered an error")

        await asyncio.sleep(POLL_INTERVAL_SECONDS)
