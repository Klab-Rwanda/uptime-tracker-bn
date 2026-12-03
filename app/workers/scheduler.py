import asyncio
import logging
import time

from app.services.notifications.sql_store import SqlDeliveryStore
from app.util.database import engine, sessionLocal
from app.util.metrics import SCHEDULER_LAST_RUN, SCHEDULER_RUN_DURATION
from app.workers.check_worker import run_due_monitors

logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 30


async def run_scheduler() -> None:
    logger.info("Scheduler started")
    alerts = SqlDeliveryStore(engine)

    while True:
        started = time.perf_counter()
        try:
            checked = await run_due_monitors(sessionLocal, alerts=alerts)
            if checked:
                logger.info("monitors checked", extra={"count": checked})
            SCHEDULER_RUN_DURATION.observe(time.perf_counter() - started)
            # Only after a round that worked: "last run" going stale means trouble
            SCHEDULER_LAST_RUN.set_to_current_time()
        except Exception:
            logger.exception("Scheduler encountered an error")

        await asyncio.sleep(POLL_INTERVAL_SECONDS)
