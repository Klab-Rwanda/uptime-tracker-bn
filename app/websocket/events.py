"""Live updates: send an event to every browser watching an organization.

Events can start in the API (someone resolved an incident) or in a worker
process (a check finished). So every event goes through Redis pub/sub on
"org:<id>:events", and the API's forwarder delivers it to the WebSocket
connections it holds. If Redis can't be reached, the event is delivered
straight to this process's connections instead.

Publishing never raises: a live update is a convenience, it must never make a
request or a check fail.
"""

import asyncio
import json
import logging
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from app.models.incident import Incident
from app.util.redis import get_redis_client
from app.websocket.manager import manager

logger = logging.getLogger(__name__)

CHANNEL_PATTERN = "org:*:events"
PUBLISH_TIMEOUT_SECONDS = 0.5


def channel_for(organization_id: UUID | str) -> str:
    return f"org:{organization_id}:events"


def _jsonable(value: Any) -> Any:
    if isinstance(value, datetime):
        value = value if value.tzinfo else value.replace(tzinfo=UTC)
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, UUID):
        return str(value)
    return value


async def publish_event(
    organization_id: UUID | str, event_type: str, data: dict[str, Any]
) -> None:
    payload = {
        "type": event_type,
        "organization_id": str(organization_id),
        "data": {key: _jsonable(value) for key, value in data.items()},
        "timestamp": _jsonable(datetime.now(UTC)),
    }
    try:
        async with asyncio.timeout(PUBLISH_TIMEOUT_SECONDS):
            await get_redis_client().publish(channel_for(organization_id), json.dumps(payload))
        return
    except Exception:  # noqa: BLE001 - any Redis problem: fall back below
        logger.debug("live update not published to Redis, delivering locally")
    try:
        await manager.broadcast_to_org(UUID(str(organization_id)), payload)
    except Exception:  # noqa: BLE001
        logger.debug("live update could not be delivered")


def incident_event_data(incident: Incident, monitor_name: str | None) -> dict[str, Any]:
    return {
        "incident_id": incident.id,
        "monitor_id": incident.monitor_id,
        "monitor_name": monitor_name,
        "title": incident.title,
        "status": incident.status,
        "started_at": incident.started_at,
        "acknowledged_at": incident.acknowledged_at,
        "resolved_at": incident.resolved_at,
    }


async def forward_events() -> None:
    """Run in the API: deliver every published event to its organization's
    connected browsers. Returns only if the subscription ends (then restarted)."""
    pubsub = get_redis_client().pubsub()
    await pubsub.psubscribe(CHANNEL_PATTERN)
    logger.info("forwarding live updates from Redis")
    try:
        async for message in pubsub.listen():
            if message.get("type") != "pmessage":
                continue
            try:
                channel = message["channel"]
                channel = channel.decode() if isinstance(channel, bytes) else str(channel)
                organization_id = UUID(channel.split(":")[1])
                payload = json.loads(message["data"])
            except (ValueError, IndexError, KeyError, TypeError):
                continue  # not one of ours
            await manager.broadcast_to_org(organization_id, payload)
    finally:
        await pubsub.aclose()
