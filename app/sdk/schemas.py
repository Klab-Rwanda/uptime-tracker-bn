from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field, field_validator


class SDKEventRequest(BaseModel):
    project_id: UUID
    environment: str = Field(default="production", max_length=50)
    app_version: str | None = Field(default=None, max_length=50)
    event_type: str = Field(min_length=1, max_length=50)
    level: str = Field(min_length=1, max_length=50)
    message: str = Field(min_length=1, max_length=5000)
    exception_type: str | None = Field(default=None, max_length=255)
    stack_trace: str | None = Field(default=None, max_length=10000)
    feature: str | None = Field(default=None, max_length=255)
    context: dict[str, Any] | None = None
    timestamp: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))

    @field_validator("message")
    @classmethod
    def message_must_not_be_blank(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("message cannot be blank")
        return cleaned


class SDKEventBatchRequest(BaseModel):
    events: list[SDKEventRequest] = Field(min_length=1, max_length=100)


class SDKEventResponse(BaseModel):
    action: Literal["opened", "resolved", "none"]
    incident_id: UUID | None = None
    event_id: UUID | None = None
    message: str


class SDKEventBatchEnvelope(BaseModel):
    data: list[SDKEventResponse]


class SDKEventLogResponse(BaseModel):
    id: UUID
    organization_id: UUID
    project_id: UUID
    incident_id: UUID | None = None
    environment: str
    app_version: str | None = None
    event_type: str
    level: str
    message: str
    exception_type: str | None = None
    stack_trace: str | None = None
    feature: str | None = None
    context: dict[str, Any] | None = None
    timestamp: datetime
    created_at: datetime


class SDKEventLogListMeta(BaseModel):
    next_cursor: str | None = None


class SDKEventLogEnvelope(BaseModel):
    data: SDKEventLogResponse


class SDKEventLogListEnvelope(BaseModel):
    data: list[SDKEventLogResponse]
    meta: SDKEventLogListMeta
