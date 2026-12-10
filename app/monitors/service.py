import asyncio
import ipaddress
import json
import secrets
from datetime import UTC, datetime
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import AuthenticatedUser
from app.auth.errors import APIError
from app.models.monitor import Monitor
from app.monitors.schemas import (
    MonitorBatchCreate,
    MonitorCreate,
    MonitorResponse,
    MonitorStatsResponse,
    MonitorTestResponse,
    MonitorUpdate,
    check_target,
    split_tcp_target,
)
from app.notification_channels.defaults import default_channel_ids
from app.notification_channels.service import validate_channel_ids
from app.organizations.service import _get_org_membership
from app.projects.models import Project
from app.projects.schemas import clean_site_url
from app.push.service import push_path
from app.services.status import build_check
from app.services.webhook.url_safety import is_public_ip
from app.util.config import get_settings

WRITE_ROLES = ("owner", "admin", "editor")
TEST_GRACE_SECONDS = 5
ADMIN_ROLES = ("owner", "admin", "editor")


def _deserialize_list(raw: str | None) -> list | None:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return [raw]


def to_monitor_response(
    monitor: Monitor,
    *,
    heartbeat_url: str | None = None,
) -> MonitorResponse:
    accepted_codes = _deserialize_list(monitor.expected_status_codes)
    regions = _deserialize_list(monitor.regions)
    channels = _deserialize_list(monitor.notification_channel_ids)

    return MonitorResponse(
        id=monitor.id,
        organization_id=monitor.organization_id,
        project_id=monitor.project_id,
        name=monitor.name,
        type=monitor.monitor_type,
        target=monitor.target,
        method=monitor.method,
        status=monitor.current_status,
        interval_seconds=monitor.check_interval_seconds,
        timeout_seconds=monitor.timeout_seconds,
        retries=monitor.retry_count,
        retry_interval_seconds=monitor.retry_interval_seconds,
        accepted_status_codes=accepted_codes,
        expected_keyword=monitor.keyword,
        regions=regions,
        notification_channel_ids=channels,
        is_active=monitor.is_active,
        push_token=monitor.push_token,
        push_path=push_path(monitor.push_token) if monitor.push_token else None,
        heartbeat_url=heartbeat_url if monitor.push_token else None,
        created_at=monitor.created_at,
        updated_at=monitor.updated_at,
    )


def derive_target(monitor_type: str, project_url: str, port: int | None) -> str:
    """The target a monitor gets from its project's URL."""
    parts = urlsplit(project_url)
    host = parts.hostname or ""
    if monitor_type in ("http", "https"):
        # The project's own scheme: an http:// site isn't checked over https
        return urlunsplit((parts.scheme, parts.netloc, parts.path or "/", parts.query, ""))
    if monitor_type == "dns":
        return host
    if monitor_type == "tcp":
        if port is None:
            raise APIError(422, "validation_error", "A tcp monitor needs a port")
        return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    return ""  # push: the job calls us, there is nothing to reach


def _refuse_unsafe_tcp_target(target: str) -> None:
    """The TCP check's safety rule (app/checks/tcp_check.py), applied up front
    to what is certain without DNS: localhost and non-public IP addresses.
    Hostnames are still checked on every run, since their address can change."""
    if get_settings().monitor_allow_private_targets:
        return
    host, _ = split_tcp_target(target)
    if host == "localhost" or host.endswith(".localhost"):
        raise APIError(422, "validation_error", "TCP monitors can't check localhost")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return  # a hostname
    if not is_public_ip(host):
        raise APIError(
            422,
            "validation_error",
            "TCP monitors can't check private, loopback or link-local addresses",
        )


async def _project_with_url(
    session: AsyncSession, organization_id: UUID, project_id: UUID
) -> Project:
    """The project, if it belongs to the organization and has a usable URL."""
    project = await session.get(Project, project_id)
    if project is None or project.organization_id != organization_id:
        raise APIError(
            404, "project_not_found", "The specified project does not exist in this organization"
        )
    try:
        url = clean_site_url(project.url)
    except ValueError:
        url = None
    if url is None:
        raise APIError(
            422,
            "project_url_required",
            "Add a valid URL to the project (http or https) before adding monitors",
        )
    return project


