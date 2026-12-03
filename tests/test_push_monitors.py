import logging
import secrets
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.errors import APIError
from app.checks.push import grace_for, push_deadline
from app.incidents.dependencies import get_alert_store
from app.main import app
from app.models.heartbeat import Heartbeat
from app.models.monitor import Monitor
from app.push.service import receive_push
from app.services.notifications.sql_store import SqlDeliveryStore
from app.util.config import get_settings
from app.util.database import get_db_session
from app.util.redis import get_redis_client
from app.workers.check_worker import run_due_monitors
from tests.conftest import dispose_test_engine, make_test_engine
from tests.helpers.projects import default_project
from tests.test_status_pages_api import FakeRedis, bearer, create_account, sent_emails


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

    store = SqlDeliveryStore(engine)
    redis = FakeRedis()
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[get_redis_client] = lambda: redis
    app.dependency_overrides[get_alert_store] = lambda: store
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        tag = uuid4().hex[:6]
        owner = await create_account(client, f"owner_{tag}@example.com")
        org = await client.post("/v1/organizations", json={"name": "Acme", "slug": f"acme-{tag}"}, headers=bearer(owner))
        org_id = org.json()["data"]["id"]
        created = await client.post(
            "/v1/monitors",
            json={"organization_id": org_id, "name": "Nightly backup", "type": "push", "target": "backup-job",
                  "interval_seconds": 3600, "retries": 0,
                  "project_id": await default_project(client, org_id, bearer(owner))},
            headers=bearer(owner),
        )
        assert created.status_code == 201, created.text
        yield {"client": client, "sessions": sessions, "store": store, "owner": owner, "org_id": org_id,
               "monitor": created.json()["data"]}
    app.dependency_overrides.clear()
    await dispose_test_engine(engine)
    get_settings.cache_clear()
    get_redis_client.cache_clear()


def token(world) -> str:
    return world["monitor"]["push_token"]


async def beats(world) -> list[Heartbeat]:
    async with world["sessions"]() as s:
        return list((await s.scalars(
            select(Heartbeat).where(Heartbeat.monitor_id == UUID(world["monitor"]["id"])).order_by(Heartbeat.checked_at)
        )).all())


async def monitor(world) -> Monitor:
    async with world["sessions"]() as s:
        return await s.get(Monitor, UUID(world["monitor"]["id"]))


# --- the token -----------------------------------------------------------------------


async def test_push_monitors_get_a_secret_url(world):
    data = world["monitor"]
    assert len(data["push_token"]) >= 40
    assert data["push_path"] == f"/v1/push/{data['push_token']}"
    other = await world["client"].post(
        "/v1/monitors",
        json={"organization_id": world["org_id"], "name": "Site", "type": "http", "target": "https://example.com",
              "project_id": await default_project(world["client"], world["org_id"], bearer(world["owner"]))},
        headers=bearer(world["owner"]),
    )
    assert (other.json()["data"]["push_token"], other.json()["data"]["push_path"]) == (None, None)


# --- receiving pushes -------------------------------------------------------------------


async def test_a_push_records_up(world):
    resp = await world["client"].post(f"/v1/push/{token(world)}")
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["status"] == "up"
    [beat] = await beats(world)
    assert (beat.status, beat.error_message) == ("up", None)
    m = await monitor(world)
    assert m.last_push_at is not None and m.current_status == "up"


async def test_a_failure_report_with_details(world):
    resp = await world["client"].get(f"/v1/push/{token(world)}?status=fail&msg=Disk%20full&duration_ms=8200")
    assert resp.status_code == 200, resp.text
    [beat] = await beats(world)
    assert (beat.status, beat.error_message, beat.response_time_ms) == ("down", "Disk full", 8200)


@pytest.mark.parametrize(
    ("path", "code"),
    [
        ("/v1/push/" + "x" * 43, 404),  # well formed, unknown
        ("/v1/push/short", 404),  # malformed: no database lookup
        ("/v1/push/{token}?status=maybe", 422),
        ("/v1/push/{token}?duration_ms=-5", 422),
    ],
)
async def test_bad_pushes(world, path, code):
    resp = await world["client"].post(path.replace("{token}", token(world)))
    assert resp.status_code == code
    assert await beats(world) == []


