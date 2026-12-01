"""Run the background workers inside the API process (RUN_WORKERS_IN_API=true).

For hosting where a separate worker service isn't available, such as Render's
free plan. It is the same code as `python -m app.workers`, started as tasks next
to the API.

Only safe with ONE API process: two would each check every monitor. A separate
worker service is the better setup once one is available.
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from app.workers.delivery_worker import run_delivery_worker
from app.workers.scheduler import run_scheduler

logger = logging.getLogger(__name__)

RESTART_DELAY_SECONDS = 30.0


async def keep_running(
    name: str, run: Callable[[], Awaitable[None]], *, delay: float = RESTART_DELAY_SECONDS
) -> None:
    """Run a worker loop forever. A crash is logged and the loop restarted
    after `delay`, so it can never take the API down with it."""
    while True:
        try:
            await run()
            logger.warning("background worker stopped, restarting", extra={"worker": name})
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("background worker crashed, restarting", extra={"worker": name})
        await asyncio.sleep(delay)


@asynccontextmanager
async def workers_in_background(
    workers: dict[str, Callable[[], Awaitable[None]]] | None = None,
    *,
    announce: bool = True,
) -> AsyncIterator[list[asyncio.Task[None]]]:
    """Start the workers for as long as the `async with` block runs."""
    workers = workers or {"scheduler": run_scheduler, "delivery": run_delivery_worker}
    tasks = [
        asyncio.create_task(keep_running(name, run), name=f"worker:{name}")
        for name, run in workers.items()
    ]
    if announce:
        logger.warning(
            "Workers are running inside the API process: run only ONE API instance",
            extra={"workers": list(workers)},
        )
    try:
        yield tasks
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        logger.info("background workers stopped")
