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
    SDKHeartbeatRequest,
    SDKHeartbeatResponse,
    SDKPairStartResponse,
    SDKPairPollRequest,
    SDKPairPollResponse,
    SDKPairStatus,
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


@router.post(
    "/heartbeat",
    response_model=SDKHeartbeatResponse,
    status_code=status.HTTP_200_OK,
)
async def sdk_heartbeat(
    request: SDKHeartbeatRequest,
    current: CurrentAuth,
    session: DatabaseSession,
) -> SDKHeartbeatResponse:
    """Receive a SDK heartbeat.

    This endpoint allows the SDK to send heartbeats without needing a pre-configured
    heartbeat_url. The backend automatically creates an SDK-type monitor on first use.
    The API key must have the `sdk:write` scope.
    """
    if current.api_key is None:
        raise APIError(
            401,
            "unauthenticated",
            "SDK events require an API key",
            headers={"WWW-Authenticate": "Bearer"},
        )
    require_scope(current, "sdk:write")

    organization_id: UUID = current.api_key.organization_id

    return await service.sdk_heartbeat(
        session=session,
        organization_id=organization_id,
        project_id=request.project_id,
        environment=request.environment,
        app_version=request.app_version,
        instance_id=request.instance_id,
    )


@router.post(
    "/pair/start",
    response_model=SDKPairStartResponse,
    status_code=status.HTTP_200_OK,
)
async def sdk_pair_start(
    current: CurrentAuth,
    session: DatabaseSession,
) -> SDKPairStartResponse:
    """Start the SDK pairing flow.

    Generates a one-time code and returns a verification URL.
    The CLI opens this URL in a browser, user logs in and selects a project.
    After approval, the CLI polls pair/poll to complete the flow.

    The API key must have the `sdk:write` scope.
    """
    if current.api_key is None:
        raise APIError(
            401,
            "unauthenticated",
            "SDK pairing requires an API key",
            headers={"WWW-Authenticate": "Bearer"},
        )
    require_scope(current, "sdk:write")

    return await service.sdk_pair_start(
        session=session,
        current=current,
    )


@router.post(
    "/pair/poll",
    response_model=SDKPairPollResponse,
    status_code=status.HTTP_200_OK,
)
async def sdk_pair_poll(
    request: SDKPairPollRequest,
    session: DatabaseSession,
) -> SDKPairPollResponse:
    """Poll the SDK pairing status.

    The CLI polls this endpoint with the code returned from pair/start.
    When the user has completed auth and selected a project, this returns
    the API key and project ID.

    The code is a one-time-use token generated during the pair/start call.
    """
    # TODO: Implement proper code verification and completion tracking
    # For now, always return not completed - the CLI should handle the browser flow
    # and consider the pairing complete when the user successfully logs in and
    # the .env values are written.

    return await service.sdk_pair_poll(
        session=session,
        code=request.code,
    )


@router.get(
    "/pair/status",
    response_model=SDKPairStatus,
    status_code=status.HTTP_200_OK,
)
async def sdk_pair_status(
    current: CurrentAuth,
    session: DatabaseSession,
) -> SDKPairStatus:
    """Check if SDK is connected and configured.

    Returns the current status of the SDK integration for this API key.
    Useful for CLIs and dashboards to show whether the init flow has been completed.
    """
    if current.api_key is None:
        raise APIError(
            401,
            "unauthenticated",
            "SDK status requires an API key",
            headers={"WWW-Authenticate": "Bearer"},
        )
    require_scope(current, "sdk:write")

    return await service.sdk_status(
        session=session,
        current=current,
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
