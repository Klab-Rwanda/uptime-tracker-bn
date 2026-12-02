"""Platform admin API: UpTimeTracker's own staff, never clients.
Every endpoint needs a superuser's own login (see dependencies.py)."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response, status
from pydantic import AwareDatetime, BaseModel
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import charts, service
from app.admin.dependencies import PlatformAdmin
from app.admin.schemas import (
    ActionListEnvelope,
    AdminOrganizationCreate,
    AdminOrganizationUpdate,
    AdminUserCreate,
    AdminUserUpdate,
    HealthEnvelope,
    MemberAdd,
    MemberUpdate,
    OrganizationEnvelope,
    OrganizationListEnvelope,
    OwnershipTransfer,
    StatsEnvelope,
    SuspendRequest,
    UserEnvelope,
    UserListEnvelope,
)
from app.util.database import get_db_session
from app.util.redis import get_redis_client

router = APIRouter(prefix="/v1/admin", tags=["platform admin"])

DatabaseSession = Annotated[AsyncSession, Depends(get_db_session)]
RedisClient = Annotated[Redis, Depends(get_redis_client)]
Limit = Annotated[int, Query(ge=1, le=service.MAX_LIMIT)]
Offset = Annotated[int, Query(ge=0)]
Search = Annotated[str | None, Query(max_length=100, description="Part of a name, slug or email")]


# --- overview and health ---------------------------------------------------------------


@router.get("/stats", response_model=StatsEnvelope)
async def stats(_: PlatformAdmin, session: DatabaseSession) -> StatsEnvelope:
    return StatsEnvelope(data=await service.platform_stats(session))


@router.get("/health", response_model=HealthEnvelope)
async def health(_: PlatformAdmin, session: DatabaseSession, redis: RedisClient) -> HealthEnvelope:
    """Is the platform working: database, Redis, and are checks running?"""
    return HealthEnvelope(data=await service.system_health(session, redis))



class ChecksChartEnvelope(BaseModel):
    data: charts.ChecksChart


class IncidentsChartEnvelope(BaseModel):
    data: charts.IncidentsChart


@router.get("/charts/checks", response_model=ChecksChartEnvelope)
async def checks_chart(
    _: PlatformAdmin, session: DatabaseSession, period: charts.ChecksPeriod = charts.ChecksPeriod.DAY
) -> ChecksChartEnvelope:
    """Checks and failed checks per hour, every client together. A drop to zero
    means the workers stopped."""
    return ChecksChartEnvelope(data=await charts.checks_chart(session, period))


@router.get("/charts/incidents", response_model=IncidentsChartEnvelope)
async def incidents_chart(
    _: PlatformAdmin,
    session: DatabaseSession,
    period: charts.IncidentsPeriod = charts.IncidentsPeriod.MONTH,
) -> IncidentsChartEnvelope:
    """Incidents opened and resolved per day, every client together."""
    return IncidentsChartEnvelope(data=await charts.incidents_chart(session, period))

# --- organizations (clients) ------------------------------------------------------------


@router.get("/organizations", response_model=OrganizationListEnvelope)
async def list_organizations(
    _: PlatformAdmin, session: DatabaseSession, q: Search = None,
    suspended: bool | None = None, limit: Limit = 50, offset: Offset = 0,
) -> OrganizationListEnvelope:
    data, page = await service.list_organizations(
        session, q=q, suspended=suspended, limit=limit, offset=offset
    )
    return OrganizationListEnvelope(data=data, meta=page)


@router.post("/organizations", response_model=OrganizationEnvelope, status_code=status.HTTP_201_CREATED)
async def create_organization(
    body: AdminOrganizationCreate, current: PlatformAdmin, session: DatabaseSession
) -> OrganizationEnvelope:
    return OrganizationEnvelope(data=await service.create_organization(session, body, current))


@router.get("/organizations/{organization_id}", response_model=OrganizationEnvelope)
async def get_organization(
    organization_id: UUID, _: PlatformAdmin, session: DatabaseSession
) -> OrganizationEnvelope:
    return OrganizationEnvelope(data=await service.organization_detail(session, organization_id))


@router.patch("/organizations/{organization_id}", response_model=OrganizationEnvelope)
async def update_organization(
    organization_id: UUID, body: AdminOrganizationUpdate, current: PlatformAdmin,
    session: DatabaseSession,
) -> OrganizationEnvelope:
    return OrganizationEnvelope(
        data=await service.update_organization(session, organization_id, body, current)
    )


@router.delete(
    "/organizations/{organization_id}", status_code=status.HTTP_204_NO_CONTENT, response_class=Response
)
async def delete_organization(
    organization_id: UUID, current: PlatformAdmin, session: DatabaseSession, redis: RedisClient,
    confirm: Annotated[str, Query(description="The organization's exact name")],
) -> None:
    """Deletes the client and everything in it. Can't be undone."""
    await service.delete_organization(session, redis, organization_id, confirm, current)


