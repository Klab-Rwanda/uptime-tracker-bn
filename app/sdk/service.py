import base64
import json
import logging
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import AuthenticatedUser
from app.auth.errors import APIError
from app.incidents.alerts import AlertEvent, enqueue_sdk_incident_alert
from app.incidents.service import resolve_incident
from app.models.incident import Incident, IncidentEvent
from app.organizations.service import _get_org_membership
from app.projects.models import Project
from app.sdk.models import SDKEvent
from app.sdk.schemas import SDKEventLogResponse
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
DEFAULT_LOG_LIMIT = 50
MAX_LOG_LIMIT = 200

ERROR_TYPES = ("error", "exception", "critical")
ERROR_LEVELS = ("error", "critical")


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _encode_context(context: dict[str, Any] | None) -> str | None:
    if context is None:
        return None
    return json.dumps(context, default=str)


def _decode_context(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except ValueError:
        return None


def _encode_cursor(event: SDKEvent) -> str:
    raw = json.dumps({"t": _aware(event.occurred_at).isoformat(), "id": str(event.id)})
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode()))
        return _aware(datetime.fromisoformat(data["t"])), UUID(data["id"])
    except (ValueError, KeyError, TypeError) as exc:
        raise APIError(422, "validation_error", "The cursor is not valid") from exc


def to_log_response(event: SDKEvent) -> SDKEventLogResponse:
    return SDKEventLogResponse(
        id=event.id,
        organization_id=event.organization_id,
        project_id=event.project_id,
        incident_id=event.incident_id,
        environment=event.environment,
        app_version=event.app_version,
        event_type=event.event_type,
        level=event.level,
        message=event.message,
        exception_type=event.exception_type,
        stack_trace=event.stack_trace,
        feature=event.feature,
        context=_decode_context(event.context),
        timestamp=_aware(event.occurred_at),
        created_at=_aware(event.created_at),
    )


def _build_sdk_event(
    *,
    organization_id: UUID,
    project_id: UUID,
    incident_id: UUID | None,
    environment: str,
    app_version: str | None,
    event_type: str,
    level: str,
    message: str,
    exception_type: str | None,
    stack_trace: str | None,
    feature: str | None,
    context: dict[str, Any] | None,
    timestamp: datetime,
) -> SDKEvent:
    return SDKEvent(
        organization_id=organization_id,
        project_id=project_id,
        incident_id=incident_id,
        environment=environment,
        app_version=app_version,
        event_type=event_type,
        level=level,
        message=message,
        exception_type=exception_type,
        stack_trace=stack_trace,
        feature=feature,
        context=_encode_context(context),
        occurred_at=_aware(timestamp),
    )


async def _find_active_project_incident(
    session: AsyncSession, project_id: UUID
) -> Incident | None:
    return await session.scalar(
        select(Incident).where(
            Incident.project_id == project_id,
            Incident.monitor_id.is_(None),
            Incident.status != IncidentStatus.RESOLVED.value,
        )
    )


