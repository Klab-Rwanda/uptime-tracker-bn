from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel


class UptimePeriod(StrEnum):
    DAY = "24h"  # hourly buckets
    WEEK = "7d"  # daily buckets
    MONTH = "30d"  # daily buckets


class UptimeBucket(BaseModel):
    start: datetime
    end: datetime
    uptime_percent: float | None  # None: no checks in this bucket
    checks: int
    down: int
    avg_response_time_ms: int | None


class MonitorUptime(BaseModel):
    monitor_id: UUID
    period: UptimePeriod
    start: datetime
    end: datetime
    uptime_percent: float | None  # None until the monitor has been checked
    checks: int  # up + down; pending and maintenance-time checks are left out
    down: int
    avg_response_time_ms: int | None


class MonitorUptimeReport(MonitorUptime):
    buckets: list[UptimeBucket]


class MonitorUptimeEnvelope(BaseModel):
    data: MonitorUptimeReport


class OrganizationUptimeEnvelope(BaseModel):
    data: list[MonitorUptime]
