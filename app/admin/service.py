"""Platform admin: UpTimeTracker's own staff managing every client.

Every change is written to admin_actions in the same transaction, so the log
shows exactly what staff did. Names and changed field names only, never
passwords.
"""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from redis.asyncio import Redis
from sqlalchemy import Select, delete, func, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.models import AdminAction
from app.admin.schemas import (
    AdminActionOut,
    AdminIncidentSummary,
    AdminMember,
    AdminMonitorSummary,
    AdminOrganization,
    AdminOrganizationCreate,
    AdminOrganizationDetail,
    AdminOrganizationUpdate,
    AdminUser,
    AdminUserCreate,
    AdminUserDetail,
    AdminUserMembership,
    AdminUserUpdate,
    MemberAdd,
    MemberUpdate,
    OwnershipTransfer,
    Page,
    PlatformStats,
    SystemHealth,
)
from app.auth.dependencies import AuthenticatedUser
from app.auth.errors import APIError
from app.auth.models import AuthSession, RefreshToken, User
from app.auth.security import hash_password
from app.models.heartbeat import Heartbeat
from app.models.incident import Incident
from app.models.monitor import Monitor
from app.models.notification_delivery import NotificationDelivery
from app.notification_channels.models import NotificationChannel
from app.organizations import service as org_service
from app.organizations.models import Organization, OrganizationMembership
from app.status_pages import cache as status_page_cache
from app.status_pages.models import StatusPage
from app.util.config import get_settings
from app.util.logs import request_id_ctx

OWNER = "owner"
RESOLVED = "resolved"
MAX_LIMIT = 200


def _now() -> datetime:
    return datetime.now(UTC)


def _record(
    session: AsyncSession,
    current: AuthenticatedUser,
    action: str,
    target_type: str,
    target_id: UUID | None,
    details: dict[str, Any] | None = None,
) -> None:
    session.add(
        AdminAction(
            actor_user_id=current.user.id,
            action=action,
            target_type=target_type,
            target_id=target_id,
            details=details or {},
            request_id=request_id_ctx.get(),
        )
    )


async def _count(session: AsyncSession, stmt: Select[Any]) -> int:
    return int(await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)


# --- overview and health --------------------------------------------------------------


async def platform_stats(session: AsyncSession) -> PlatformStats:
    now = _now()
    week_ago, day_ago = now - timedelta(days=7), now - timedelta(days=1)
    return PlatformStats(
        organizations=await _count(session, select(Organization.id)),
        suspended_organizations=await _count(
            session, select(Organization.id).where(Organization.suspended_at.is_not(None))
        ),
        users=await _count(session, select(User.id)),
        active_users=await _count(session, select(User.id).where(User.is_active.is_(True))),
        monitors=await _count(session, select(Monitor.id)),
        active_monitors=await _count(session, select(Monitor.id).where(Monitor.is_active.is_(True))),
        checks_last_24h=await _count(
            session, select(Heartbeat.id).where(Heartbeat.checked_at >= day_ago)
        ),
        open_incidents=await _count(
            session, select(Incident.id).where(Incident.status != RESOLVED)
        ),
        new_organizations_last_7d=await _count(
            session, select(Organization.id).where(Organization.created_at >= week_ago)
        ),
        new_users_last_7d=await _count(
            session, select(User.id).where(User.created_at >= week_ago)
        ),
    )


async def _probe(check: Any) -> str:
    try:
        async with asyncio.timeout(2):
            await check()
    except Exception:  # noqa: BLE001 - any failure means "not reachable"
        return "error"
    return "ok"


