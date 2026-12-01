from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import AuthenticatedUser, scoped
from app.uptime import service
from app.uptime.schemas import (
    MonitorUptimeEnvelope,
    OrganizationUptimeEnvelope,
    UptimePeriod,
)
from app.util.database import get_db_session

router = APIRouter(prefix="/v1", tags=["uptime"])

DatabaseSession = Annotated[AsyncSession, Depends(get_db_session)]
MonitorsRead = Annotated[AuthenticatedUser, Depends(scoped("monitors:read"))]
Period = Annotated[UptimePeriod, Query(description="24h (hourly buckets), 7d or 30d (daily)")]


@router.get("/monitors/{monitor_id}/uptime", response_model=MonitorUptimeEnvelope)
async def monitor_uptime(
    monitor_id: UUID, current: MonitorsRead, session: DatabaseSession, period: Period = UptimePeriod.DAY
) -> MonitorUptimeEnvelope:
    """One monitor's uptime, with buckets for a chart."""
    report = await service.monitor_report(
        session, monitor_id=monitor_id, period=period, current=current
    )
    return MonitorUptimeEnvelope(data=report)


@router.get("/uptime", response_model=OrganizationUptimeEnvelope)
async def organization_uptime(
    organization_id: Annotated[UUID, Query(description="Organization ID")],
    current: MonitorsRead,
    session: DatabaseSession,
    period: Period = UptimePeriod.DAY,
) -> OrganizationUptimeEnvelope:
    """Every monitor's uptime for the period, for dashboard lists."""
    reports = await service.organization_report(
        session, organization_id=organization_id, period=period, current=current
    )
    return OrganizationUptimeEnvelope(data=reports)