async def _require_writer(
    session: AsyncSession, organization_id: UUID, current: AuthenticatedUser
) -> None:
    _, membership = await _get_org_membership(
        session, organization_id=organization_id, user_id=current.user.id
    )
    if membership.role not in WRITE_ROLES:
        raise APIError(403, "forbidden", "An editor role or higher is required to create a monitor")


async def _build_monitor(
    session: AsyncSession, data: MonitorCreate, project: Project, now: datetime
) -> Monitor:
    """A new monitor from validated data (not added to the session yet)."""
    target: str = data.target
    monitor_type: str = data.type
    if monitor_type != "push" and not target.strip():
        assert project.url is not None  # checked by _project_with_url
        if monitor_type in ("http", "https"):
            monitor_type = urlsplit(project.url).scheme  # the project URL decides
        try:
            target = check_target(monitor_type, derive_target(monitor_type, project.url, data.port))
        except ValueError as exc:
            raise APIError(422, "validation_error", str(exc)) from None
    if monitor_type == "tcp":
        _refuse_unsafe_tcp_target(target)
    # Channels must belong to this organization, or alerts would go to another tenant
    channel_ids = (
        await validate_channel_ids(
            session,
            organization_id=data.organization_id,
            channel_ids=data.notification_channel_ids,
        )
        if data.notification_channel_ids is not None
        else await default_channel_ids(session, data.organization_id)
    )
    return Monitor(
        organization_id=data.organization_id,
        project_id=project.id,
        name=data.name,
        monitor_type=monitor_type,
        target=target,
        method=data.method,
        timeout_seconds=data.timeout_seconds,
        retry_count=data.retries,
        retry_interval_seconds=data.retry_interval_seconds,
        check_interval_seconds=data.interval_seconds,
        expected_status_codes=(
            json.dumps(data.accepted_status_codes)
            if data.accepted_status_codes is not None
            else None
        ),
        keyword=data.expected_keyword,
        regions=json.dumps(data.regions) if data.regions is not None else None,
        notification_channel_ids=json.dumps(channel_ids) if channel_ids is not None else None,
        push_token=secrets.token_urlsafe(32) if data.type == "push" else None,
        is_active=True,
        current_status="pending",
        next_check_at=now,
    )


async def create_monitor(
    session: AsyncSession,
    *,
    data: MonitorCreate,
    current: AuthenticatedUser,
) -> Monitor:
    await _require_writer(session, data.organization_id, current)
    project = await _project_with_url(session, data.organization_id, data.project_id)
    monitor = await _build_monitor(session, data, project, datetime.now(UTC))
    session.add(monitor)
    await session.commit()
    await session.refresh(monitor)
    return monitor


BATCH_LABELS = {"http": "HTTP", "https": "HTTPS", "dns": "DNS", "push": "Heartbeat"}


async def create_monitors_batch(
    session: AsyncSession,
    *,
    data: MonitorBatchCreate,
    current: AuthenticatedUser,
) -> list[Monitor]:
    """One monitor per item, all in one transaction: if any is invalid, none
    is created."""
    await _require_writer(session, data.organization_id, current)
    project = await _project_with_url(session, data.organization_id, data.project_id)
    now = datetime.now(UTC)
    monitors: list[Monitor] = []
    assert project.url is not None  # checked by _project_with_url
    scheme = urlsplit(project.url).scheme
    web_items = [item for item in data.monitors if item.type in ("http", "https")]
    if len(web_items) > 1:
        raise APIError(422, "validation_error", "Choose either http or https: the project URL decides which")
    for index, item in enumerate(data.monitors):
        if item.type in ("http", "https"):
            item = item.model_copy(update={"type": scheme})  # follow the project URL
        label = f"TCP {item.port}" if item.type == "tcp" else BATCH_LABELS[item.type]
        try:
            single = MonitorCreate(
                **item.model_dump(exclude={"type", "name", "port", "host", "target"}),
                organization_id=data.organization_id,
                project_id=data.project_id,
                name=item.name or f"{project.name} {label}",
                type=item.type,
                port=item.port,
                host=item.host,
            )
        except ValidationError as exc:
            message = exc.errors()[0]["msg"]
            raise APIError(422, "validation_error", f"monitors[{index}]: {message}") from None
        try:
            monitors.append(await _build_monitor(session, single, project, now))
        except APIError as exc:
            raise APIError(exc.status_code, exc.code, f"monitors[{index}]: {exc.message}") from None
    session.add_all(monitors)
    try:
        await session.commit()
    except Exception:
        await session.rollback()  # nothing half-created
        raise
    for monitor in monitors:
        await session.refresh(monitor)
    return monitors


