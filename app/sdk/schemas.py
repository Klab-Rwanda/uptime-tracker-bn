from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field


class SDKEventRequest(BaseModel):
    """An error/exception event sent from a client SDK."""

    project_id: UUID = Field(..., description="Project ID from UpTimeTracker")
    environment: str = Field(default="production", max_length=50)
    app_version: str | None = Field(default=None, max_length=50)
    event_type: str = Field(
        ...,
        description="error, exception, critical, resolved, warning",
    )
    level: str = Field(..., description="error, critical, warning, info")
    message: str = Field(..., min_length=1, max_length=5000)
    exception_type: str | None = Field(default=None, max_length=255)
    stack_trace: str | None = Field(default=None, max_length=10000)
    feature: str | None = Field(default=None, max_length=255)
    context: dict[str, Any] | None = Field(default=None)
    timestamp: datetime


class SDKEventResponse(BaseModel):
    action: str  # "opened", "resolved", "none"
    incident_id: UUID | None = None
    message: str


class SDKEventEnvelope(BaseModel):
    data: SDKEventResponse
