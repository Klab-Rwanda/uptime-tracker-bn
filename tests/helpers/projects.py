"""Monitors now belong to a project with a URL. Tests that only need "some
monitor" get one default project per organization from here."""

from uuid import uuid4

from httpx import AsyncClient

_projects: dict[str, str] = {}  # organization id -> its default project id


async def default_project(
    client: AsyncClient, organization_id: str, headers: dict[str, str], url: str = "https://example.com"
) -> str:
    key = str(organization_id)
    if key not in _projects:
        resp = await client.post(
            "/v1/projects",
            json={"organization_id": key, "name": f"Default {uuid4().hex[:6]}", "url": url},
            headers=headers,
        )
        assert resp.status_code == 201, resp.text
        _projects[key] = resp.json()["data"]["id"]
    return _projects[key]
