"""Platform-wide numbers over time, for the admin dashboard's charts.

Counting happens in the database, grouped by hour or day (UTC): a day across
all clients can be hundreds of thousands of checks. Every bucket is returned,
empty ones as zero, because "zero checks this hour" is the signal that the
workers stopped.
"""

from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from pydantic import BaseModel
from sqlalchemy import Integer, case, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.heartbeat import Heartbeat
from app.models.incident import Incident


class ChecksPeriod(StrEnum):
    DAY = "24h"
    WEEK = "7d"


class IncidentsPeriod(StrEnum):
    WEEK = "7d"
    MONTH = "30d"
    QUARTER = "90d"


class ChecksPoint(BaseModel):
    start: datetime
    end: datetime
    checks: int
    failed: int


class IncidentsPoint(BaseModel):
    start: datetime
    end: datetime
    opened: int
    resolved: int


class ChecksChart(BaseModel):
    period: ChecksPeriod
    bucket: str  # "hour"
    points: list[ChecksPoint]


class IncidentsChart(BaseModel):
    period: IncidentsPeriod
    bucket: str  # "day"
    points: list[IncidentsPoint]


HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


def _buckets(now: datetime, size: timedelta, count: int) -> datetime:
    """Start of the first bucket, so the last one holds `now`."""
    if size == HOUR:
        current = now.replace(minute=0, second=0, microsecond=0)
    else:
        current = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return current - size * (count - 1)


def _bucket_number(session: AsyncSession, column: Any, size: timedelta) -> Any:
    """SQL for "which hour/day since 1970 is this?", per database."""
    seconds = int(size.total_seconds())
    if session.get_bind().dialect.name == "postgresql":
        return func.floor(func.extract("epoch", column) / seconds)
    # SQLite stores UTC timestamps as text; strftime('%s') turns them into seconds.
    # "/" divides as decimals in SQLAlchemy 2, so cast back: whole hours/days
    # (truncating is flooring here, as the seconds are never negative)
    return cast(cast(func.strftime("%s", column), Integer) / seconds, Integer)


async def _counts(
    session: AsyncSession, column: Any, size: timedelta, start: datetime, end: datetime,
    extra: Any = None,
) -> dict[int, tuple[int, int]]:
    """bucket number -> (rows, rows matching `extra`)."""
    bucket = _bucket_number(session, column, size).label("bucket")
    matching = func.sum(case((extra, 1), else_=0)) if extra is not None else func.count()
    rows = await session.execute(
        select(bucket, func.count(), matching)
        .where(column >= start, column < end)
        .group_by(bucket)
    )
    return {int(b): (int(total), int(match or 0)) for b, total, match in rows}


async def checks_chart(
    session: AsyncSession, period: ChecksPeriod, now: datetime | None = None
) -> ChecksChart:
    now = now or datetime.now(UTC)
    count = 24 if period is ChecksPeriod.DAY else 24 * 7
    start = _buckets(now, HOUR, count)
    counts = await _counts(
        session, Heartbeat.checked_at, HOUR, start, now, extra=Heartbeat.status == "down"
    )
    first = int(start.timestamp() // 3600)
    return ChecksChart(
        period=period,
        bucket="hour",
        points=[
            ChecksPoint(
                start=start + HOUR * i,
                end=min(start + HOUR * (i + 1), now),
                checks=counts.get(first + i, (0, 0))[0],
                failed=counts.get(first + i, (0, 0))[1],
            )
            for i in range(count)
        ],
    )


async def incidents_chart(
    session: AsyncSession, period: IncidentsPeriod, now: datetime | None = None
) -> IncidentsChart:
    now = now or datetime.now(UTC)
    count = {"7d": 7, "30d": 30, "90d": 90}[period.value]
    start = _buckets(now, DAY, count)
    opened = await _counts(session, Incident.started_at, DAY, start, now)
    resolved = await _counts(session, Incident.resolved_at, DAY, start, now)
    first = int(start.timestamp() // 86400)
    return IncidentsChart(
        period=period,
        bucket="day",
        points=[
            IncidentsPoint(
                start=start + DAY * i,
                end=min(start + DAY * (i + 1), now),
                opened=opened.get(first + i, (0, 0))[0],
                resolved=resolved.get(first + i, (0, 0))[0],
            )
            for i in range(count)
        ],
    )
