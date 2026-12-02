"""UpTimeTracker SDK — capture errors from your code and turn them into incidents.

Install:
    pip install uptime-tracker-sdk

Usage:
    from uptime_tracker import UptimeTracker

    uptime = UptimeTracker(
        api_key="sk_live_...",
        project_id="proj-...",
        environment="production",
        app_version="1.0.0",
    )
    uptime.install_logging_handler()
    uptime.install_exception_hook()
"""

from .client import UptimeTrackerClient
from .config import SDKConfig
from .decorator import track_feature
from .handler import SDKLogHandler
from .hook import install_exception_hook, uninstall_exception_hook

__all__ = [
    "UptimeTrackerClient",
    "SDKConfig",
    "SDKLogHandler",
    "install_exception_hook",
    "uninstall_exception_hook",
    "track_feature",
]


class UptimeTracker:
    """Main SDK entry point. Captures logs and exceptions, sends them to
    UpTimeTracker as incidents (realtime via WebSocket on the platform).
    """

    def __init__(
        self,
        api_key: str,
        project_id: str,
        *,
        environment: str = "production",
        app_version: str | None = None,
        base_url: str = "http://localhost:8000",
        flush_interval_seconds: float = 5.0,
        max_batch_size: int = 10,
    ) -> None:
        self.config = SDKConfig(
            api_key=api_key,
            project_id=project_id,
            environment=environment,
            app_version=app_version,
            base_url=base_url,
        )
        self._client = UptimeTrackerClient(self.config)
        self._flush_interval = flush_interval_seconds
        self._max_batch_size = max_batch_size
        self._queue: list[dict] = []
        self._flush_task = None
        self._started = False

    def install_logging_handler(self) -> None:
        """Attach a logging.Handler that captures logger.error / logger.exception
        and queues them for delivery to UpTimeTracker."""
        handler = SDKLogHandler(self._enqueue)
        import logging

        logging.getLogger().addHandler(handler)

    def install_exception_hook(self) -> None:
        """Install sys.excepthook so unhandled crashes are reported."""
        install_exception_hook(self._enqueue)

    def _enqueue(self, event: dict) -> None:
        self._queue.append(event)
        if len(self._queue) >= self._max_batch_size:
            self._flush_sync()
        elif not self._started:
            self._start_flush_loop()

    def _start_flush_loop(self) -> None:
        import asyncio

        self._started = True

        async def _loop():
            while True:
                await asyncio.sleep(self._flush_interval)
                await self._flush_async()

        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                loop.create_task(_loop())
            else:
                loop.run_until_complete(_loop())
        except RuntimeError:
            pass  # no event loop available; events flushed on demand

    def _flush_sync(self) -> None:
        import asyncio

        events = self._queue[:]
        self._queue.clear()
        if not events:
            return
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                loop.create_task(self._client.send_events(events))
            else:
                asyncio.run(self._client.send_events(events))
        except RuntimeError:
            pass

    async def _flush_async(self) -> None:
        events = self._queue[:]
        self._queue.clear()
        if not events:
            return
        await self._client.send_events(events)

    async def capture(
        self,
        *,
        event_type: str = "error",
        level: str = "error",
        message: str,
        exception_type: str | None = None,
        stack_trace: str | None = None,
        feature: str | None = None,
        context: dict | None = None,
    ) -> None:
        """Manually capture an event."""
        from datetime import UTC, datetime

        event = {
            "project_id": self.config.project_id,
            "environment": self.config.environment,
            "app_version": self.config.app_version,
            "event_type": event_type,
            "level": level,
            "message": message,
            "exception_type": exception_type,
            "stack_trace": stack_trace,
            "feature": feature,
            "context": context,
            "timestamp": datetime.now(UTC),
        }
        self._enqueue(event)

    async def flush(self) -> None:
        """Flush any pending events immediately."""
        await self._flush_async()

    async def aclose(self) -> None:
        await self._flush_async()
        await self._client.aclose()