@router.post("/organizations/{organization_id}/suspend", response_model=OrganizationEnvelope)
async def suspend_organization(
    organization_id: UUID, body: SuspendRequest, current: PlatformAdmin,
    session: DatabaseSession, redis: RedisClient,
) -> OrganizationEnvelope:
    """Locks members out, stops its checks and hides its public status pages."""
    return OrganizationEnvelope(
        data=await service.suspend_organization(session, redis, organization_id, body.reason, current)
    )


@router.post("/organizations/{organization_id}/unsuspend", response_model=OrganizationEnvelope)
async def unsuspend_organization(
    organization_id: UUID, current: PlatformAdmin, session: DatabaseSession, redis: RedisClient
) -> OrganizationEnvelope:
    return OrganizationEnvelope(
        data=await service.unsuspend_organization(session, redis, organization_id, current)
    )


# --- memberships ----------------------------------------------------------------------------


@router.post(
    "/organizations/{organization_id}/members",
    response_model=OrganizationEnvelope,
    status_code=status.HTTP_201_CREATED,
)
async def add_member(
    organization_id: UUID, body: MemberAdd, current: PlatformAdmin, session: DatabaseSession
) -> OrganizationEnvelope:
    return OrganizationEnvelope(data=await service.add_member(session, organization_id, body, current))


@router.patch("/organizations/{organization_id}/members/{user_id}", response_model=OrganizationEnvelope)
async def update_member(
    organization_id: UUID, user_id: UUID, body: MemberUpdate, current: PlatformAdmin,
    session: DatabaseSession,
) -> OrganizationEnvelope:
    return OrganizationEnvelope(
        data=await service.update_member(session, organization_id, user_id, body, current)
    )


@router.delete("/organizations/{organization_id}/members/{user_id}", response_model=OrganizationEnvelope)
async def remove_member(
    organization_id: UUID, user_id: UUID, current: PlatformAdmin, session: DatabaseSession
) -> OrganizationEnvelope:
    return OrganizationEnvelope(
        data=await service.remove_member(session, organization_id, user_id, current)
    )


@router.post("/organizations/{organization_id}/transfer-ownership", response_model=OrganizationEnvelope)
async def transfer_ownership(
    organization_id: UUID, body: OwnershipTransfer, current: PlatformAdmin, session: DatabaseSession
) -> OrganizationEnvelope:
    return OrganizationEnvelope(
        data=await service.transfer_ownership(session, organization_id, body, current)
    )


# --- users ----------------------------------------------------------------------------------


@router.get("/users", response_model=UserListEnvelope)
async def list_users(
    _: PlatformAdmin, session: DatabaseSession, q: Search = None,
    active: bool | None = None, limit: Limit = 50, offset: Offset = 0,
) -> UserListEnvelope:
    data, page = await service.list_users(session, q=q, active=active, limit=limit, offset=offset)
    return UserListEnvelope(data=data, meta=page)


@router.post("/users", response_model=UserEnvelope, status_code=status.HTTP_201_CREATED)
async def create_user(body: AdminUserCreate, current: PlatformAdmin, session: DatabaseSession) -> UserEnvelope:
    return UserEnvelope(data=await service.create_user(session, body, current))


@router.get("/users/{user_id}", response_model=UserEnvelope)
async def get_user(user_id: UUID, _: PlatformAdmin, session: DatabaseSession) -> UserEnvelope:
    return UserEnvelope(data=await service.user_detail(session, user_id))


@router.patch("/users/{user_id}", response_model=UserEnvelope)
async def update_user(
    user_id: UUID, body: AdminUserUpdate, current: PlatformAdmin, session: DatabaseSession
) -> UserEnvelope:
    """Rename, verify, deactivate (logs the user out everywhere) or reactivate."""
    return UserEnvelope(data=await service.update_user(session, user_id, body, current))


@router.delete("/users/{user_id}", status_code=status.HTTP_204_NO_CONTENT, response_class=Response)
async def delete_user(user_id: UUID, current: PlatformAdmin, session: DatabaseSession) -> None:
    await service.delete_user(session, user_id, current)


# --- admin activity ---------------------------------------------------------------------------


@router.get("/actions", response_model=ActionListEnvelope)
async def list_actions(
    _: PlatformAdmin, session: DatabaseSession,
    before: Annotated[AwareDatetime | None, Query(description="next_before of the previous page")] = None,
    limit: Limit = 50,
) -> ActionListEnvelope:
    entries, next_before = await service.list_actions(session, before=before, limit=limit)
    return ActionListEnvelope(data=entries, next_before=next_before)
