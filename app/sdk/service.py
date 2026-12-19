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
from app.models.monitor import Monitor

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


async def _get_or_create_sdk_monitor(
    session: AsyncSession,
    organization_id: UUID,
    project_id: UUID,
    environment: str,
    app_version: str | None,
) -> Monitor:
    """Find an existing SDK monitor for this project, or create a new one automatically."""
    from app.monitors.schemas import MonitorCreate

    # Try to find existing SDK monitor for this project
    result = await session.scalars(
        select(Monitor).where(
            Monitor.organization_id == organization_id,
            Monitor.project_id == project_id,
            Monitor.monitor_type == "sdk",
        )
    )
    monitor = result.one_or_none()

    if monitor is not None:
        return monitor

    # Derive target from project URL if available
    project = await session.get(Project, project_id)
    target = ""
    if project and project.url:
        from app.monitors.service import derive_target
        try:
            target = derive_target("sdk", project.url, None) or ""
        except Exception:
            target = ""

    # Create a new SDK monitor
    monitor = Monitor(
        id=uuid4(),
        organization_id=organization_id,
        project_id=project_id,
        name=f"SDK - {project.name if project else 'unknown'}",
        monitor_type="sdk",
        target=target or f"uptime-tracker-sdk-{project_id}",
        method="GET",
        timeout_seconds=10,
        retry_count=2,
        retry_interval_seconds=30,
        check_interval_seconds=60,
        is_active=True,
        current_status="up",
        consecutive_failures=0,
        consecutive_successes=0,
    )

    session.add(monitor)
    await session.commit()
    await session.refresh(monitor)
    return monitor


async def sdk_heartbeat(
    session: AsyncSession,
    organization_id: UUID,
    project_id: UUID,
    environment: str,
    app_version: str | None,
    instance_id: str | None,
) -> SDKHeartbeatResponse:
    """Process a SDK heartbeat: find/create monitor and store heartbeat.

    This endpoint allows the SDK to send heartbeats without needing a pre-configured
    heartbeat_url. The backend automatically creates an SDK-type monitor on first use.
    """
    # Find or create the SDK monitor for this project
    monitor = await _get_or_create_sdk_monitor(
        session=session,
        organization_id=organization_id,
        project_id=project_id,
        environment=environment,
        app_version=app_version,
    )

    # Store a heartbeat record
    from app.models.heartbeat import Heartbeat

    heartbeat = Heartbeat(
        id=uuid4(),
        monitor_id=monitor.id,
        status="up",
        checked_at=datetime.now(UTC),
        error_message=None,
    )
    session.add(heartbeat)
    await session.commit()
    await session.refresh(heartbeat)

    return SDKHeartbeatResponse(
        status="up",
        message="Heartbeat received",
        monitor_id=monitor.id,
    )


async def sdk_pair_start(
    session: AsyncSession,
    current: AuthenticatedUser,
) -> SDKPairStartResponse:
    """Start the SDK pairing flow.

    Generates a one-time code and returns a verification URL.
    The CLI opens this URL in a browser, user logs in and selects a project.
    After approval, the CLI polls pair/poll to complete the flow.
    """
    import secrets

    # Generate a one-time code
    code = secrets.token_urlsafe(16)

    # Store the code with expiration and associated data
    # For simplicity, we'll use a simple approach: store in a table or use JWT
    # Here we'll just return the code and let the CLI handle the flow

    # Build the verification URL - this should go to a page where user logs in
    # and selects project. The URL includes the code as a query parameter.
    # In production, this would be our frontend URL
    base_url = "https://uptime-tracker-1.onrender.com"
    verification_url = f"{base_url}/sdk/pair/start?code={code}"

    return SDKPairStartResponse(
        verification_url=verification_url,
        code=code,
    )


async def sdk_pair_poll(
    session: AsyncSession,
    code: str,
) -> SDKPairPollResponse:
    """Poll the pairing status.

    The CLI polls this endpoint with the code returned from pair/start.
    When the user has completed auth and selected a project, this returns
    the API key and project ID.
    """
    # TODO: Implement proper code storage and lookup
    # For now, return incomplete status
    # In a full implementation, would check if code has been consumed
    # and user has selected a project

    return SDKPairPollResponse(
        completed=False,
        error="Pairing code not yet completed. Please complete the auth flow in the browser.",
    )


async def sdk_status(
    session: AsyncSession,
    current: AuthenticatedUser,
) -> SDKPairStatus:
    """Check if SDK is connected and configured.

    Returns the current status of the SDK integration for this API key.
    """
    # Check if API key has a project associated
    from app.sdk.models import SDKEvent

    # Count events from the last 24h as an indicator of usage
    from sqlalchemy import func
    from datetime import UTC, timedelta

    one_day_ago = datetime.now(UTC) - timedelta(days=1)
    event_count = await session.scalar(
        select(func.count()).select_from(SDKEvent).where(
            SDKEvent.created_at >= one_day_ago
        )
    ) or 0

    # Get organization info
    organization_id = current.api_key.organization_id

    return SDKPairStatus(
        is_connected=event_count > 0,
        api_key_prefix="sk_live_...",
        project_name=f"Organization {organization_id}",
    )
