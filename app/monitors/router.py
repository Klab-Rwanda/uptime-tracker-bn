from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import AuthenticatedUser, scoped
from app.models.monitor import Monitor
from app.monitors import service
from app.monitors.schemas import (
    MonitorBatchCreate,
    MonitorBatchEnvelope,
    MonitorCreate,
    MonitorEnvelope,
    MonitorListEnvelope,
    MonitorResponse,
    MonitorStatsEnvelope,
    MonitorStatusEnvelope,
    MonitorStatusResponse,
    MonitorTestEnvelope,
    MonitorUpdate,
    StatusValuesEnvelope,
    StatusValuesResponse,
)
from app.util.database import get_db_session
from app.websocket.events import publish_event

router = APIRouter(prefix="/v1/monitors", tags=["monitors"])

DatabaseSession = Annotated[AsyncSession, Depends(get_db_session)]
MonitorsRead = Annotated[AuthenticatedUser, Depends(scoped("monitors:read"))]
MonitorsWrite = Annotated[AuthenticatedUser, Depends(scoped("monitors:write"))]


async def _announce(monitor: Monitor, action: str) -> None:
    """Live update for browsers watching this organization."""
    await publish_event(
        monitor.organization_id,
        "monitor.changed",
        {
            "monitor_id": monitor.id,
            "action": action,
            "status": monitor.current_status,
            "is_active": monitor.is_active,
        },
    )


def _monitor_response(http_request: Request, monitor: Monitor) -> MonitorResponse:
    heartbeat_url = (
        str(http_request.url_for("push_post", token=monitor.push_token))
        if monitor.push_token
        else None
    )
    return service.to_monitor_response(monitor, heartbeat_url=heartbeat_url)


@router.get("/stats", response_model=MonitorStatsEnvelope)
async def get_monitor_stats(
    organization_id: Annotated[UUID, Query(description="Organization ID")],
    current: MonitorsRead,
    session: DatabaseSession,
) -> MonitorStatsEnvelope:
    stats = await service.get_monitor_stats(
        session,
        organization_id=organization_id,
        current=current,
    )
    return MonitorStatsEnvelope(data=stats)


@router.get("/status-values", response_model=StatusValuesEnvelope)
async def get_status_values() -> StatusValuesEnvelope:
    return StatusValuesEnvelope(
        data=StatusValuesResponse(
            values=["up", "down", "pending", "paused", "maintenance"],
            labels={
                "up": "Online",
                "down": "Down",
                "pending": "Pending",
                "paused": "Paused",
                "maintenance": "Maintenance",
            },
        )
    )


@router.post(
    "",
    response_model=MonitorEnvelope,
    status_code=status.HTTP_201_CREATED,
)
async def create_monitor(
    request: MonitorCreate,
    current: MonitorsWrite,
    session: DatabaseSession,
    http_request: Request,
) -> MonitorEnvelope:
    monitor = await service.create_monitor(
        session,
        data=request,
        current=current,
    )
    await _announce(monitor, "created")
    return MonitorEnvelope(data=_monitor_response(http_request, monitor))


@router.post(
    "/batch",
    response_model=MonitorBatchEnvelope,
    status_code=status.HTTP_201_CREATED,
)
async def create_monitors_batch(
    request: MonitorBatchCreate,
    current: MonitorsWrite,
    session: DatabaseSession,
    http_request: Request,
) -> MonitorBatchEnvelope:
    """Create one monitor per selected type for a project, in one transaction:
    if any of them is invalid, none is created. Targets come from the project's
    URL (host:port for tcp). "push"/"sdk" monitors return their push_token and
    push_path; the app calls that path to report heartbeats."""
    monitors = await service.create_monitors_batch(session, data=request, current=current)
    for monitor in monitors:
        await _announce(monitor, "created")
    return MonitorBatchEnvelope(
        data=[_monitor_response(http_request, monitor) for monitor in monitors]
    )