async def system_health(session: AsyncSession, redis: Redis) -> SystemHealth:
    now = _now()
    alerts = {
        status: int(count)
        for status, count in await session.execute(
            select(NotificationDelivery.status, func.count()).group_by(NotificationDelivery.status)
        )
    }
    return SystemHealth(
        # Through this request's own connection: the database the API really uses
        database=await _probe(lambda: session.execute(text("SELECT 1"))),
        redis=await _probe(redis.ping),
        last_check_at=await session.scalar(select(func.max(Monitor.last_checked_at))),
        checks_last_5m=await _count(
            session, select(Heartbeat.id).where(Heartbeat.checked_at >= now - timedelta(minutes=5))
        ),
        overdue_monitors=await _count(
            session,
            select(Monitor.id)
            .join(Organization, Organization.id == Monitor.organization_id)
            .where(
                Organization.suspended_at.is_(None),
                Monitor.is_active.is_(True),
                Monitor.next_check_at < now - timedelta(minutes=5),
            ),
        ),
        alerts=alerts,
        failed_alerts_last_24h=await _count(
            session,
            select(NotificationDelivery.id).where(
                NotificationDelivery.status == "failed",
                NotificationDelivery.updated_at >= now - timedelta(days=1),
            ),
        ),
        workers_in_api=get_settings().run_workers_in_api,
    )


# --- organizations ------------------------------------------------------------------------


def _organization_columns() -> Select[Any]:
    members = (
        select(func.count())
        .where(OrganizationMembership.organization_id == Organization.id)
        .correlate(Organization)
        .scalar_subquery()
    )
    monitors = (
        select(func.count())
        .where(Monitor.organization_id == Organization.id)
        .correlate(Organization)
        .scalar_subquery()
    )
    open_incidents = (
        select(func.count())
        .where(Incident.organization_id == Organization.id, Incident.status != RESOLVED)
        .correlate(Organization)
        .scalar_subquery()
    )
    owner_email = (
        select(User.email)
        .join(OrganizationMembership, OrganizationMembership.user_id == User.id)
        .where(
            OrganizationMembership.organization_id == Organization.id,
            OrganizationMembership.role == OWNER,
        )
        .correlate(Organization)
        .limit(1)
        .scalar_subquery()
    )
    return select(Organization, owner_email, members, monitors, open_incidents)


def _organization_out(row: Any) -> AdminOrganization:
    org, owner_email, members, monitors, open_incidents = row
    return AdminOrganization(
        id=org.id,
        name=org.name,
        slug=org.slug,
        owner_email=owner_email,
        members=members,
        monitors=monitors,
        open_incidents=open_incidents,
        suspended=org.suspended_at is not None,
        suspended_at=org.suspended_at,
        suspended_reason=org.suspended_reason,
        created_at=org.created_at,
    )


async def list_organizations(
    session: AsyncSession, *, q: str | None, suspended: bool | None, limit: int, offset: int
) -> tuple[list[AdminOrganization], Page]:
    filters = []
    if q:
        pattern = f"%{q.strip().lower()}%"
        filters.append(or_(func.lower(Organization.name).like(pattern), Organization.slug.like(pattern)))
    if suspended is not None:
        filters.append(
            Organization.suspended_at.is_not(None) if suspended else Organization.suspended_at.is_(None)
        )
    total = await _count(session, select(Organization.id).where(*filters))
    rows = await session.execute(
        _organization_columns()
        .where(*filters)
        .order_by(Organization.created_at.desc(), Organization.id)
        .limit(limit)
        .offset(offset)
    )
    return [_organization_out(r) for r in rows.all()], Page(total=total, limit=limit, offset=offset)


async def _organization(session: AsyncSession, organization_id: UUID) -> Organization:
    org = await session.get(Organization, organization_id)
    if org is None:
        raise APIError(404, "organization_not_found", "Organization not found")
    return org