async def test_paused_monitors_refuse_pushes(world):
    await world["client"].post(f"/v1/monitors/{world['monitor']['id']}/pause", headers=bearer(world["owner"]))
    assert (await world["client"].post(f"/v1/push/{token(world)}")).status_code == 409


async def test_at_most_one_push_per_second(world):
    now = datetime.now(UTC)
    async with world["sessions"]() as s:
        await receive_push(s, token=token(world), status="up", message=None, duration_ms=None, alerts=None, now=now)
    async with world["sessions"]() as s:
        with pytest.raises(APIError) as info:
            await receive_push(
                s, token=token(world), status="up", message=None, duration_ms=None, alerts=None,
                now=now + timedelta(milliseconds=300),
            )
    assert info.value.status_code == 429


async def test_failed_pushes_open_an_incident(world):
    start = datetime.now(UTC) - timedelta(minutes=10)
    for i in range(3):
        async with world["sessions"]() as s:
            await receive_push(
                s, token=token(world), status="fail", message="Backup failed", duration_ms=None,
                alerts=world["store"], now=start + timedelta(minutes=i),
            )
    incidents = await world["client"].get(f"/v1/incidents?organization_id={world['org_id']}", headers=bearer(world["owner"]))
    assert [i["status"] for i in incidents.json()["data"]] == ["open"]


async def test_the_token_never_reaches_the_logs(world, caplog):
    with caplog.at_level(logging.INFO):
        await world["client"].post(f"/v1/push/{token(world)}")
    # Only the server's own logs ("app.*"); the test's HTTP client logs its URLs too
    server = [r for r in caplog.records if r.name.startswith("app")]
    assert "/v1/push/{token}" in [getattr(r, "path", "") for r in server]
    leaks = [r.name for r in server if token(world) in r.getMessage() + str(getattr(r, "path", ""))]
    assert leaks == []


# --- silence means down --------------------------------------------------------------------


def test_grace_is_20_percent_within_limits():
    assert grace_for(60) == timedelta(seconds=60)  # at least a minute
    assert grace_for(3600) == timedelta(seconds=720)
    assert grace_for(86400) == timedelta(seconds=3600)  # at most an hour


async def set_last_push(world, when):
    async with world["sessions"]() as s:
        m = await s.get(Monitor, UUID(world["monitor"]["id"]))
        m.last_push_at, m.next_check_at = when, when
        await s.commit()


async def test_on_time_stores_nothing_and_waits_for_the_deadline(world):
    now = datetime.now(UTC)
    await set_last_push(world, now - timedelta(minutes=30))  # interval is 1 hour
    await run_due_monitors(world["sessions"], now=now)
    assert await beats(world) == []
    m = await monitor(world)
    assert abs((push_deadline(m) - (m.next_check_at if m.next_check_at.tzinfo else m.next_check_at.replace(tzinfo=UTC))).total_seconds()) < 1


async def test_a_late_job_is_down(world):
    now = datetime.now(UTC)
    await set_last_push(world, now - timedelta(hours=2))  # 1h interval + 12 min grace has passed
    await run_due_monitors(world["sessions"], alerts=world["store"], now=now)
    [beat] = await beats(world)
    assert beat.status == "down"
    assert beat.error_message == "No heartbeat received for 2h"
    assert (await monitor(world)).current_status == "down"


async def test_a_job_that_never_reported_is_down_after_its_first_deadline(world):
    async with world["sessions"]() as s:
        m = await s.get(Monitor, UUID(world["monitor"]["id"]))
        m.created_at = datetime.now(UTC) - timedelta(hours=3)
        m.next_check_at = datetime.now(UTC) - timedelta(minutes=1)
        await s.commit()
    await run_due_monitors(world["sessions"], now=datetime.now(UTC))
    [beat] = await beats(world)
    assert (beat.status, beat.error_message) == ("down", "No heartbeat received yet")