async def list_monitors(
    session: AsyncSession,
    *,
    organization_id: UUID,
    project_id: UUID | None = None,
    status: str | None = None,
    monitor_type: str | None = None,
    current: AuthenticatedUser,
) -> list[Monitor]:
    await _get_org_membership(
        session,
        organization_id=organization_id,
        user_id=current.user.id,
    )

    stmt = select(Monitor).where(Monitor.organization_id == organization_id)
    if project_id is not None:
        stmt = stmt.where(Monitor.project_id == project_id)
    if status is not None:
        stmt = stmt.where(Monitor.current_status == status.lower())
    if monitor_type is not None:
        stmt = stmt.where(Monitor.monitor_type == monitor_type.lower())

    stmt = stmt.order_by(Monitor.created_at.desc())
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def get_monitor(
    session: AsyncSession,
    *,
    monitor_id: UUID,
    current: AuthenticatedUser,
) -> Monitor:
    monitor = await session.get(Monitor, monitor_id)
    if monitor is None:
        raise APIError(404, "monitor_not_found", "Monitor not found")

    await _get_org_membership(
        session,
        organization_id=monitor.organization_id,
        user_id=current.user.id,
    )
    return monitor


async def update_monitor(
    session: AsyncSession,
    *,
    monitor_id: UUID,
    data: MonitorUpdate,
    current: AuthenticatedUser,
) -> Monitor:
    monitor = await session.get(Monitor, monitor_id)
    if monitor is None:
        raise APIError(404, "monitor_not_found", "Monitor not found")

    _, membership = await _get_org_membership(
        session,
        organization_id=monitor.organization_id,
        user_id=current.user.id,
    )
    if membership.role not in WRITE_ROLES:
        raise APIError(
            403,
            "forbidden",
            "An editor role or higher is required to update a monitor",
        )

    if data.project_id is not None:
        project = await session.get(Project, data.project_id)
        if project is None or project.organization_id != monitor.organization_id:
            raise APIError(
                404,
                "project_not_found",
                "The specified project does not exist in this organization",
            )
        monitor.project_id = data.project_id

    if data.name is not None:
        monitor.name = data.name
    if data.target is not None and monitor.monitor_type != "push":
        # The same rules as creation: a bad target would make every check fail
        try:
            target = check_target(monitor.monitor_type, data.target)
        except ValueError as exc:
            raise APIError(422, "validation_error", str(exc)) from None
        if monitor.monitor_type == "tcp":
            _refuse_unsafe_tcp_target(target)
        monitor.target = target
    elif data.target is not None:
        monitor.target = data.target
    if data.method is not None:
        monitor.method = data.method
    if data.interval_seconds is not None:
        monitor.check_interval_seconds = data.interval_seconds
    if data.timeout_seconds is not None:
        monitor.timeout_seconds = data.timeout_seconds
    if data.retries is not None:
        monitor.retry_count = data.retries
    if data.retry_interval_seconds is not None:
        monitor.retry_interval_seconds = data.retry_interval_seconds
    if data.accepted_status_codes is not None:
        monitor.expected_status_codes = json.dumps(data.accepted_status_codes)
    if data.expected_keyword is not None:
        monitor.keyword = data.expected_keyword
    if data.regions is not None:
        monitor.regions = json.dumps(data.regions)
    if data.notification_channel_ids is not None:
        # Channels must belong to this monitor's organization (see create_monitor)
        channel_ids = await validate_channel_ids(
            session,
            organization_id=monitor.organization_id,
            channel_ids=data.notification_channel_ids,
        )
        monitor.notification_channel_ids = json.dumps(channel_ids)

    if data.active is not None:
        monitor.is_active = data.active
        if not data.active:
            monitor.current_status = "paused"
        elif monitor.current_status == "paused":
            monitor.current_status = "pending"

    await session.commit()
    await session.refresh(monitor)
    return monitor


