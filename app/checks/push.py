"""Push monitors: the customer's job calls us, and silence means "down".

A push is late once interval + grace has passed since the last one (or since
the monitor was created). The grace absorbs a slow job or a slow network: 20%
of the interval, at least a minute and at most an hour.
"""

from datetime import UTC, datetime, timedelta

from app.checks.result import CheckResult
from app.models.monitor import Monitor
from app.services.email.templates import format_duration


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def grace_for(interval_seconds: int) -> timedelta:
    return timedelta(seconds=min(max(interval_seconds * 0.2, 60), 3600))


def push_deadline(monitor: Monitor) -> datetime:
    """When the next push must have arrived by."""
    last = _aware(monitor.last_push_at or monitor.created_at)
    return last + timedelta(seconds=monitor.check_interval_seconds) + grace_for(
        monitor.check_interval_seconds
    )


def late_push_result(monitor: Monitor, now: datetime) -> CheckResult | None:
    """A "down" result if the push is late, else None (nothing to store yet)."""
    if now < push_deadline(monitor):
        return None
    if monitor.last_push_at is None:
        message = "No heartbeat received yet"
    else:
        silent = format_duration(now - _aware(monitor.last_push_at))
        message = f"No heartbeat received for {silent}"
    return CheckResult(
        monitor_id=str(monitor.id),
        status="down",
        response_time_ms=None,
        checked_at=now,
        error_message=message,
    )
