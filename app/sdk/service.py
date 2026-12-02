"""Ingest SDK error events and turn them into incidents.

SDK-detected incidents are attributed to a project but may not have a
corresponding external monitor, so monitor_id is None and project_id links
the incident to a project within the organization.
"""

import logging
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.errors import APIError
from app.incidents.service import resolve_incident
from app.models.incident import Incident, IncidentEvent
from app.projects.models import Project
from app.services.incident_logic import IncidentEventType, IncidentStatus
from app.websocket.events import incident_event_data, publish_event

logger = logging.getLogger(__name__)

MAX_TITLE_LENGTH = 255
MAX_CAUSE_LENGTH = 200

ERROR_TYPES = ("error", "exception", "critical")
ERROR_LEVELS = ("error", "critical")


async def ingest_event(
    session: AsyncSession,
    *,
    organization_id: UUID,
    project_id: UUID,
    event_type: str,
    level: str,
    message: str,
    exception_type: str | None = None,
    stack_trace: str | None = None,
    feature: str | None = None,
    context: dict[str, Any] | None = None,
    timestamp: datetime | None = None,
) -> dict[str, Any]:
    """Ingest an SDK error event and open/resolve an incident if needed.

    Returns a dict with keys: action, incident_id, message.
    """
    now = timestamp or datetime.now(UTC)

    # Validate the project belongs to this organization
    project = await session.get(Project, project_id)
    if project is None or project.organization_id != organization_id:
        raise APIError(404, "project_not_found", "Project not found")

    # Check for an existing unresolved incident for this project
    existing = await session.scalar(
        select(Incident).where(
            Incident.project_id == project_id,
            Incident.status != IncidentStatus.RESOLVED.value,
        )
    )

    is_error = event_type in ERROR_TYPES and level in ERROR_LEVELS
    is_resolved = event_type == "resolved"

    if is_error:
        if existing is None:
            title = f"{feature or project.name} is failing"[:MAX_TITLE_LENGTH]
            cause = (message or exception_type or "SDK-detected error")[:MAX_CAUSE_LENGTH]

            incident = Incident(
                organization_id=organization_id,
                monitor_id=None,
                project_id=project_id,
                status=IncidentStatus.OPEN.value,
                title=title,
                cause=cause,
                started_at=now,
            )
            incident.events.append(
                IncidentEvent(
                    event_type=IncidentEventType.OPENED.value,
                    message=cause,
                    created_at=now,
                )
            )
            session.add(incident)
            await session.commit()
            await session.refresh(incident)

            # Broadcast realtime via WebSocket — no page refresh needed
            await publish_event(
                organization_id,
                "incident.opened",
                incident_event_data(incident, project.name),
            )

            logger.info(
                "SDK incident opened",
                extra={
                    "incident_id": str(incident.id),
                    "project_id": str(project_id),
                    "organization_id": str(organization_id),
                    "feature": feature,
                },
            )

            return {
                "action": "opened",
                "incident_id": incident.id,
                "message": f"Incident opened: {title}",
            }

        return {
            "action": "none",
            "incident_id": existing.id,
            "message": "Incident already open for this project",
        }

    if is_resolved:
        if existing is not None:
            try:
                incident = await resolve_incident(
                    session,
                    existing.id,
                    resolved_at=now,
                    message="Recovered via SDK event",
                )
                await publish_event(
                    organization_id,
                    "incident.resolved",
                    incident_event_data(incident, project.name),
                )
                return {
                    "action": "resolved",
                    "incident_id": incident.id,
                    "message": "Incident resolved",
                }
            except Exception:
                await session.rollback()
                raise

    return {
        "action": "none",
        "incident_id": existing.id if existing else None,
        "message": "No incident action needed",
    }
