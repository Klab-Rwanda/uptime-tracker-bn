import secrets
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.incidents.dependencies import get_alert_store
from app.main import app
from app.notification_channels.crypto import get_cipher
from app.services.notifications.delivery import InMemoryDeliveryStore
from app.util.config import get_settings
from app.util.database import get_db_session
from app.util.redis import get_redis_client
from tests.conftest import dispose_test_engine, make_test_engine
from tests.test_api_key_scopes import call, make_key
from tests.test_status_pages_api import FakeRedis, bearer, create_account, sent_emails


@pytest_asyncio.fixture(params=["sqlite", "postgres"])
async def sdk_world(
    request: pytest.FixtureRequest, tmp_path: object, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[dict]:
    monkeypatch.setenv("JWT_SECRET", secrets.token_urlsafe(48))
    monkeypatch.setenv("CHANNEL_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    get_settings.cache_clear()
    get_cipher.cache_clear()
    sent_emails.clear()

    async def fake_send_email(
        kind: str, *, recipient: str, parameters: dict[str, str]
    ) -> None:
        sent_emails.append((kind, recipient, parameters))

    monkeypatch.setattr("app.auth.service.send_email", fake_send_email)
    monkeypatch.setattr("app.organizations.service.send_email", fake_send_email)

    engine = await make_test_engine(request.param, tmp_path)  # type: ignore[arg-type]
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def override_session() -> AsyncIterator[AsyncSession]:
        async with sessions() as session:
            yield session

    redis = FakeRedis()
    alert_store = InMemoryDeliveryStore()
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[get_redis_client] = lambda: redis
    app.dependency_overrides[get_alert_store] = lambda: alert_store

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        tag = uuid4().hex[:6]
        owner = await create_account(client, f"owner_{tag}@example.com")
        org = await client.post(
            "/v1/organizations",
            json={"name": "Acme", "slug": f"acme-{tag}"},
            headers=bearer(owner),
        )
        other = await client.post(
            "/v1/organizations",
            json={"name": "Secret Co", "slug": f"secret-{tag}"},
            headers=bearer(owner),
        )
        org_id = org.json()["data"]["id"]
        project = await client.post(
            "/v1/projects",
            json={
                "organization_id": org_id,
                "name": "Web",
                "url": "https://example.com",
            },
            headers=bearer(owner),
        )
        assert project.status_code == 201, project.text
        yield {
            "client": client,
            "sessions": sessions,
            "alert_store": alert_store,
            "owner": owner,
            "org_id": org_id,
            "other_org": other.json()["data"]["id"],
            "project": project.json()["data"]["id"],
        }

    app.dependency_overrides.clear()
    await dispose_test_engine(engine)
    get_settings.cache_clear()
    get_cipher.cache_clear()
    get_redis_client.cache_clear()


@pytest.mark.asyncio
async def test_sdk_events_persist_full_logs_and_link_to_incidents(
    sdk_world: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def publish_event(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr("app.sdk.service.publish_event", publish_event)
    sdk_key = await make_key(sdk_world, ["sdk:write"])
    t1 = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
    t2 = t1 + timedelta(minutes=1)
    t3 = t1 + timedelta(minutes=2)
    t4 = t1 + timedelta(minutes=3)

    batch_resp = await call(
        sdk_world,
        sdk_key,
        "POST",
        "/v1/sdk/events",
        {
            "events": [
                {
                    "project_id": sdk_world["project"],
                    "environment": "production",
                    "app_version": "2.4.1",
                    "event_type": "warning",
                    "level": "warning",
                    "message": "Cache miss rate elevated",
                    "feature": "catalog",
                    "context": {"miss_rate": 0.42},
                    "timestamp": t1.isoformat(),
                },
                {
                    "project_id": sdk_world["project"],
                    "environment": "production",
                    "app_version": "2.4.1",
                    "event_type": "error",
                    "level": "error",
                    "message": "Database connection refused",
                    "exception_type": "ConnectionRefusedError",
                    "stack_trace": "Error: Database connection refused\n    at db.ts:14",
                    "feature": "checkout",
                    "context": {"host": "db-primary", "attempt": 1},
                    "timestamp": t2.isoformat(),
                },
                {
                    "project_id": sdk_world["project"],
                    "environment": "production",
                    "app_version": "2.4.1",
                    "event_type": "exception",
                    "level": "critical",
                    "message": "Second error while incident open",
                    "exception_type": "TimeoutError",
                    "stack_trace": "TimeoutError: Second error\n    at api.ts:88",
                    "feature": "checkout",
                    "context": {"attempt": 2},
                    "timestamp": t3.isoformat(),
                },
            ]
        },
    )
    assert batch_resp.status_code == 200, batch_resp.text
    results = batch_resp.json()["data"]
    assert [r["action"] for r in results] == ["none", "opened", "none"]
    incident_id = results[1]["incident_id"]
    assert incident_id is not None
    assert results[2]["incident_id"] == incident_id
    assert all(r["event_id"] for r in results)

    resolved_resp = await call(
        sdk_world,
        sdk_key,
        "POST",
        "/v1/sdk/events",
        {
            "events": [
                {
                    "project_id": sdk_world["project"],
                    "event_type": "resolved",
                    "level": "info",
                    "message": "Database recovered",
                    "timestamp": t4.isoformat(),
                }
            ]
        },
    )
    assert resolved_resp.status_code == 200, resolved_resp.text
    assert resolved_resp.json()["data"][0]["action"] == "resolved"

    logs_resp = await sdk_world["client"].get(
        f"/v1/projects/{sdk_world['project']}/logs?limit=2",
        headers=bearer(sdk_world["owner"]),
    )
    assert logs_resp.status_code == 200, logs_resp.text
    page1 = logs_resp.json()
    assert len(page1["data"]) == 2
    assert page1["meta"]["next_cursor"] is not None
    assert [item["message"] for item in page1["data"]] == [
        "Database recovered",
        "Second error while incident open",
    ]
    assert page1["data"][1]["stack_trace"] == "TimeoutError: Second error\n    at api.ts:88"
    assert page1["data"][1]["context"] == {"attempt": 2}
    assert page1["data"][1]["incident_id"] == incident_id

    page2_resp = await sdk_world["client"].get(
        f"/v1/projects/{sdk_world['project']}/logs?limit=2&cursor={page1['meta']['next_cursor']}",
        headers=bearer(sdk_world["owner"]),
    )
    assert page2_resp.status_code == 200, page2_resp.text
    page2 = page2_resp.json()
    assert page2["meta"]["next_cursor"] is None
    assert [item["message"] for item in page2["data"]] == [
        "Database connection refused",
        "Cache miss rate elevated",
    ]
    assert page2["data"][0]["app_version"] == "2.4.1"
    assert page2["data"][0]["environment"] == "production"
    assert page2["data"][1]["incident_id"] is None

    inc_logs_resp = await sdk_world["client"].get(
        f"/v1/sdk/events?incident_id={incident_id}&level=error",
        headers=bearer(sdk_world["owner"]),
    )
    assert inc_logs_resp.status_code == 200, inc_logs_resp.text
    assert [e["message"] for e in inc_logs_resp.json()["data"]] == [
        "Database connection refused"
    ]

    detail_resp = await sdk_world["client"].get(
        f"/v1/sdk/events/{results[1]['event_id']}",
        headers=bearer(sdk_world["owner"]),
    )
    assert detail_resp.status_code == 200, detail_resp.text
    assert detail_resp.json()["data"]["exception_type"] == "ConnectionRefusedError"

    incidents_resp = await sdk_world["client"].get(
        f"/v1/incidents?organization_id={sdk_world['org_id']}&project_id={sdk_world['project']}",
        headers=bearer(sdk_world["owner"]),
    )
    assert incidents_resp.status_code == 200, incidents_resp.text
    assert [i["id"] for i in incidents_resp.json()["data"]] == [incident_id]
    assert UUID(incidents_resp.json()["data"][0]["id"]) == UUID(incident_id)


@pytest.mark.asyncio
async def test_sdk_logs_enforce_scopes_and_tenant_isolation(
    sdk_world: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def publish_event(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr("app.sdk.service.publish_event", publish_event)
    sdk_key = await make_key(sdk_world, ["sdk:write"])
    read_key = await make_key(sdk_world, ["projects:read"])

    await call(
        sdk_world,
        sdk_key,
        "POST",
        "/v1/sdk/events",
        {
            "events": [
                {
                    "project_id": sdk_world["project"],
                    "event_type": "error",
                    "level": "error",
                    "message": "Tenant A failure",
                }
            ]
        },
    )

    denied = await call(
        sdk_world,
        sdk_key,
        "GET",
        f"/v1/projects/{sdk_world['project']}/logs",
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "insufficient_scope"

    allowed = await call(
        sdk_world,
        read_key,
        "GET",
        f"/v1/projects/{sdk_world['project']}/logs",
    )
    assert allowed.status_code == 200
    assert len(allowed.json()["data"]) == 1

    missing = await sdk_world["client"].get(
        f"/v1/projects/{uuid4()}/logs",
        headers=bearer(sdk_world["owner"]),
    )
    assert missing.status_code == 404

    other_proj = await sdk_world["client"].post(
        "/v1/projects",
        json={"organization_id": sdk_world["other_org"], "name": "Other"},
        headers=bearer(sdk_world["owner"]),
    )
    other_proj_id = other_proj.json()["data"]["id"]
    foreign_key_resp = await call(
        sdk_world,
        read_key,
        "GET",
        f"/v1/projects/{other_proj_id}/logs",
    )
    assert foreign_key_resp.status_code == 404