async def ingest_event(
    session: AsyncSession,
    *,
    organization_id: UUID,
    project_id: UUID,
    event_type: str,
    level: str,
    message: str,
    environment: str = "production",
    app_version: str | None = None,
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

    occurred_at = _aware(timestamp)
    existing = await _find_active_project_incident(session, project_id)

    if event_type in ERROR_TYPES and level in ERROR_LEVELS:
        if existing is not None:
            sdk_event = _build_sdk_event(
                organization_id=organization_id,
                project_id=project_id,
                incident_id=existing.id,
                environment=environment,
                app_version=app_version,
                event_type=event_type,
                level=level,
                message=message,
                exception_type=exception_type,
                stack_trace=stack_trace,
                feature=feature,
                context=context,
                timestamp=occurred_at,
            )
            session.add(sdk_event)
            await session.commit()
            await session.refresh(sdk_event)
            if alerts is not None:
                await enqueue_sdk_incident_alert(
                    session, alerts, existing, project, AlertEvent.OPENED
                )
            return {
                "action": "none",
                "incident_id": existing.id,
                "event_id": sdk_event.id,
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
            started_at=occurred_at,
        )
        incident.events.append(
            IncidentEvent(
                event_type=IncidentEventType.OPENED.value,
                message=cause,
                created_at=occurred_at,
            )
        )
        session.add(incident)
        try:
            await session.flush()
        except IntegrityError:
            await session.rollback()
            existing = await _find_active_project_incident(session, project_id)
            if existing is None:
                raise
            await session.refresh(project)
            sdk_event = _build_sdk_event(
                organization_id=organization_id,
                project_id=project_id,
                incident_id=existing.id,
                environment=environment,
                app_version=app_version,
                event_type=event_type,
                level=level,
                message=message,
                exception_type=exception_type,
                stack_trace=stack_trace,
                feature=feature,
                context=context,
                timestamp=occurred_at,
            )
            session.add(sdk_event)
            await session.commit()
            await session.refresh(sdk_event)
            if alerts is not None:
                await enqueue_sdk_incident_alert(
                    session, alerts, existing, project, AlertEvent.OPENED
                )
            return {
                "action": "none",
                "incident_id": existing.id,
                "event_id": sdk_event.id,
                "message": "Incident already open for this project",
            }

        sdk_event = _build_sdk_event(
            organization_id=organization_id,
            project_id=project_id,
            incident_id=incident.id,
            environment=environment,
            app_version=app_version,
            event_type=event_type,
            level=level,
            message=message,
            exception_type=exception_type,
            stack_trace=stack_trace,
            feature=feature,
            context=context,
            timestamp=occurred_at,
        )
        session.add(sdk_event)
        await session.commit()
        await session.refresh(incident)
        await session.refresh(sdk_event)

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
                "event_id": str(sdk_event.id),
                "project_id": str(project_id),
                "organization_id": str(organization_id),
                "feature": feature,
            },
        )
        return {
            "action": "opened",
            "incident_id": incident.id,
            "event_id": sdk_event.id,
            "message": f"Incident opened: {incident.title}",
        }

    if event_type == "resolved" and existing is not None:
        existing_id = existing.id
        project_name = project.name
        try:
            incident = await resolve_incident(
                session,
                existing_id,
                resolved_at=occurred_at,
                message="Recovered via SDK event",
            )
        except InvalidIncidentTransition:
            sdk_event = _build_sdk_event(
                organization_id=organization_id,
                project_id=project_id,
                incident_id=existing_id,
                environment=environment,
                app_version=app_version,
                event_type=event_type,
                level=level,
                message=message,
                exception_type=exception_type,
                stack_trace=stack_trace,
                feature=feature,
                context=context,
                timestamp=occurred_at,
            )
            session.add(sdk_event)
            await session.commit()
            await session.refresh(sdk_event)
            return {
                "action": "none",
                "incident_id": existing_id,
                "event_id": sdk_event.id,
                "message": "Incident was already resolved",
            }

        sdk_event = _build_sdk_event(
            organization_id=organization_id,
            project_id=project_id,
            incident_id=incident.id,
            environment=environment,
            app_version=app_version,
            event_type=event_type,
            level=level,
            message=message,
            exception_type=exception_type,
            stack_trace=stack_trace,
            feature=feature,
            context=context,
            timestamp=occurred_at,
        )
        session.add(sdk_event)
        await session.commit()
        await session.refresh(sdk_event)
        await session.refresh(project)

        if alerts is not None:
            await enqueue_sdk_incident_alert(
                session, alerts, incident, project, AlertEvent.RESOLVED
            )
        await publish_event(
            organization_id,
            "incident.resolved",
            incident_event_data(incident, project_name),
        )
        return {
            "action": "resolved",
            "incident_id": incident.id,
            "event_id": sdk_event.id,
            "message": "Incident resolved",
        }

    sdk_event = _build_sdk_event(
        organization_id=organization_id,
        project_id=project_id,
        incident_id=None,
        environment=environment,
        app_version=app_version,
        event_type=event_type,
        level=level,
        message=message,
        exception_type=exception_type,
        stack_trace=stack_trace,
        feature=feature,
        context=context,
        timestamp=occurred_at,
    )
    session.add(sdk_event)
    await session.commit()
    await session.refresh(sdk_event)
    return {
        "action": "none",
        "incident_id": existing.id if existing else None,
        "event_id": sdk_event.id,
        "message": "Event recorded",
    }


