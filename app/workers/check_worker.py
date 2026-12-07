import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.checks.push import late_push_result, push_deadline
from app.checks.result import CheckResult
from app.incidents.alerts import ensure_incident_alerts
from app.incidents.history import SqlCheckHistory
from app.incidents.service import Evaluation, evaluate_monitor
from app.models.heartbeat import Heartbeat
from app.models.monitor import Monitor
from app.organizations.models import Organization
from app.services.incident_rules import IncidentAction
from app.services.notifications.delivery import DeliveryStore
from app.services.status import run_with_retry
from app.util.metrics import CHECK_DURATION, CHECKS, INCIDENTS
from app.util.sentry import monitor_scope
from app.websocket.events import incident_event_data, publish_event
from app.workers.heartbeat import save_heartbeat

logger = logging.getLogger(__name__)

CheckRunner = Callable[[Monitor], Awaitable[CheckResult]]


DEFAULT_CONCURRENCY = 10
BATCH_SIZE = 200


async def run_monitor(
    session: AsyncSession,
    monitor: Monitor,
    *,
    check: CheckRunner = run_with_retry,
    alerts: DeliveryStore | None = None,
    now: datetime | None = None,
) -> Heartbeat | None:
    """Check one monitor, store the heartbeat, open/resolve its incident, and
    queue the alerts for it (when `alerts` is given).

    A push monitor isn't checked: it is only "down" once its push is late. If
    it isn't late yet, nothing is stored and it is looked at again at the
    deadline (returns None).
    """
    if monitor.monitor_type == "push":
        now = now or datetime.now(UTC)
        late = late_push_result(monitor, now)
        if late is None:
            monitor.next_check_at = push_deadline(monitor)
            await session.commit()
            return None
        return await record_result(session, monitor, late, alerts=alerts)
    started = time.perf_counter()
    result = await check(monitor)
    CHECK_DURATION.labels(monitor.monitor_type).observe(time.perf_counter() - started)
    return await record_result(session, monitor, result, alerts=alerts)


async def record_result(
    session: AsyncSession,
    monitor: Monitor,
    result: CheckResult,
    *,
    alerts: DeliveryStore | None = None,
) -> Heartbeat:
    """Store a result and act on it: status, live update, incident, alerts.
    Used by the worker and by push monitors' /v1/push endpoint alike."""
    monitor_id = monitor.id  # read before commits expire the object
    organization_id = monitor.organization_id
    previous_status = monitor.current_status
    monitor_name = monitor.name
    monitor_type = monitor.monitor_type
    heartbeat = await save_heartbeat(session, monitor, result)
    CHECKS.labels(monitor.monitor_type, heartbeat.status).inc()
    await publish_event(
        organization_id,
        "monitor.checked",
        {
            "monitor_id": monitor_id,
            "status": monitor.current_status,
            "previous_status": previous_status,
            "check_status": heartbeat.status,
            "response_time_ms": heartbeat.response_time_ms,
            "checked_at": heartbeat.checked_at,
        },
    )
    try:
        evaluation = await evaluate_monitor(session, monitor_id, SqlCheckHistory(session))
        if alerts is not None:
            await ensure_incident_alerts(session, alerts, evaluation)
    except Exception:
        await session.rollback()
        with monitor_scope(monitor_type, monitor_id):
            logger.exception("incident evaluation failed", extra={"monitor_id": str(monitor_id)})
    else:
        if evaluation.action is IncidentAction.OPEN:
            INCIDENTS.labels("opened").inc()
        elif evaluation.action is IncidentAction.RESOLVE:
            INCIDENTS.labels("resolved").inc()
        await publish_incident_change(evaluation, monitor_name)
    return heartbeat


async def publish_incident_change(evaluation: Evaluation, monitor_name: str) -> None:
    incident = evaluation.incident
    if incident is None or evaluation.action not in (IncidentAction.OPEN, IncidentAction.RESOLVE):
        return
    event = "incident.opened" if evaluation.action is IncidentAction.OPEN else "incident.resolved"
    await publish_event(
        incident.organization_id, event, incident_event_data(incident, monitor_name)
    )


async def _due_monitor_ids(
    session_factory: async_sessionmaker[AsyncSession], now: datetime
) -> list[UUID]:
    async with session_factory() as session:
        result = await session.scalars(
            select(Monitor.id)
            .join(Organization, Organization.id == Monitor.organization_id)
            .where(
                Organization.suspended_at.is_(None),
                Monitor.is_active.is_(True),
                Monitor.monitor_type.in_(["http", "https", "tcp", "dns", "push"]),
                Monitor.next_check_at <= now,
            )
            .order_by(Monitor.next_check_at)
            .limit(BATCH_SIZE)
        )
        return list(result.all())


async def run_due_monitors(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    check: CheckRunner = run_with_retry,
    alerts: DeliveryStore | None = None,
    concurrency: int = DEFAULT_CONCURRENCY,
    now: datetime | None = None,
) -> int:
    now = now or datetime.now(UTC)
    monitor_ids = await _due_monitor_ids(session_factory, now)
    semaphore = asyncio.Semaphore(concurrency)

    async def run_one(monitor_id: UUID) -> bool:
        async with semaphore, session_factory() as session:
            monitor = await session.get(Monitor, monitor_id)
            if monitor is None or not monitor.is_active:
                return False
            monitor_type = monitor.monitor_type
            try:
                await run_monitor(session, monitor, check=check, alerts=alerts, now=now)
            except Exception:
                await session.rollback()
                with monitor_scope(monitor_type, monitor_id):
                    logger.exception("Failed to run monitor", extra={"monitor_id": str(monitor_id)})
                return False
            return True

    results = await asyncio.gather(*(run_one(monitor_id) for monitor_id in monitor_ids))
    return sum(results)