async def delete_monitor(
    session: AsyncSession,
    *,
    monitor_id: UUID,
    current: AuthenticatedUser,
) -> None:
    monitor = await session.get(Monitor, monitor_id)
    if monitor is None:
        raise APIError(404, "monitor_not_found", "Monitor not found")

    _, membership = await _get_org_membership(
        session,
        organization_id=monitor.organization_id,
        user_id=current.user.id,
    )
    if membership.role not in ADMIN_ROLES:
        raise APIError(
            403,
            "forbidden",
            "An editor role or higher is required to delete a monitor",
        )

    await session.delete(monitor)
    await session.commit()


async def pause_monitor(
    session: AsyncSession,
    *,
    monitor_id: UUID,
    current: AuthenticatedUser,
) -> Monitor:
    monitor = await session.get(Monitor, monitor_id)
    if monitor is None:
        raise APIError(404, "monitor_not_found", "Monitor not found")

    _, membership = await _get_org_membership(
        session,
        organization_id=monitor.organization_id,
        user_id=current.user.id,
    )
    if membership.role not in WRITE_ROLES:
        raise APIError(
            403,
            "forbidden",
            "An editor role or higher is required to pause a monitor",
        )

    monitor.is_active = False
    monitor.current_status = "paused"
    await session.commit()
    await session.refresh(monitor)
    return monitor


async def resume_monitor(
    session: AsyncSession,
    *,
    monitor_id: UUID,
    current: AuthenticatedUser,
) -> Monitor:
    monitor = await session.get(Monitor, monitor_id)
    if monitor is None:
        raise APIError(404, "monitor_not_found", "Monitor not found")

    _, membership = await _get_org_membership(
        session,
        organization_id=monitor.organization_id,
        user_id=current.user.id,
    )
    if membership.role not in WRITE_ROLES:
        raise APIError(
            403,
            "forbidden",
            "An editor role or higher is required to resume a monitor",
        )

    monitor.is_active = True
    monitor.current_status = "pending"
    await session.commit()
    await session.refresh(monitor)
    return monitor


async def test_monitor(
    session: AsyncSession,
    *,
    monitor_id: UUID,
    current: AuthenticatedUser,
) -> MonitorTestResponse:
    monitor = await session.get(Monitor, monitor_id)
    if monitor is None:
        raise APIError(404, "monitor_not_found", "Monitor not found")

    _, membership = await _get_org_membership(
        session,
        organization_id=monitor.organization_id,
        user_id=current.user.id,
    )
    if membership.role not in WRITE_ROLES:
        raise APIError(
            403,
            "forbidden",
            "An editor role or higher is required to test a monitor",
        )

    # Run ONE check now and report it. Nothing is stored: a test must not count
    # toward incidents, or pressing "Test" could send alerts.
    try:
        check = build_check(monitor)
    except ValueError:
        raise APIError(
            422, "validation_error", "This monitor type can't be tested yet"
        ) from None
    try:
        result = await asyncio.wait_for(
            check.run(), timeout=monitor.timeout_seconds + TEST_GRACE_SECONDS
        )
    except TimeoutError:
        return MonitorTestResponse(
            monitor_id=monitor.id,
            status="down",
            message=f"No answer within {monitor.timeout_seconds}s",
        )
    return MonitorTestResponse(
        monitor_id=monitor.id,
        status=result.status,
        message=result.error_message or "Check passed",
        response_time_ms=result.response_time_ms,
        checked_at=result.checked_at,
    )


async def get_monitor_stats(
    session: AsyncSession,
    *,
    organization_id: UUID,
    current: AuthenticatedUser,
) -> MonitorStatsResponse:
    await _get_org_membership(
        session,
        organization_id=organization_id,
        user_id=current.user.id,
    )

    result = await session.execute(
        select(Monitor.current_status, func.count(Monitor.id))
        .where(Monitor.organization_id == organization_id)
        .group_by(Monitor.current_status)
    )

    status_counts: dict[str, int] = {"up": 0, "down": 0, "pending": 0, "paused": 0, "maintenance": 0}
    total = 0
    for row in result:
        key = str(row[0]).lower()
        count = int(row[1])
        if key in status_counts:
            status_counts[key] = count
        total += count

    last_refreshed: datetime | None = await session.scalar(
        select(func.max(Monitor.last_checked_at)).where(
            Monitor.organization_id == organization_id
        )
    )

    return MonitorStatsResponse(
        total_monitors=total,
        status_counts=status_counts,
        last_refreshed=last_refreshed,
    )
