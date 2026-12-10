import ipaddress
import re
import secrets
from datetime import datetime
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, Field, field_validator, model_validator

MonitorType = Literal["http", "https", "tcp", "dns", "push"]

HOSTNAME = re.compile(r"^(?=.{1,253}$)([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$")


def clean_tcp_host(host: str) -> str:
    """A TCP host: an IPv4 or IPv6 address, or a hostname. Raises ValueError."""
    host = host.strip().strip("[]")
    if not host:
        raise ValueError("TCP host is required")
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass
    if ":" in host:
        raise ValueError("Give only the host in target; the port goes in port")
    if not HOSTNAME.match(host):
        raise ValueError("Host must be an IP address or a hostname")
    return host.lower()


def tcp_target(host: str, port: int) -> str:
    host = clean_tcp_host(host)
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def split_tcp_target(target: str) -> tuple[str, int]:
    """("db.acme.com", 5432) from "db.acme.com:5432" (or "[::1]:5432")."""
    if ":" not in target:
        raise ValueError("TCP target must be formatted as host:port")
    host, port_str = target.strip().rsplit(":", 1)
    try:
        port = int(port_str)
    except ValueError:
        raise ValueError("TCP target port must be between 1 and 65535") from None
    if not (1 <= port <= 65535):
        raise ValueError("TCP target port must be between 1 and 65535")
    return clean_tcp_host(host), port


def check_target(monitor_type: str, target: str) -> str:
    """The target for this type of monitor, or ValueError. Shared by typed-in
    targets and the ones derived from a project's URL."""
    target = target.strip()
    if not target:
        raise ValueError("Target is required")
    if monitor_type in ("http", "https"):
        parsed = urlsplit(target)
        if parsed.scheme not in ("http", "https"):
            raise ValueError("Target must be a valid HTTP or HTTPS URL")
        if not parsed.netloc:
            raise ValueError("Target URL must include a host")
    elif monitor_type == "tcp":
        target = tcp_target(*split_tcp_target(target))
    elif monitor_type == "dns" and ("://" in target or "/" in target):
        raise ValueError("DNS target must be a valid hostname or domain")
    return target


class MonitorSettings(BaseModel):
    """How a monitor is checked: shared by single and batch creation."""

    interval_seconds: int = Field(default=60, ge=10, le=86400)
    timeout_seconds: int = Field(default=10, ge=1, le=120)
    retries: int = Field(default=2, ge=0, le=10)
    retry_interval_seconds: int = Field(default=30, ge=5, le=3600)
    method: str | None = Field(default="GET", max_length=10)
    accepted_status_codes: list[int] | None = None
    expected_keyword: str | None = None
    regions: list[str] | None = None
    notification_channel_ids: list[str] | None = None

    @field_validator("method")
    @classmethod
    def normalize_method(cls, value: str | None) -> str | None:
        if value is None:
            return "GET"
        cleaned = value.strip().upper()
        if cleaned not in ("GET", "POST", "HEAD", "PUT", "PATCH", "DELETE", "OPTIONS"):
            raise ValueError("Invalid HTTP method")
        return cleaned


class MonitorCreate(MonitorSettings):
    """One monitor. It must belong to a project of the organization, and the
    project must have a URL. Leave `target` out to derive it from that URL
    (host:port for tcp, so give `port`); push monitors get a token instead."""

    organization_id: UUID
    project_id: UUID
    name: str = Field(min_length=1, max_length=255)
    type: MonitorType
    target: str = Field(default="", max_length=2048)
    port: int | None = Field(default=None, ge=1, le=65535)
    host: str | None = Field(default=None, max_length=255)

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Monitor name cannot be blank")
        return cleaned

    @model_validator(mode="after")
    def validate_target(self) -> "MonitorCreate":
        if self.type == "push":
            self.target = secrets.token_urlsafe(32)
            return self
        if self.host and self.host.strip():
            if self.type != "tcp" or self.port is None:
                raise ValueError("A host needs a tcp monitor with a port")
            self.target = tcp_target(self.host, self.port)
        if self.target.strip():  # typed in: check it now; else derived later
            self.target = check_target(self.type, self.target)
        return self