async def organization_detail(
    session: AsyncSession, organization_id: UUID
) -> AdminOrganizationDetail:
    await _organization(session, organization_id)
    row = (
        await session.execute(_organization_columns().where(Organization.id == organization_id))
    ).one()
    base = _organization_out(row)
    members = await session.execute(
        select(OrganizationMembership, User)
        .join(User, User.id == OrganizationMembership.user_id)
        .where(OrganizationMembership.organization_id == organization_id)
        .order_by(OrganizationMembership.created_at)
    )
    monitors = await session.scalars(
        select(Monitor)
        .where(Monitor.organization_id == organization_id)
        .order_by(Monitor.name, Monitor.id)
        .limit(MAX_LIMIT)
    )
    incidents = await session.scalars(
        select(Incident)
        .where(Incident.organization_id == organization_id)
        .order_by(Incident.started_at.desc())
        .limit(10)
    )
    channel_ids = [
        str(c) for c in (await session.scalars(
            select(NotificationChannel.id).where(NotificationChannel.organization_id == organization_id)
        )).all()
    ]
    alerts: dict[str, int] = {}
    if channel_ids:
        alerts = {
            status: int(count)
            for status, count in await session.execute(
                select(NotificationDelivery.status, func.count())
                .where(NotificationDelivery.channel_id.in_(channel_ids))
                .group_by(NotificationDelivery.status)
            )
        }
    return AdminOrganizationDetail(
        **base.model_dump(),
        member_list=[
            AdminMember(user_id=u.id, email=u.email, full_name=u.full_name, role=m.role, joined_at=m.created_at)
            for m, u in members.all()
        ],
        monitor_list=[
            AdminMonitorSummary(
                id=m.id, name=m.name, type=m.monitor_type, status=m.current_status,
                is_active=m.is_active, last_checked_at=m.last_checked_at,
            )
            for m in monitors.all()
        ],
        recent_incidents=[
            AdminIncidentSummary(
                id=i.id, monitor_id=i.monitor_id, title=i.title, status=i.status,
                started_at=i.started_at, resolved_at=i.resolved_at,
            )
            for i in incidents.all()
        ],
        alerts=alerts,
    )


async def _user_by_email(session: AsyncSession, email: str) -> User:
    user = await session.scalar(select(User).where(User.email == email))
    if user is None:
        raise APIError(404, "user_not_found", "No user has this email")
    return user


async def create_organization(
    session: AsyncSession, data: AdminOrganizationCreate, current: AuthenticatedUser
) -> AdminOrganizationDetail:
    owner = await _user_by_email(session, data.owner_email)
    if not owner.is_active:
        raise APIError(409, "conflict", "The owner's account is deactivated")
    org, _ = await org_service.create_organization(
        session, name=data.name, slug=data.slug, owner=owner
    )
    _record(session, current, "organization.created", "organization", org.id,
            {"name": org.name, "owner_email": owner.email})
    await session.commit()
    return await organization_detail(session, org.id)


async def update_organization(
    session: AsyncSession, organization_id: UUID, data: AdminOrganizationUpdate,
    current: AuthenticatedUser,
) -> AdminOrganizationDetail:
    org = await _organization(session, organization_id)
    sent = sorted(data.model_fields_set)
    if not sent:
        raise APIError(422, "validation_error", "Nothing to update")
    if data.slug is not None and data.slug != org.slug:
        taken = await session.scalar(select(Organization.id).where(Organization.slug == data.slug))
        if taken is not None:
            raise APIError(409, "conflict", "An organization with this slug already exists")
        org.slug = data.slug
    if data.name is not None:
        org.name = data.name
    _record(session, current, "organization.updated", "organization", org.id, {"fields": sent})
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise APIError(409, "conflict", "An organization with this slug already exists") from exc
    return await organization_detail(session, org.id)


async def _forget_status_pages(session: AsyncSession, redis: Redis, organization_id: UUID) -> None:
    """A suspended or deleted client's public pages must vanish now, not in 15 s."""
    slugs = (await session.scalars(
        select(StatusPage.slug).where(StatusPage.organization_id == organization_id)
    )).all()
    if slugs:
        await status_page_cache.forget(redis, *slugs)


