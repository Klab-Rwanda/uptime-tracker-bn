import secrets
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.main import app
from app.maintenance.models import MaintenanceWindow, MaintenanceWindowMonitor
from app.models.heartbeat import Heartbeat
from app.uptime.schemas import UptimePeriod
from app.uptime.service import period_bounds
from app.util.config import get_settings
from app.util.database import get_db_session
from app.util.redis import get_redis_client
from tests.conftest import dispose_test_engine, make_test_engine
from tests.test_status_pages_api import (
    FakeRedis,
    bearer,
    create_account,
    create_monitor,
    invite,
    sent_emails,
)


@pytest_asyncio.fixture(params=["sqlite", "postgres"])
async def world(request, tmp_path, monkeypatch) -> AsyncIterator[dict]:
    monkeypatch.setenv("JWT_SECRET", secrets.token_urlsafe(48))
    get_settings.cache_clear()
    sent_emails.clear()

    async def fake_send_email(kind: str, *, recipient: str, parameters: dict[str, str]) -> None:
        sent_emails.append((kind, recipient, parameters))

    monkeypatch.setattr("app.auth.service.send_email", fake_send_email)
    monkeypatch.setattr("app.organizations.service.send_email", fake_send_email)
    engine = await make_test_engine(request.param, tmp_path)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def override_session() -> AsyncIterator[AsyncSession]:
        async with sessions() as session:
            yield session

    redis = FakeRedis()
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[get_redis_client] = lambda: redis
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        tag = uuid4().hex[:6]
        owner = await create_account(client, f"owner_{tag}@example.com")
        viewer = await create_account(client, f"viewer_{tag}@example.com")
        outsider = await create_account(client, f"out_{tag}@example.com")
        org = await client.post("/v1/organizations", json={"name": "Acme", "slug": f"acme-{tag}"}, headers=bearer(owner))
        org_id = org.json()["data"]["id"]
        await invite(client, org_id, owner, f"viewer_{tag}@example.com", "viewer", viewer)
        yield {
            "client": client,
            "sessions": sessions,
            "org_id": org_id,
            "owner": owner,
            "viewer": viewer,
            "outsider": outsider,
            "api": await create_monitor(client, org_id, owner, "Customer API"),
            "web": await create_monitor(client, org_id, owner, "Website"),
        }
    app.dependency_overrides.clear()
    await dispose_test_engine(engine)
    get_settings.cache_clear()
    get_redis_client.cache_clear()


def bucket_middle(period: UptimePeriod, index: int) -> datetime:
    start, size, _ = period_bounds(period, datetime.now(UTC))
    return start + size * index + size / 2


async def add(world, key, statuses, at: datetime, response_ms=100) -> None:
    async with world["sessions"]() as s:
        for i, status in enumerate(statuses):
            s.add(Heartbeat(
                monitor_id=UUID(world[key]), status=status, checked_at=at + timedelta(seconds=i),
                response_time_ms=None if status == "down" else response_ms,
            ))
        await s.commit()


async def report(world, key="api", period="24h", who="viewer"):
    resp = await world["client"].get(f"/v1/monitors/{world[key]}/uptime?period={period}", headers=bearer(world[who]))
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


async def org_report(world, period="24h"):
    resp = await world["client"].get(f"/v1/uptime?organization_id={world['org_id']}&period={period}", headers=bearer(world["viewer"]))
    assert resp.status_code == 200, resp.text
    return {m["monitor_id"]: m for m in resp.json()["data"]}


async def test_uptime_and_hourly_buckets(world):
    await add(world, "api", ["up", "up", "up", "down"], bucket_middle(UptimePeriod.DAY, 22), response_ms=120)
    await add(world, "api", ["pending"], bucket_middle(UptimePeriod.DAY, 22))  # not counted
    await add(world, "api", ["down"] * 5, datetime.now(UTC) - timedelta(days=3))  # outside 24h
    await add(world, "web", ["down"] * 5, bucket_middle(UptimePeriod.DAY, 22))  # another monitor

    data = await report(world)
    assert (data["uptime_percent"], data["checks"], data["down"], data["avg_response_time_ms"]) == (75.0, 4, 1, 120)
    assert len(data["buckets"]) == 24
    hour = data["buckets"][22]
    assert (hour["uptime_percent"], hour["checks"], hour["down"]) == (75.0, 4, 1)
    assert all(b["uptime_percent"] is None for i, b in enumerate(data["buckets"]) if i != 22)