class MonitorBatchItem(MonitorSettings):
    """One monitor of a batch. Its target comes from the project URL, except a
    tcp monitor's host, which can be chosen with `target` (or `host`).
    "sdk" is the same as "push": the app reports heartbeats itself."""

    type: Literal["http", "https", "tcp", "dns", "push", "sdk"]
    name: str | None = Field(default=None, min_length=1, max_length=255)
    port: int | None = Field(default=None, ge=1, le=65535)
    host: str | None = Field(default=None, max_length=255)
    target: str | None = Field(
        default=None,
        max_length=255,
        description="tcp only: the hostname or IP address to check. Leave out to use the project URL's host",
    )

    @field_validator("type")
    @classmethod
    def sdk_is_push(cls, value: str) -> str:
        return "push" if value == "sdk" else value

    @model_validator(mode="after")
    def tcp_needs_a_port(self) -> "MonitorBatchItem":
        if self.type != "tcp":
            if self.port is not None or self.host:
                raise ValueError("Only tcp monitors take a port or a host")
            self.target = None  # other types always follow the project URL
            return self
        if self.port is None:
            raise ValueError("A tcp monitor needs a port")
        chosen = {clean_tcp_host(value) for value in (self.target, self.host) if value and value.strip()}
        if len(chosen) > 1:
            raise ValueError("target and host name different hosts: send only one")
        self.host = chosen.pop() if chosen else None  # None: the project URL's host
        self.target = None
        return self


class MonitorBatchCreate(BaseModel):
    """Several monitors for one project, created together or not at all."""

    organization_id: UUID
    project_id: UUID
    monitors: list[MonitorBatchItem] = Field(min_length=1, max_length=10)

    @model_validator(mode="after")
    def no_duplicates(self) -> "MonitorBatchCreate":
        seen: set[tuple[str, int | None]] = set()
        for item in self.monitors:
            key = (item.type, item.port)
            if key in seen:
                what = f"tcp port {item.port}" if item.type == "tcp" else item.type
                raise ValueError(f"The batch asks for {what} twice")
            seen.add(key)
        return self


class MonitorBatchEnvelope(BaseModel):
    data: list["MonitorResponse"]


class MonitorUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    project_id: UUID | None = None
    target: str | None = Field(default=None, min_length=1)
    method: str | None = Field(default=None, max_length=10)
    interval_seconds: int | None = Field(default=None, ge=10, le=86400)
    timeout_seconds: int | None = Field(default=None, ge=1, le=120)
    retries: int | None = Field(default=None, ge=0, le=10)
    retry_interval_seconds: int | None = Field(default=None, ge=5, le=3600)
    accepted_status_codes: list[int] | None = None
    expected_keyword: str | None = None
    regions: list[str] | None = None
    notification_channel_ids: list[str] | None = None
    active: bool | None = None

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Monitor name cannot be blank")
        return cleaned

    @field_validator("method")
    @classmethod
    def normalize_method(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip().upper()
        if cleaned not in ("GET", "POST", "HEAD", "PUT", "PATCH", "DELETE", "OPTIONS"):
            raise ValueError("Invalid HTTP method")
        return cleaned


class MonitorResponse(BaseModel):
    id: UUID
    organization_id: UUID
    project_id: UUID | None = None
    name: str
    type: str
    target: str
    method: str | None = None
    status: str
    interval_seconds: int
    timeout_seconds: int
    retries: int
    retry_interval_seconds: int
    accepted_status_codes: list[int] | None = None
    expected_keyword: str | None = None
    regions: list[str] | None = None
    notification_channel_ids: list[str] | None = None
    is_active: bool
    push_token: str | None = None
    # Push monitors: the job calls POST or GET <API address><push_path>
    push_path: str | None = None
    heartbeat_url: str | None = None
    created_at: datetime
    updated_at: datetime


class MonitorEnvelope(BaseModel):
    data: MonitorResponse


class MonitorListEnvelope(BaseModel):
    data: list[MonitorResponse]


class MonitorStatusResponse(BaseModel):
    id: UUID
    status: str
    is_active: bool


class MonitorStatusEnvelope(BaseModel):
    data: MonitorStatusResponse


class MonitorTestResponse(BaseModel):
    monitor_id: UUID
    status: str
    message: str
    response_time_ms: int | None = None
    checked_at: datetime | None = None


class MonitorTestEnvelope(BaseModel):
    data: MonitorTestResponse


class MonitorStatsResponse(BaseModel):
    total_monitors: int
    status_counts: dict[str, int]
    last_refreshed: datetime | None = None


class MonitorStatsEnvelope(BaseModel):
    data: MonitorStatsResponse


class StatusValuesResponse(BaseModel):
    values: list[str]
    labels: dict[str, str]


class StatusValuesEnvelope(BaseModel):
    data: StatusValuesResponse


MonitorBatchEnvelope.model_rebuild()  # MonitorResponse is defined above it only now
