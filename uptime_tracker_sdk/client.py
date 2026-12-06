"""Async HTTP client that sends batched events to UpTimeTracker.

Events are sent in batches to the SDK ingestion endpoint. HTTP and network
errors are raised to the caller.
"""

from datetime import UTC, datetime
from traceback import format_exception
from typing import Any

import httpx

from .config import SDKConfig

MAX_BATCH_SIZE = 100


class UptimeTrackerClient:
    def __init__(self, config: SDKConfig) -> None:
        self.config = config
        self._client: httpx.AsyncClient | None = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.config.base_url,
                timeout=httpx.Timeout(10.0),
                headers={
                    "Authorization": f"Bearer {self.config.api_key}",
                    "Content-Type": "application/json",
                },
            )
        return self._client

    async def send_event(self, event: dict[str, Any]) -> None:
        """Send one event to /v1/sdk/events."""
        await self.send_events([event])

    async def send_events(self, events: list[dict[str, Any]]) -> None:
        """Send up to 100 events to /v1/sdk/events."""
        if not events:
            return
        if len(events) > MAX_BATCH_SIZE:
            raise ValueError(f"At most {MAX_BATCH_SIZE} events can be sent at once")

        serialized_events = []
        for event in events:
            serialized = {
                **event,
                "project_id": self.config.project_id,
                "environment": event.get("environment", self.config.environment),
                "app_version": event.get("app_version", self.config.app_version),
            }
            timestamp = serialized.get("timestamp")
            if timestamp is None:
                timestamp = datetime.now(UTC)
            if isinstance(timestamp, datetime):
                timestamp = timestamp.isoformat()
            serialized["timestamp"] = timestamp
            serialized_events.append(serialized)

        client = await self._get_client()
        response = await client.post(
            "/v1/sdk/events",
            json={"events": serialized_events},
        )
        response.raise_for_status()

    async def capture_exception(
        self,
        exception: BaseException,
        *,
        feature: str | None = None,
        context: dict[str, Any] | None = None,
    ) -> None:
        """Report an exception with its traceback and re-raise transport failures."""
        await self.send_event(
            {
                "event_type": "error",
                "level": "error",
                "message": str(exception) or type(exception).__name__,
                "exception_type": (
                    f"{type(exception).__module__}.{type(exception).__qualname__}"
                ),
                "stack_trace": "".join(
                    format_exception(
                        type(exception),
                        exception,
                        exception.__traceback__,
                    )
                ),
                "feature": feature,
                "context": context,
                "timestamp": datetime.now(UTC),
            }
        )

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
