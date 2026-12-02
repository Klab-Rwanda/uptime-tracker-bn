import logging
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.api_key_access import require_scope
from app.auth.dependencies import AuthenticatedUser, get_current_auth
from app.auth.errors import APIError
from app.sdk import service
from app.sdk.schemas import SDKEventEnvelope, SDKEventRequest, SDKEventResponse
from app.util.database import get_db_session

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/sdk", tags=["sdk"])

DatabaseSession = Annotated[AsyncSession, Depends(get_db_session)]
CurrentAuth = Annotated[AuthenticatedUser, Depends(get_current_auth)]


@router.post(
    "/events",
    response_model=SDKEventEnvelope,
    status_code=status.HTTP_200_OK,
)
async def ingest_sdk_event(
    request: SDKEventRequest,
    current: CurrentAuth,
    session: DatabaseSession,
) -> SDKEventEnvelope:
    """Ingest an error event from a client SDK and open/resolve an incident.

    Authentication: API key (Bearer sk_live_...) with the `sdk:write` scope.
    The API key identifies the organization; the request body identifies the
    project via `project_id`.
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

    result = await service.ingest_event(
        session,
        organization_id=organization_id,
        project_id=request.project_id,
        event_type=request.event_type,
        level=request.level,
        message=request.message,
        exception_type=request.exception_type,
        stack_trace=request.stack_trace,
        feature=request.feature,
        context=request.context,
        timestamp=request.timestamp,
    )

    return SDKEventEnvelope(data=SDKEventResponse(**result))