async def test_weekly_and_monthly_buckets_are_days(world):
    await add(world, "api", ["up", "down"], bucket_middle(UptimePeriod.WEEK, 5))
    week = await report(world, period="7d")
    assert len(week["buckets"]) == 7
    assert week["buckets"][5]["checks"] == 2
    assert week["buckets"][0]["start"].endswith("T00:00:00Z")
    month = await report(world, period="30d")
    assert (len(month["buckets"]), month["checks"], month["uptime_percent"]) == (30, 2, 50.0)


async def test_maintenance_is_not_downtime(world):
    at = bucket_middle(UptimePeriod.DAY, 20)
    await add(world, "api", ["up", "up"], bucket_middle(UptimePeriod.DAY, 18))
    await add(world, "api", ["down", "down", "down"], at)  # during planned work
    async with world["sessions"]() as s:
        s.add(MaintenanceWindow(
            organization_id=UUID(world["org_id"]), name="Upgrade",
            starts_at=at - timedelta(minutes=5), ends_at=at + timedelta(minutes=5),
            monitors=[MaintenanceWindowMonitor(monitor_id=UUID(world["api"]))],
        ))
        # A second, overlapping window must not take the same checks out twice
        s.add(MaintenanceWindow(
            organization_id=UUID(world["org_id"]), name="Overlap",
            starts_at=at - timedelta(minutes=2), ends_at=at + timedelta(minutes=8),
            monitors=[MaintenanceWindowMonitor(monitor_id=UUID(world["api"]))],
        ))
        await s.commit()

    data = await report(world)
    assert (data["uptime_percent"], data["checks"], data["down"]) == (100.0, 2, 0)
    assert (await org_report(world))[world["api"]]["checks"] == 2


async def test_organization_report_matches_each_monitor(world):
    await add(world, "api", ["up"] * 9 + ["down"], bucket_middle(UptimePeriod.DAY, 10), response_ms=200)
    everyone = await org_report(world)
    assert set(everyone) == {world["api"], world["web"]}
    api, single = everyone[world["api"]], await report(world)
    for field in ("uptime_percent", "checks", "down", "avg_response_time_ms"):
        assert api[field] == single[field]
    assert api["uptime_percent"] == 90.0
    assert everyone[world["web"]]["uptime_percent"] is None  # never checked


async def test_access(world):
    client = world["client"]
    outsider = bearer(world["outsider"])
    resp = await client.get(f"/v1/monitors/{world['api']}/uptime", headers=outsider)
    assert (resp.status_code, resp.json()["error"]["code"]) == (404, "monitor_not_found")
    assert (await client.get(f"/v1/uptime?organization_id={world['org_id']}", headers=outsider)).status_code == 404
    assert (await client.get(f"/v1/monitors/{uuid4()}/uptime", headers=bearer(world["viewer"]))).status_code == 404

    key = await client.post(
        "/v1/api-keys",
        json={"organization_id": world["org_id"], "name": "k", "scopes": ["status_pages:read"]},
        headers=bearer(world["owner"]),
    )
    headers = {"Authorization": f"Bearer {key.json()['data']['key']}"}
    assert (await client.get(f"/v1/monitors/{world['api']}/uptime", headers=headers)).status_code == 403


@pytest.mark.parametrize("period", ["1h", "week", "365d"])
async def test_unknown_periods_are_refused(world, period):
    resp = await world["client"].get(f"/v1/monitors/{world['api']}/uptime?period={period}", headers=bearer(world["viewer"]))
    assert resp.status_code == 422
