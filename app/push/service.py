"""Receiving push monitors' heartbeats: the customer's job calls
/v1/push/<token> to say "I ran" (or "I failed")."""

import re
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.errors import APIError
from app.checks.result import CheckResult
from app.models.heartbeat import Heartbeat
from app.models.monitor import Monitor
from app.organizations.models import Organization
from app.services.notifications.delivery import DeliveryStore
from app.util.metrics import PUSHES
from app.workers.check_worker import record_result

TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{16,64}")
MIN_SECONDS_BETWEEN_PUSHES = 1.0
UP_WORDS = frozenset({"up", "success", "ok", "true", "1"})
DOWN_WORDS = frozenset({"down", "fail", "failure", "failed", "error", "false", "0"})


def push_path(token: str) -> str:
    return f"/v1/push/{token}"


def parse_status(raw: str | None) -> str:
    word = (raw or "up").strip().lower()
    if word in UP_WORDS:
        return "up"
    if word in DOWN_WORDS:
        return "down"
    raise APIError(
        422, "validation_error", "status must be up/success/ok or down/fail/error"
    )


def _not_found() -> APIError:
    return APIError(404, "push_monitor_not_found", "No push monitor has this token")


async def receive_push(
    session: AsyncSession,
    *,
    token: str,
    status: str | None,
    message: str | None,
    duration_ms: int | None,
    alerts: DeliveryStore | None,
    now: datetime | None = None,
) -> Heartbeat:
    if not TOKEN_RE.fullmatch(token):
        raise _not_found()  # never worth a database lookup
    state = parse_status(status)
    monitor = await session.scalar(
        select(Monitor).where(Monitor.push_token == token, Monitor.monitor_type == "push")
    )
    if monitor is None:
        raise _not_found()
    organization = await session.get(Organization, monitor.organization_id)
    if organization is not None and organization.suspended_at is not None:
        raise APIError(403, "organization_suspended", "This organization is suspended")
    if not monitor.is_active:
        raise APIError(409, "monitor_paused", "This monitor is paused")

    now = now or datetime.now(UTC)
    last = monitor.last_push_at
    if last is not None:
        last = last if last.tzinfo else last.replace(tzinfo=UTC)
        if now - last < timedelta(seconds=MIN_SECONDS_BETWEEN_PUSHES):
            raise APIError(
                429,
                "rate_limit_exceeded",
                "At most one push per second",
                headers={"Retry-After": "1"},
            )

    monitor.last_push_at = now
    text = " ".join((message or "").split())[:500] or None
    result = CheckResult(
        monitor_id=str(monitor.id),
        status=state,
        response_time_ms=duration_ms,
        checked_at=now,
        error_message=(text or "The job reported a failure") if state == "down" else None,
    )
    heartbeat = await record_result(session, monitor, result, alerts=alerts)
    PUSHES.labels(state).inc()
    return heartbeat