async def suspend_organization(
    session: AsyncSession, redis: Redis, organization_id: UUID, reason: str,
    current: AuthenticatedUser,
) -> AdminOrganizationDetail:
    org = await _organization(session, organization_id)
    org.suspended_at = org.suspended_at or _now()
    org.suspended_reason = reason
    _record(session, current, "organization.suspended", "organization", org.id,
            {"name": org.name, "reason": reason})
    await session.commit()
    await _forget_status_pages(session, redis, org.id)
    return await organization_detail(session, org.id)


async def unsuspend_organization(
    session: AsyncSession, redis: Redis, organization_id: UUID, current: AuthenticatedUser
) -> AdminOrganizationDetail:
    org = await _organization(session, organization_id)
    if org.suspended_at is None:
        raise APIError(409, "conflict", "This organization is not suspended")
    now = _now()
    org.suspended_at, org.suspended_reason = None, None
    # Push jobs couldn't report while suspended: start their clocks again, or
    # every push monitor would be "late" at once and send alerts
    await session.execute(
        update(Monitor)
        .where(Monitor.organization_id == org.id, Monitor.monitor_type == "push")
        .values(last_push_at=now, next_check_at=now)
    )
    _record(session, current, "organization.unsuspended", "organization", org.id, {"name": org.name})
    await session.commit()
    await _forget_status_pages(session, redis, org.id)
    return await organization_detail(session, org.id)


async def delete_organization(
    session: AsyncSession, redis: Redis, organization_id: UUID, confirm: str,
    current: AuthenticatedUser,
) -> None:
    org = await _organization(session, organization_id)
    if confirm != org.name:
        raise APIError(422, "validation_error", "Type the organization's exact name to confirm")
    await _forget_status_pages(session, redis, org.id)
    _record(session, current, "organization.deleted", "organization", org.id,
            {"name": org.name, "slug": org.slug})
    await session.delete(org)
    await session.commit()


# --- memberships ---------------------------------------------------------------------------


async def _membership(
    session: AsyncSession, organization_id: UUID, user_id: UUID
) -> OrganizationMembership:
    membership = await session.scalar(
        select(OrganizationMembership).where(
            OrganizationMembership.organization_id == organization_id,
            OrganizationMembership.user_id == user_id,
        )
    )
    if membership is None:
        raise APIError(404, "member_not_found", "This user is not a member of the organization")
    return membership


async def add_member(
    session: AsyncSession, organization_id: UUID, data: MemberAdd, current: AuthenticatedUser
) -> AdminOrganizationDetail:
    org = await _organization(session, organization_id)
    user = await _user_by_email(session, data.email)
    exists = await session.scalar(
        select(OrganizationMembership.id).where(
            OrganizationMembership.organization_id == org.id,
            OrganizationMembership.user_id == user.id,
        )
    )
    if exists is not None:
        raise APIError(409, "conflict", "This user is already a member")
    session.add(OrganizationMembership(organization_id=org.id, user_id=user.id, role=data.role))
    _record(session, current, "member.added", "organization", org.id,
            {"email": user.email, "role": data.role})
    await session.commit()
    return await organization_detail(session, org.id)


async def update_member(
    session: AsyncSession, organization_id: UUID, user_id: UUID, data: MemberUpdate,
    current: AuthenticatedUser,
) -> AdminOrganizationDetail:
    await _organization(session, organization_id)
    membership = await _membership(session, organization_id, user_id)
    if membership.role == OWNER:
        raise APIError(409, "conflict", "Use transfer-ownership to change the owner")
    previous = membership.role
    membership.role = data.role
    _record(session, current, "member.role_changed", "organization", organization_id,
            {"user_id": str(user_id), "from": previous, "to": data.role})
    await session.commit()
    return await organization_detail(session, organization_id)


