from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.api_key_access import require_scope
from app.auth.dependencies import AuthenticatedUser, get_current_auth, scoped
from app.auth.errors import APIError
from app.incidents.dependencies import get_alert_store
from app.projects.models import Project
from app.sdk import service
from app.sdk.schemas import (
    SDKEventBatchEnvelope,
    SDKEventBatchRequest,
    SDKEventLogEnvelope,
    SDKEventLogListEnvelope,
    SDKEventLogListMeta,
    SDKEventResponse,
)
from app.services.notifications.delivery import DeliveryStore
from app.util.database import get_db_session

router = APIRouter(prefix="/v1/sdk", tags=["sdk"])

DatabaseSession = Annotated[AsyncSession, Depends(get_db_session)]
CurrentAuth = Annotated[AuthenticatedUser, Depends(get_current_auth)]
ProjectsRead = Annotated[AuthenticatedUser, Depends(scoped("projects:read"))]
AlertStore = Annotated[DeliveryStore, Depends(get_alert_store)]


@router.post(
    "/events",
    response_model=SDKEventBatchEnvelope,
    status_code=status.HTTP_200_OK,
)
async def ingest_sdk_events(
    request: SDKEventBatchRequest,
    current: CurrentAuth,
    session: DatabaseSession,
    alerts: AlertStore,
) -> SDKEventBatchEnvelope:
    if current.api_key is None:
        raise APIError(
            401,
            "unauthenticated",
            "SDK events require an API key",
            headers={"WWW-Authenticate": "Bearer"},
        )
    require_scope(current, "sdk:write")

    organization_id: UUID = current.api_key.organization_id
    project_ids = {event.project_id for event in request.events}
    owned_project_ids = set(
        await session.scalars(
            select(Project.id).where(
                Project.organization_id == organization_id,
                Project.id.in_(project_ids),
            )
        )
    )
    if owned_project_ids != project_ids:
        raise APIError(404, "project_not_found", "Project not found")

    results = []
    for event in request.events:
        result = await service.ingest_event(
            session,
            organization_id=organization_id,
            project_id=event.project_id,
            environment=event.environment,
            app_version=event.app_version,
            event_type=event.event_type,
            level=event.level,
            message=event.message,
            exception_type=event.exception_type,
            stack_trace=event.stack_trace,
            feature=event.feature,
            context=event.context,
            timestamp=event.timestamp,
            alerts=alerts,
        )
        results.append(SDKEventResponse(**result))

    return SDKEventBatchEnvelope(data=results)


@router.get("/events", response_model=SDKEventLogListEnvelope)
async def list_sdk_events(
    current: ProjectsRead,
    session: DatabaseSession,
    project_id: Annotated[UUID | None, Query(description="Filter logs by project")] = None,
    organization_id: Annotated[
        UUID | None, Query(description="Filter logs by organization")
    ] = None,
    incident_id: Annotated[
        UUID | None, Query(description="Filter logs linked to an incident")
    ] = None,
    level: Annotated[
        str | None, Query(description="Filter by level (info, warning, error, critical)")
    ] = None,
    event_type: Annotated[
        str | None, Query(description="Filter by event_type")
    ] = None,
    environment: Annotated[
        str | None, Query(description="Filter by environment (e.g. production)")
    ] = None,
    since: Annotated[datetime | None, Query(description="Only events at or after this time")] = None,
    until: Annotated[datetime | None, Query(description="Only events before this time")] = None,
    cursor: Annotated[str | None, Query(description="Pagination cursor")] = None,
    limit: Annotated[
        int, Query(ge=1, le=service.MAX_LOG_LIMIT)
    ] = service.DEFAULT_LOG_LIMIT,
) -> SDKEventLogListEnvelope:
    events, next_cursor = await service.list_sdk_events(
        session,
        current=current,
        organization_id=organization_id,
        project_id=project_id,
        incident_id=incident_id,
        level=level,
        event_type=event_type,
        environment=environment,
        since=since,
        until=until,
        cursor=cursor,
        limit=limit,
    )
    return SDKEventLogListEnvelope(
        data=events,
        meta=SDKEventLogListMeta(next_cursor=next_cursor),
    )


@router.get("/events/{event_id}", response_model=SDKEventLogEnvelope)
async def get_sdk_event(
    event_id: UUID,
    current: ProjectsRead,
    session: DatabaseSession,
) -> SDKEventLogEnvelope:
    event = await service.get_sdk_event(
        session,
        event_id=event_id,
        current=current,
    )
    return SDKEventLogEnvelope(data=event)