@router.get("", response_model=MonitorListEnvelope)
async def list_monitors(
    organization_id: Annotated[UUID, Query(description="Organization ID to filter monitors")],
    current: MonitorsRead,
    session: DatabaseSession,
    http_request: Request,
    project_id: Annotated[UUID | None, Query(description="Project ID to filter monitors")] = None,
    status: Annotated[str | None, Query(description="Status to filter monitors (e.g. pending, up, down, paused)")] = None,
    type: Annotated[str | None, Query(description="Monitor type to filter (e.g. http, tcp, dns, push)")] = None,
) -> MonitorListEnvelope:
    monitors = await service.list_monitors(
        session,
        organization_id=organization_id,
        project_id=project_id,
        status=status,
        monitor_type=type,
        current=current,
    )
    return MonitorListEnvelope(
        data=[_monitor_response(http_request, monitor) for monitor in monitors]
    )


@router.get("/{monitor_id}", response_model=MonitorEnvelope)
async def get_monitor(
    monitor_id: UUID,
    current: MonitorsRead,
    session: DatabaseSession,
    http_request: Request,
) -> MonitorEnvelope:
    monitor = await service.get_monitor(
        session,
        monitor_id=monitor_id,
        current=current,
    )
    return MonitorEnvelope(data=_monitor_response(http_request, monitor))


@router.patch("/{monitor_id}", response_model=MonitorEnvelope)
async def update_monitor(
    monitor_id: UUID,
    request: MonitorUpdate,
    current: MonitorsWrite,
    session: DatabaseSession,
    http_request: Request,
) -> MonitorEnvelope:
    monitor = await service.update_monitor(
        session,
        monitor_id=monitor_id,
        data=request,
        current=current,
    )
    await _announce(monitor, "updated")
    return MonitorEnvelope(data=_monitor_response(http_request, monitor))


@router.delete("/{monitor_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_monitor(
    monitor_id: UUID,
    current: MonitorsWrite,
    session: DatabaseSession,
) -> Response:
    existing = await session.get(Monitor, monitor_id)
    organization_id = existing.organization_id if existing else None
    await service.delete_monitor(
        session,
        monitor_id=monitor_id,
        current=current,
    )
    if organization_id is not None:
        await publish_event(organization_id, "monitor.deleted", {"monitor_id": monitor_id})
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{monitor_id}/pause", response_model=MonitorStatusEnvelope)
async def pause_monitor(
    monitor_id: UUID,
    current: MonitorsWrite,
    session: DatabaseSession,
) -> MonitorStatusEnvelope:
    monitor = await service.pause_monitor(
        session,
        monitor_id=monitor_id,
        current=current,
    )
    await _announce(monitor, "paused")
    return MonitorStatusEnvelope(
        data=MonitorStatusResponse(
            id=monitor.id,
            status=monitor.current_status,
            is_active=monitor.is_active,
        )
    )


@router.post("/{monitor_id}/resume", response_model=MonitorStatusEnvelope)
async def resume_monitor(
    monitor_id: UUID,
    current: MonitorsWrite,
    session: DatabaseSession,
) -> MonitorStatusEnvelope:
    monitor = await service.resume_monitor(
        session,
        monitor_id=monitor_id,
        current=current,
    )
    await _announce(monitor, "resumed")
    return MonitorStatusEnvelope(
        data=MonitorStatusResponse(
            id=monitor.id,
            status=monitor.current_status,
            is_active=monitor.is_active,
        )
    )


@router.post("/{monitor_id}/test", response_model=MonitorTestEnvelope)
async def test_monitor(
    monitor_id: UUID,
    current: MonitorsWrite,
    session: DatabaseSession,
) -> MonitorTestEnvelope:
    """Run one check now and return its result. Nothing is stored."""
    result = await service.test_monitor(
        session,
        monitor_id=monitor_id,
        current=current,
    )
    return MonitorTestEnvelope(data=result)
