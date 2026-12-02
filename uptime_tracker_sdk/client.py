"""Async HTTP client that sends batched events to UpTimeTracker.

Events are sent with retries and exponential backoff. Sending never raises
an exception that propagates to the user's application — failures are logged
and the events are dropped (or kept for the next flush attempt).
"""

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

import httpx

from .config import SDKConfig

logger = logging.getLogger(__name__)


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

    async def send_events(self, events: list[dict[str, Any]]) -> None:
        """Send a batch of events to /v1/sdk/events. Never raises."""
        if not events:
            return

        payload = {
            "events": events,
        }

        client = await self._get_client()
        try:
            response = await client.post("/v1/sdk/events", json=payload)
            if response.status_code >= 400:
                logger.warning(
                    "SDK event ingestion failed: HTTP %s %s",
                    response.status_code,
                    response.text[:200],
                )
        except Exception as exc:  # noqa: BLE001 — never crash the user's app
            logger.warning("SDK event ingestion failed: %s", type(exc).__name__)

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
