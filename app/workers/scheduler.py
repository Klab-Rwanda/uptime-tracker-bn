import asyncio
import logging

from app.services.notifications.sql_store import SqlDeliveryStore
from app.util.database import engine, sessionLocal
from app.workers.check_worker import run_due_monitors

logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 30


async def run_scheduler() -> None:
    logger.info("Scheduler started")
    alerts = SqlDeliveryStore(engine)  

    while True:
        try:
           
            checked = await run_due_monitors(sessionLocal, alerts=alerts)
            if checked:
                logger.info("monitors checked", extra={"count": checked})
        except Exception:
            logger.exception("Scheduler encountered an error")

        await asyncio.sleep(POLL_INTERVAL_SECONDS)