async def remove_member(
    session: AsyncSession, organization_id: UUID, user_id: UUID, current: AuthenticatedUser
) -> AdminOrganizationDetail:
    await _organization(session, organization_id)
    membership = await _membership(session, organization_id, user_id)
    if membership.role == OWNER:
        raise APIError(409, "conflict", "Transfer ownership before removing the owner")
    await session.delete(membership)
    _record(session, current, "member.removed", "organization", organization_id,
            {"user_id": str(user_id)})
    await session.commit()
    return await organization_detail(session, organization_id)


async def transfer_ownership(
    session: AsyncSession, organization_id: UUID, data: OwnershipTransfer,
    current: AuthenticatedUser,
) -> AdminOrganizationDetail:
    await _organization(session, organization_id)
    new_owner = await _membership(session, organization_id, data.user_id)
    if new_owner.role == OWNER:
        raise APIError(409, "conflict", "This user already owns the organization")
    old_owner = await session.scalar(
        select(OrganizationMembership).where(
            OrganizationMembership.organization_id == organization_id,
            OrganizationMembership.role == OWNER,
        )
    )
    # Only one owner may exist at any moment: demote first, then promote
    if old_owner is not None:
        old_owner.role = "admin"
        await session.flush()
    new_owner.role = OWNER
    _record(session, current, "organization.ownership_transferred", "organization", organization_id,
            {"to_user_id": str(data.user_id),
             "from_user_id": str(old_owner.user_id) if old_owner else None})
    await session.commit()
    return await organization_detail(session, organization_id)


# --- users ---------------------------------------------------------------------------------


def _user_columns() -> Select[Any]:
    organizations = (
        select(func.count())
        .where(OrganizationMembership.user_id == User.id)
        .correlate(User)
        .scalar_subquery()
    )
    last_login = (
        select(func.max(AuthSession.created_at))
        .where(AuthSession.user_id == User.id)
        .correlate(User)
        .scalar_subquery()
    )
    return select(User, organizations, last_login)


def _user_out(row: Any) -> AdminUser:
    user, organizations, last_login = row
    return AdminUser(
        id=user.id, email=user.email, full_name=user.full_name, is_active=user.is_active,
        is_email_verified=user.is_email_verified, is_superuser=user.is_superuser,
        organizations=organizations, last_login_at=last_login, created_at=user.created_at,
    )


async def list_users(
    session: AsyncSession, *, q: str | None, active: bool | None, limit: int, offset: int
) -> tuple[list[AdminUser], Page]:
    filters = []
    if q:
        pattern = f"%{q.strip().lower()}%"
        filters.append(or_(User.email.like(pattern), func.lower(User.full_name).like(pattern)))
    if active is not None:
        filters.append(User.is_active.is_(active))
    total = await _count(session, select(User.id).where(*filters))
    rows = await session.execute(
        _user_columns().where(*filters).order_by(User.created_at.desc(), User.id).limit(limit).offset(offset)
    )
    return [_user_out(r) for r in rows.all()], Page(total=total, limit=limit, offset=offset)


async def _user(session: AsyncSession, user_id: UUID) -> User:
    user = await session.get(User, user_id)
    if user is None:
        raise APIError(404, "user_not_found", "User not found")
    return user


async def user_detail(session: AsyncSession, user_id: UUID) -> AdminUserDetail:
    await _user(session, user_id)
    base = _user_out((await session.execute(_user_columns().where(User.id == user_id))).one())
    memberships = await session.execute(
        select(OrganizationMembership, Organization)
        .join(Organization, Organization.id == OrganizationMembership.organization_id)
        .where(OrganizationMembership.user_id == user_id)
        .order_by(Organization.name)
    )
    return AdminUserDetail(
        **base.model_dump(),
        memberships=[
            AdminUserMembership(organization_id=o.id, name=o.name, role=m.role,
                                suspended=o.suspended_at is not None)
            for m, o in memberships.all()
        ],
    )


