from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import AuthenticatedUser, scoped
from app.projects import service
from app.projects.models import Project
from app.projects.schemas import (
    ProjectCreate,
    ProjectEnvelope,
    ProjectListEnvelope,
    ProjectResponse,
    ProjectUpdate,
)
from app.sdk import service as sdk_service
from app.sdk.schemas import SDKEventLogListEnvelope, SDKEventLogListMeta
from app.util.database import get_db_session

router = APIRouter(prefix="/v1/projects", tags=["projects"])

DatabaseSession = Annotated[AsyncSession, Depends(get_db_session)]
ProjectsRead = Annotated[AuthenticatedUser, Depends(scoped("projects:read"))]
ProjectsWrite = Annotated[AuthenticatedUser, Depends(scoped("projects:write"))]


def _project_response(project: Project) -> ProjectResponse:
    return ProjectResponse(
        id=project.id,
        organization_id=project.organization_id,
        name=project.name,
        url=project.url,
        created_at=project.created_at,
        updated_at=project.updated_at,
    )


@router.post(
    "",
    response_model=ProjectEnvelope,
    status_code=status.HTTP_201_CREATED,
)
async def create_project(
    request: ProjectCreate,
    current: ProjectsWrite,
    session: DatabaseSession,
) -> ProjectEnvelope:
    project = await service.create_project(
        session,
        organization_id=request.organization_id,
        name=request.name,
        url=request.url,
        current=current,
    )
    return ProjectEnvelope(data=_project_response(project))


@router.get("", response_model=ProjectListEnvelope)
async def list_projects(
    organization_id: Annotated[UUID, Query(description="Organization ID to filter projects")],
    current: ProjectsRead,
    session: DatabaseSession,
) -> ProjectListEnvelope:
    projects = await service.list_projects(
        session,
        organization_id=organization_id,
        current=current,
    )
    return ProjectListEnvelope(
        data=[_project_response(project) for project in projects]
    )


@router.get("/{project_id}", response_model=ProjectEnvelope)
async def get_project(
    project_id: UUID,
    current: ProjectsRead,
    session: DatabaseSession,
) -> ProjectEnvelope:
    project = await service.get_project(
        session,
        project_id=project_id,
        current=current,
    )
    return ProjectEnvelope(data=_project_response(project))


@router.get("/{project_id}/logs", response_model=SDKEventLogListEnvelope)
async def list_project_logs(
    project_id: UUID,
    current: ProjectsRead,
    session: DatabaseSession,
    incident_id: Annotated[
        UUID | None, Query(description="Filter logs linked to an incident")
    ] = None,
    level: Annotated[
        str | None, Query(description="Filter by level (info, warning, error, critical)")
    ] = None,
    event_type: Annotated[str | None, Query(description="Filter by event_type")] = None,
    environment: Annotated[
        str | None, Query(description="Filter by environment (e.g. production)")
    ] = None,
    since: Annotated[datetime | None, Query(description="Only events at or after this time")] = None,
    until: Annotated[datetime | None, Query(description="Only events before this time")] = None,
    cursor: Annotated[str | None, Query(description="Pagination cursor")] = None,
    limit: Annotated[
        int, Query(ge=1, le=sdk_service.MAX_LOG_LIMIT)
    ] = sdk_service.DEFAULT_LOG_LIMIT,
) -> SDKEventLogListEnvelope:
    events, next_cursor = await sdk_service.list_sdk_events(
        session,
        current=current,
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


@router.patch("/{project_id}", response_model=ProjectEnvelope)
async def update_project(
    project_id: UUID,
    request: ProjectUpdate,
    current: ProjectsWrite,
    session: DatabaseSession,
) -> ProjectEnvelope:
    project = await service.update_project(
        session,
        project_id=project_id,
        name=request.name,
        url=request.url,
        url_sent="url" in request.model_fields_set,
        current=current,
    )
    return ProjectEnvelope(data=_project_response(project))


@router.delete("/{project_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_project(
    project_id: UUID,
    current: ProjectsWrite,
    session: DatabaseSession,
) -> Response:
    await service.delete_project(
        session,
        project_id=project_id,
        current=current,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
