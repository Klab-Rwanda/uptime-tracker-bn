from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.api_key_access import require_scope
from app.auth.dependencies import AuthenticatedUser, get_current_auth
from app.auth.errors import APIError
from app.incidents.dependencies import get_alert_store
from app.projects.models import Project
from app.sdk import service
from app.sdk.schemas import (
    SDKEventBatchEnvelope,
    SDKEventBatchRequest,
    SDKEventResponse,
)
from app.services.notifications.delivery import DeliveryStore
from app.util.database import get_db_session

router = APIRouter(prefix="/v1/sdk", tags=["sdk"])

DatabaseSession = Annotated[AsyncSession, Depends(get_db_session)]
CurrentAuth = Annotated[AuthenticatedUser, Depends(get_current_auth)]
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