async def create_user(
    session: AsyncSession, data: AdminUserCreate, current: AuthenticatedUser
) -> AdminUserDetail:
    if await session.scalar(select(User.id).where(User.email == data.email)) is not None:
        raise APIError(409, "conflict", "A user with this email already exists")
    user = User(
        email=data.email,
        full_name=data.full_name,
        password_hash=hash_password(data.password),
        is_email_verified=data.is_email_verified,
    )
    session.add(user)
    await session.flush()
    _record(session, current, "user.created", "user", user.id, {"email": user.email})
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise APIError(409, "conflict", "A user with this email already exists") from exc
    return await user_detail(session, user.id)


def _protect(current: AuthenticatedUser, user: User, verb: str) -> None:
    """Nobody can lock the platform out: no deactivating or deleting yourself
    or another platform admin through the API."""
    if user.id == current.user.id:
        raise APIError(409, "conflict", f"You can't {verb} your own account")
    if user.is_superuser:
        raise APIError(409, "conflict", f"Platform admins can't {verb} each other here")


async def _log_out_everywhere(session: AsyncSession, user_id: UUID, now: datetime) -> None:
    await session.execute(
        update(AuthSession)
        .where(AuthSession.user_id == user_id, AuthSession.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    await session.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=now)
    )


async def update_user(
    session: AsyncSession, user_id: UUID, data: AdminUserUpdate, current: AuthenticatedUser
) -> AdminUserDetail:
    user = await _user(session, user_id)
    sent = sorted(data.model_fields_set)
    if not sent:
        raise APIError(422, "validation_error", "Nothing to update")
    if data.is_active is not None and data.is_active != user.is_active:
        _protect(current, user, "deactivate" if not data.is_active else "reactivate")
        user.is_active = data.is_active
        if not data.is_active:
            await _log_out_everywhere(session, user.id, _now())
    if data.full_name is not None:
        user.full_name = data.full_name
    if data.is_email_verified is not None:
        user.is_email_verified = data.is_email_verified
    _record(session, current, "user.updated", "user", user.id,
            {"email": user.email, "fields": sent, "is_active": user.is_active})
    await session.commit()
    return await user_detail(session, user.id)


async def delete_user(session: AsyncSession, user_id: UUID, current: AuthenticatedUser) -> None:
    user = await _user(session, user_id)
    _protect(current, user, "delete")
    owned = (await session.scalars(
        select(Organization.name)
        .join(OrganizationMembership, OrganizationMembership.organization_id == Organization.id)
        .where(OrganizationMembership.user_id == user.id, OrganizationMembership.role == OWNER)
    )).all()
    if owned:
        raise APIError(
            409, "conflict",
            "Transfer ownership first. This user owns: " + ", ".join(sorted(owned)),
        )
    _record(session, current, "user.deleted", "user", user.id, {"email": user.email})
    await session.execute(delete(User).where(User.id == user.id))
    await session.commit()


# --- admin activity ------------------------------------------------------------------------


async def list_actions(
    session: AsyncSession, *, before: datetime | None, limit: int
) -> tuple[list[AdminActionOut], datetime | None]:
    stmt = select(AdminAction, User.email).outerjoin(User, User.id == AdminAction.actor_user_id)
    if before is not None:
        stmt = stmt.where(AdminAction.created_at < before)
    rows = (await session.execute(
        stmt.order_by(AdminAction.created_at.desc(), AdminAction.id.desc()).limit(limit + 1)
    )).all()
    entries = [
        AdminActionOut(
            id=a.id, actor_user_id=a.actor_user_id, actor_email=email, action=a.action,
            target_type=a.target_type, target_id=a.target_id, details=a.details,
            request_id=a.request_id,
            created_at=a.created_at if a.created_at.tzinfo else a.created_at.replace(tzinfo=UTC),
        )
        for a, email in rows[:limit]
    ]
    return entries, (entries[-1].created_at if len(rows) > limit else None)