async def _require_org_access_for_project(
    session: AsyncSession, project_id: UUID, current: AuthenticatedUser
) -> Project:
    project = await session.get(Project, project_id)
    not_found = APIError(404, "project_not_found", "Project not found")
    if project is None:
        raise not_found
    try:
        await _get_org_membership(
            session, organization_id=project.organization_id, user_id=current.user.id
        )
    except APIError as exc:
        if exc.status_code == 404:
            raise not_found from None
        raise
    return project


async def _require_org_access_for_incident(
    session: AsyncSession, incident_id: UUID, current: AuthenticatedUser
) -> Incident:
    incident = await session.get(Incident, incident_id)
    not_found = APIError(404, "incident_not_found", "Incident not found")
    if incident is None:
        raise not_found
    try:
        await _get_org_membership(
            session, organization_id=incident.organization_id, user_id=current.user.id
        )
    except APIError as exc:
        if exc.status_code == 404:
            raise not_found from None
        raise
    return incident


async def list_sdk_events(
    session: AsyncSession,
    *,
    current: AuthenticatedUser,
    organization_id: UUID | None = None,
    project_id: UUID | None = None,
    incident_id: UUID | None = None,
    level: str | None = None,
    event_type: str | None = None,
    environment: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    cursor: str | None = None,
    limit: int = DEFAULT_LOG_LIMIT,
) -> tuple[list[SDKEventLogResponse], str | None]:
    position = _decode_cursor(cursor) if cursor else None

    if project_id is not None:
        project = await _require_org_access_for_project(session, project_id, current)
        if organization_id is not None and project.organization_id != organization_id:
            raise APIError(404, "project_not_found", "Project not found")
    elif incident_id is not None:
        incident = await _require_org_access_for_incident(session, incident_id, current)
        if organization_id is not None and incident.organization_id != organization_id:
            raise APIError(404, "incident_not_found", "Incident not found")
    elif organization_id is not None:
        await _get_org_membership(
            session, organization_id=organization_id, user_id=current.user.id
        )
    else:
        raise APIError(
            422,
            "validation_error",
            "Provide project_id, organization_id, or incident_id",
        )

    stmt = select(SDKEvent)
    if organization_id is not None:
        stmt = stmt.where(SDKEvent.organization_id == organization_id)
    if project_id is not None:
        stmt = stmt.where(SDKEvent.project_id == project_id)
    if incident_id is not None:
        stmt = stmt.where(SDKEvent.incident_id == incident_id)
    if level is not None:
        stmt = stmt.where(SDKEvent.level == level.strip().lower())
    if event_type is not None:
        stmt = stmt.where(SDKEvent.event_type == event_type.strip().lower())
    if environment is not None:
        stmt = stmt.where(SDKEvent.environment == environment.strip())
    if since is not None:
        stmt = stmt.where(SDKEvent.occurred_at >= _aware(since))
    if until is not None:
        stmt = stmt.where(SDKEvent.occurred_at < _aware(until))
    if position is not None:
        occurred_at, last_id = position
        stmt = stmt.where(
            or_(
                SDKEvent.occurred_at < occurred_at,
                and_(SDKEvent.occurred_at == occurred_at, SDKEvent.id < last_id),
            )
        )

    bounded_limit = max(1, min(limit, MAX_LOG_LIMIT))
    rows = list(
        (
            await session.scalars(
                stmt.order_by(SDKEvent.occurred_at.desc(), SDKEvent.id.desc()).limit(
                    bounded_limit + 1
                )
            )
        ).all()
    )
    page = rows[:bounded_limit]
    next_cursor = _encode_cursor(page[-1]) if len(rows) > bounded_limit else None
    return [to_log_response(item) for item in page], next_cursor


async def get_sdk_event(
    session: AsyncSession,
    *,
    event_id: UUID,
    current: AuthenticatedUser,
) -> SDKEventLogResponse:
    event = await session.get(SDKEvent, event_id)
    not_found = APIError(404, "sdk_event_not_found", "SDK event not found")
    if event is None:
        raise not_found
    try:
        await _get_org_membership(
            session, organization_id=event.organization_id, user_id=current.user.id
        )
    except APIError as exc:
        if exc.status_code == 404:
            raise not_found from None
        raise
    return to_log_response(event)
