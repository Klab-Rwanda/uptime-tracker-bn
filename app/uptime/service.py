"""Uptime reports: what share of checks found a monitor up.

uptime = up checks / (up + down) checks. "pending" results are left out, and so
are checks made while a maintenance window covered the monitor: planned work
should not count as downtime. Periods end now and start on a UTC hour (24h) or
UTC midnight (7d, 30d), so the buckets line up with clock hours and days.
"""

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import Select, and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import AuthenticatedUser
from app.auth.errors import APIError
from app.maintenance.service import as_utc, windows_overlapping
from app.models.heartbeat import Heartbeat
from app.models.monitor import Monitor
from app.organizations.service import _get_org_membership
from app.uptime.schemas import (
    MonitorUptime,
    MonitorUptimeReport,
    UptimeBucket,
    UptimePeriod,
)

COUNTED = ("up", "down")
Interval = tuple[datetime, datetime]


def period_bounds(period: UptimePeriod, now: datetime) -> tuple[datetime, timedelta, int]:
    """(start, bucket size, number of buckets) for a period ending at `now`."""
    if period is UptimePeriod.DAY:
        hour = now.replace(minute=0, second=0, microsecond=0)
        return hour - timedelta(hours=23), timedelta(hours=1), 24
    days = 7 if period is UptimePeriod.WEEK else 30
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight - timedelta(days=days - 1), timedelta(days=1), days


def percent(up: int, checks: int) -> float | None:
    return None if checks == 0 else round(up * 100 / checks, 3)


def _merge(intervals: list[Interval]) -> list[Interval]:
    merged: list[Interval] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


async def maintenance_intervals(
    session: AsyncSession, monitor_ids: list[UUID], start: datetime, end: datetime
) -> dict[UUID, list[Interval]]:
    """Per monitor: the times inside [start, end) covered by maintenance,
    overlapping windows merged so no check is left out twice."""
    found: dict[UUID, list[Interval]] = defaultdict(list)
    for window, covered in await windows_overlapping(session, monitor_ids, start, end):
        span = (max(as_utc(window.starts_at), start), min(as_utc(window.ends_at), end))
        for monitor_id in covered:
            found[monitor_id].append(span)
    return {monitor_id: _merge(spans) for monitor_id, spans in found.items()}


def _in_maintenance(at: datetime, intervals: list[Interval]) -> bool:
    return any(start <= at < end for start, end in intervals)


async def _monitor_for(
    session: AsyncSession, monitor_id: UUID, current: AuthenticatedUser
) -> Monitor:
    monitor = await session.get(Monitor, monitor_id)
    not_found = APIError(404, "monitor_not_found", "Monitor not found")
    if monitor is None:
        raise not_found
    try:
        await _get_org_membership(
            session, organization_id=monitor.organization_id, user_id=current.user.id
        )
    except APIError as exc:
        if exc.status_code == 404:
            raise not_found from None
        raise
    return monitor


