from datetime import datetime
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, Field, field_validator, model_validator

MAX_URL_LENGTH = 2048


def clean_site_url(value: str | None) -> str | None:
    """A project's site: an absolute http(s) URL with a host. Empty means none."""
    if value is None:
        return None
    url = value.strip()
    if not url:
        return None
    if len(url) > MAX_URL_LENGTH:
        raise ValueError(f"url must be at most {MAX_URL_LENGTH} characters")
    if any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise ValueError("url must not contain spaces or control characters")
    try:
        parts = urlsplit(url)
        _ = parts.port  # reading it raises ValueError for a bad port
    except ValueError:
        raise ValueError("url is not a valid URL") from None
    if parts.scheme not in ("http", "https"):
        raise ValueError("url must start with http:// or https://")
    if not parts.hostname:
        raise ValueError("url must include a host, e.g. https://shop.example.com")
    if parts.username or parts.password:
        raise ValueError("url must not contain a user name or password")
    return url


class ProjectCreate(BaseModel):
    organization_id: UUID
    name: str = Field(min_length=1, max_length=255)
    url: str | None = Field(default=None, max_length=MAX_URL_LENGTH)

    @field_validator("url")
    @classmethod
    def check_url(cls, value: str | None) -> str | None:
        return clean_site_url(value)

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("Project name cannot be blank")
        return normalized


class ProjectUpdate(BaseModel):
    """Only the fields that are sent change. "url": null removes the URL."""

    name: str | None = Field(default=None, min_length=1, max_length=255)
    url: str | None = Field(default=None, max_length=MAX_URL_LENGTH)

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError("Project name cannot be blank")
        return normalized

    @field_validator("url")
    @classmethod
    def check_url(cls, value: str | None) -> str | None:
        return clean_site_url(value)

    @model_validator(mode="after")
    def check_something_changes(self) -> "ProjectUpdate":
        if not self.model_fields_set:
            raise ValueError("Nothing to update")
        if "name" in self.model_fields_set and self.name is None:
            raise ValueError("name cannot be null")
        return self


class ProjectResponse(BaseModel):
    id: UUID
    organization_id: UUID
    name: str
    url: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class ProjectEnvelope(BaseModel):
    data: ProjectResponse


class ProjectListEnvelope(BaseModel):
    data: list[ProjectResponse]
