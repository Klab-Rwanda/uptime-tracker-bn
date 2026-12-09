import logging
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.errors import APIError
from app.incidents.alerts import AlertEvent, enqueue_sdk_incident_alert
from app.incidents.service import resolve_incident
from app.models.incident import Incident, IncidentEvent
from app.projects.models import Project
from app.services.incident_logic import (
    IncidentEventType,
    IncidentStatus,
    InvalidIncidentTransition,
)
from app.services.notifications.delivery import DeliveryStore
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
    timestamp: datetime,
    alerts: DeliveryStore | None = None,
) -> dict[str, Any]:
    project = await session.scalar(
        select(Project).where(
            Project.id == project_id,
            Project.organization_id == organization_id,
        )
    )
    if project is None:
        raise APIError(404, "project_not_found", "Project not found")

    existing = await session.scalar(
        select(Incident).where(
            Incident.project_id == project_id,
            Incident.monitor_id.is_(None),
            Incident.status != IncidentStatus.RESOLVED.value,
        )
    )

    if event_type in ERROR_TYPES and level in ERROR_LEVELS:
        if existing is not None:
            if alerts is not None:
                await enqueue_sdk_incident_alert(
                    session, alerts, existing, project, AlertEvent.OPENED
                )
            return {
                "action": "none",
                "incident_id": existing.id,
                "message": "Incident already open for this project",
            }

        cause = (message or exception_type or "SDK-detected error")[:MAX_CAUSE_LENGTH]
        incident = Incident(
            organization_id=organization_id,
            monitor_id=None,
            project_id=project_id,
            status=IncidentStatus.OPEN.value,
            title=f"{feature or project.name} is failing"[:MAX_TITLE_LENGTH],
            cause=cause,
            started_at=timestamp,
        )
        incident.events.append(
            IncidentEvent(
                event_type=IncidentEventType.OPENED.value,
                message=cause,
                created_at=timestamp,
            )
        )
        session.add(incident)
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            existing = await session.scalar(
                select(Incident).where(
                    Incident.project_id == project_id,
                    Incident.monitor_id.is_(None),
                    Incident.status != IncidentStatus.RESOLVED.value,
                )
            )
            if existing is None:
                raise
            await session.refresh(project)
            if alerts is not None:
                await enqueue_sdk_incident_alert(
                    session, alerts, existing, project, AlertEvent.OPENED
                )
            return {
                "action": "none",
                "incident_id": existing.id,
                "message": "Incident already open for this project",
            }

        await session.refresh(incident)
        if alerts is not None:
            await enqueue_sdk_incident_alert(
                session, alerts, incident, project, AlertEvent.OPENED
            )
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
            "message": f"Incident opened: {incident.title}",
        }

    if event_type == "resolved" and existing is not None:
        try:
            incident = await resolve_incident(
                session,
                existing.id,
                resolved_at=timestamp,
                message="Recovered via SDK event",
            )
        except InvalidIncidentTransition:
            return {
                "action": "none",
                "incident_id": existing.id,
                "message": "Incident was already resolved",
            }
        if alerts is not None:
            await enqueue_sdk_incident_alert(
                session, alerts, incident, project, AlertEvent.RESOLVED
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

    return {
        "action": "none",
        "incident_id": existing.id if existing else None,
        "message": "No incident action needed",
    }