async def monitor_report(
    session: AsyncSession,
    *,
    monitor_id: UUID,
    period: UptimePeriod,
    current: AuthenticatedUser,
    now: datetime | None = None,
) -> MonitorUptimeReport:
    now = now or datetime.now(UTC)
    monitor = await _monitor_for(session, monitor_id, current)
    start, size, count = period_bounds(period, now)
    skip = (await maintenance_intervals(session, [monitor.id], start, now)).get(monitor.id, [])

    rows = await session.execute(
        select(Heartbeat.checked_at, Heartbeat.status, Heartbeat.response_time_ms).where(
            Heartbeat.monitor_id == monitor.id,
            Heartbeat.status.in_(COUNTED),
            Heartbeat.checked_at >= start,
            Heartbeat.checked_at < now,
        )
    )
    # Per bucket: checks, downs, sum of response times, how many had one
    totals = [[0, 0, 0, 0] for _ in range(count)]
    for checked_at, status, response_ms in rows.all():
        at = as_utc(checked_at)
        if _in_maintenance(at, skip):
            continue
        index = min(int((at - start) / size), count - 1)
        bucket = totals[index]
        bucket[0] += 1
        bucket[1] += status == "down"
        if response_ms is not None:
            bucket[2] += response_ms
            bucket[3] += 1

    buckets = [
        UptimeBucket(
            start=start + size * i,
            end=min(start + size * (i + 1), now),
            uptime_percent=percent(checks - down, checks),
            checks=checks,
            down=down,
            avg_response_time_ms=round(total_ms / timed) if timed else None,
        )
        for i, (checks, down, total_ms, timed) in enumerate(totals)
    ]
    checks = sum(b[0] for b in totals)
    down = sum(b[1] for b in totals)
    timed = sum(b[3] for b in totals)
    return MonitorUptimeReport(
        monitor_id=monitor.id,
        period=period,
        start=start,
        end=now,
        uptime_percent=percent(checks - down, checks),
        checks=checks,
        down=down,
        avg_response_time_ms=round(sum(b[2] for b in totals) / timed) if timed else None,
        buckets=buckets,
    )


def _counts_query(
    monitor_ids: list[UUID], start: datetime, end: datetime
) -> Select[UUID, int, int, int, int]:
    """Per monitor: checks, downs, sum of response times, how many had one."""
    return (
        select(
            Heartbeat.monitor_id,
            func.count(),
            func.coalesce(func.sum(case((Heartbeat.status == "down", 1), else_=0)), 0),
            func.coalesce(func.sum(Heartbeat.response_time_ms), 0),
            func.count(Heartbeat.response_time_ms),
        )
        .where(
            Heartbeat.monitor_id.in_(monitor_ids),
            Heartbeat.status.in_(COUNTED),
            Heartbeat.checked_at >= start,
            Heartbeat.checked_at < end,
        )
        .group_by(Heartbeat.monitor_id)
    )


async def organization_report(
    session: AsyncSession,
    *,
    organization_id: UUID,
    period: UptimePeriod,
    current: AuthenticatedUser,
    now: datetime | None = None,
) -> list[MonitorUptime]:
    """Every monitor's uptime for the period, counted in the database."""
    now = now or datetime.now(UTC)
    await _get_org_membership(session, organization_id=organization_id, user_id=current.user.id)
    monitor_ids = list(
        (
            await session.scalars(
                select(Monitor.id)
                .where(Monitor.organization_id == organization_id)
                .order_by(Monitor.name, Monitor.id)
            )
        ).all()
    )
    start, _, _ = period_bounds(period, now)
    # monitor -> [checks, down, sum of response times, how many had one]
    totals: dict[UUID, list[int]] = {m: [0, 0, 0, 0] for m in monitor_ids}
    if monitor_ids:
        for monitor_id, checks, down, total_ms, timed in await session.execute(
            _counts_query(monitor_ids, start, now)
        ):
            totals[monitor_id] = [checks, int(down or 0), int(total_ms), timed]
        # Take out the checks made during maintenance
        skip = await maintenance_intervals(session, monitor_ids, start, now)
        if skip:
            spans = [
                and_(Heartbeat.monitor_id == m, Heartbeat.checked_at >= s, Heartbeat.checked_at < e)
                for m, intervals in skip.items()
                for s, e in intervals
            ]
            for monitor_id, checks, down, total_ms, timed in await session.execute(
                _counts_query(list(skip), start, now).where(or_(*spans))
            ):
                row = totals[monitor_id]
                row[0] -= checks
                row[1] -= int(down or 0)
                row[2] -= int(total_ms)
                row[3] -= timed

    return [
        MonitorUptime(
            monitor_id=monitor_id,
            period=period,
            start=start,
            end=now,
            uptime_percent=percent(checks - down, checks),
            checks=checks,
            down=down,
            avg_response_time_ms=round(total_ms / timed) if timed else None,
        )
        for monitor_id, (checks, down, total_ms, timed) in totals.items()
    ]
