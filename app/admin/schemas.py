from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.organizations.schemas import OrganizationCreate

MemberRole = Literal["admin", "editor", "viewer"]  # "owner" only via transfer


def _clean(value: str, what: str) -> str:
    cleaned = " ".join(value.split())
    if not cleaned:
        raise ValueError(f"{what} cannot be blank")
    return cleaned


class Page(BaseModel):
    total: int
    limit: int
    offset: int


# --- overview and health ---------------------------------------------------------


class PlatformStats(BaseModel):
    organizations: int
    suspended_organizations: int
    users: int
    active_users: int
    monitors: int
    active_monitors: int
    checks_last_24h: int
    open_incidents: int
    new_organizations_last_7d: int
    new_users_last_7d: int


class SystemHealth(BaseModel):
    database: str
    redis: str
    last_check_at: datetime | None  # the newest check anywhere: is the worker running?
    checks_last_5m: int
    overdue_monitors: int  # due over 5 minutes ago: the worker is behind or stopped
    alerts: dict[str, int]  # deliveries by status
    failed_alerts_last_24h: int
    workers_in_api: bool


# --- organizations (clients) ----------------------------------------------------------


class AdminOrganization(BaseModel):
    id: UUID
    name: str
    slug: str | None
    owner_email: str | None
    members: int
    monitors: int
    open_incidents: int
    suspended: bool
    suspended_at: datetime | None
    suspended_reason: str | None
    created_at: datetime


class AdminMember(BaseModel):
    user_id: UUID
    email: str
    full_name: str
    role: str
    joined_at: datetime


class AdminMonitorSummary(BaseModel):
    id: UUID
    name: str
    type: str
    status: str
    is_active: bool
    last_checked_at: datetime | None


class AdminIncidentSummary(BaseModel):
    id: UUID
    monitor_id: UUID
    title: str
    status: str
    started_at: datetime
    resolved_at: datetime | None


class AdminOrganizationDetail(AdminOrganization):
    member_list: list[AdminMember]
    monitor_list: list[AdminMonitorSummary]
    recent_incidents: list[AdminIncidentSummary]
    alerts: dict[str, int]


class AdminOrganizationCreate(OrganizationCreate):
    model_config = ConfigDict(extra="forbid")

    owner_email: EmailStr  # an existing user becomes the owner

    @field_validator("owner_email")
    @classmethod
    def lower(cls, value: str) -> str:
        return str(value).strip().lower()


class AdminOrganizationUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=120)
    slug: str | None = Field(default=None, min_length=1, max_length=120)

    @field_validator("name")
    @classmethod
    def check_name(cls, value: str | None) -> str | None:
        return None if value is None else _clean(value, "Name")

    @field_validator("slug")
    @classmethod
    def check_slug(cls, value: str | None) -> str | None:
        return None if value is None else _clean(value, "Slug").lower()


class SuspendRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=500)

    @field_validator("reason")
    @classmethod
    def check_reason(cls, value: str) -> str:
        return _clean(value, "Reason")


class MemberAdd(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: EmailStr
    role: MemberRole

    @field_validator("email")
    @classmethod
    def lower(cls, value: str) -> str:
        return str(value).strip().lower()


class MemberUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: MemberRole


class OwnershipTransfer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: UUID


# --- users -------------------------------------------------------------------------


class AdminUser(BaseModel):
    id: UUID
    email: str
    full_name: str
    is_active: bool
    is_email_verified: bool
    is_superuser: bool
    organizations: int
    last_login_at: datetime | None
    created_at: datetime


class AdminUserMembership(BaseModel):
    organization_id: UUID
    name: str
    role: str
    suspended: bool


class AdminUserDetail(AdminUser):
    memberships: list[AdminUserMembership]


class AdminUserCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: EmailStr
    full_name: str = Field(min_length=1, max_length=255)
    password: str = Field(min_length=12, max_length=128)
    is_email_verified: bool = True

    @field_validator("email")
    @classmethod
    def lower(cls, value: str) -> str:
        return str(value).strip().lower()

    @field_validator("full_name")
    @classmethod
    def check_name(cls, value: str) -> str:
        return _clean(value, "Name")


class AdminUserUpdate(BaseModel):
    """is_superuser is deliberately missing: it is only ever set in the database."""

    model_config = ConfigDict(extra="forbid")

    full_name: str | None = Field(default=None, min_length=1, max_length=255)
    is_active: bool | None = None
    is_email_verified: bool | None = None

    @field_validator("full_name")
    @classmethod
    def check_name(cls, value: str | None) -> str | None:
        return None if value is None else _clean(value, "Name")


# --- admin activity ------------------------------------------------------------------


class AdminActionOut(BaseModel):
    id: UUID
    actor_user_id: UUID | None
    actor_email: str | None
    action: str
    target_type: str
    target_id: UUID | None
    details: dict[str, Any]
    request_id: str | None
    created_at: datetime


# --- envelopes ------------------------------------------------------------------------


class StatsEnvelope(BaseModel):
    data: PlatformStats


class HealthEnvelope(BaseModel):
    data: SystemHealth


class OrganizationListEnvelope(BaseModel):
    data: list[AdminOrganization]
    meta: Page


class OrganizationEnvelope(BaseModel):
    data: AdminOrganizationDetail


class UserListEnvelope(BaseModel):
    data: list[AdminUser]
    meta: Page


class UserEnvelope(BaseModel):
    data: AdminUserDetail


class ActionListEnvelope(BaseModel):
    data: list[AdminActionOut]
    next_before: datetime | None
