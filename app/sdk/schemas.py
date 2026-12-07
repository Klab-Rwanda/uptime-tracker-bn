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
    message: str


class SDKEventBatchEnvelope(BaseModel):
    data: list[SDKEventResponse]
