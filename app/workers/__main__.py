"""Start the background workers: `python -m app.workers`.

- scheduler:       runs due monitor checks, stores heartbeats, opens/resolves
                   incidents and queues their alerts
- delivery worker: sends queued alerts (email, webhook) and retries failures
"""

import asyncio
import logging

from prometheus_client import start_http_server

from app.util.config import get_settings
from app.util.logs import setup_logging
from app.util.sentry import init_sentry
from app.workers.delivery_worker import run_delivery_worker
from app.workers.scheduler import run_scheduler

logger = logging.getLogger(__name__)


async def main() -> None:
    setup_logging()
    init_sentry(component="worker")
    logger.info("Workers starting")
    port = get_settings().worker_metrics_port
    if port:
        # Prometheus reads this process's numbers here (inside the Docker network)
        start_http_server(port)
        logger.info("worker metrics served", extra={"port": port})
    # If one loop crashes the process exits, and the container restarts it
    await asyncio.gather(run_scheduler(), run_delivery_worker())


if __name__ == "__main__":
    asyncio.run(main())
