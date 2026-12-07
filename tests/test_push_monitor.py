import secrets
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.main import app
from app.notification_channels.crypto import ChannelCipher
from app.notification_channels.dependencies import get_channel_cipher
from app.util.config import get_settings
from app.util.database import Base, get_db_session
from app.util.redis import get_redis_client
from tests.helpers.projects import default_project

pytestmark = pytest.mark.asyncio

sent_emails: list[tuple[str, str, dict[str, str]]] = []


class FakeRedis:
    async def eval(self, *_: object) -> int:
        return 1

    async def publish(self, *_: object) -> None:
        pass


@pytest_asyncio.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncClient]:
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setenv("JWT_SECRET", secrets.token_urlsafe(48))
    monkeypatch.setenv("APP_FRONTEND_URL", "https://app.example.test")
    get_settings.cache_clear()
    sent_emails.clear()

    async def fake_send_email(kind: str, *, recipient: str, parameters: dict[str, str]) -> None:
        sent_emails.append((kind, recipient, parameters))

    monkeypatch.setattr("app.auth.service.send_email", fake_send_email)
    monkeypatch.setattr("app.organizations.service.send_email", fake_send_email)

    engine = create_async_engine(
        "sqlite+aiosqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def override_session() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[get_redis_client] = lambda: FakeRedis()
    test_cipher = ChannelCipher([Fernet.generate_key().decode()])
    app.dependency_overrides[get_channel_cipher] = lambda: test_cipher

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c

    app.dependency_overrides.clear()
    await engine.dispose()
    get_settings.cache_clear()
    get_redis_client.cache_clear()


async def _register_and_login(client: AsyncClient, email: str) -> dict[str, str]:
    await client.post(
        "/v1/auth/register",
        json={"email": email, "password": "StrongPassword123!", "full_name": "Test"},
    )
    _, _, params = next(m for m in reversed(sent_emails) if m[1] == email and m[0] == "otp_code")
    await client.post("/v1/auth/verify-email", json={"email": email, "code": params["otp_code"]})
    resp = await client.post("/v1/auth/login", json={"email": email, "password": "StrongPassword123!"})
    return resp.json()["data"]


async def test_create_push_monitor_returns_token(client: AsyncClient) -> None:
    tokens = await _register_and_login(client, "push_owner@example.com")
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    org_resp = await client.post(
        "/v1/organizations",
        json={"name": "Push Org", "slug": "push-org"},
        headers=headers,
    )
    assert org_resp.status_code == 201
    org_id = org_resp.json()["data"]["id"]

    monitor_resp = await client.post(
        "/v1/monitors",
        json={"organization_id": org_id, "name": "Cron Job", "type": "push",
              "project_id": await default_project(client, org_id, headers)},
        headers=headers,
    )
    assert monitor_resp.status_code == 201
    data = monitor_resp.json()["data"]
    assert data["type"] == "push"
    assert data["push_token"] is not None
    assert len(data["push_token"]) > 10
    assert data["push_path"] == f"/v1/push/{data['push_token']}"
    assert data["heartbeat_url"] == f"http://test{data['push_path']}"


async def test_push_ping_records_heartbeat(client: AsyncClient) -> None:
    tokens = await _register_and_login(client, "push_ping@example.com")
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    org_resp = await client.post(
        "/v1/organizations",
        json={"name": "Ping Org", "slug": "ping-org"},
        headers=headers,
    )
    org_id = org_resp.json()["data"]["id"]

    monitor_resp = await client.post(
        "/v1/monitors",
        json={"organization_id": org_id, "name": "Worker Heartbeat", "type": "push",
              "project_id": await default_project(client, org_id, headers)},
        headers=headers,
    )
    push_token = monitor_resp.json()["data"]["push_token"]
    monitor_id = monitor_resp.json()["data"]["id"]

    ping_resp = await client.post(f"/v1/push/{push_token}")
    assert ping_resp.status_code == 200
    body = ping_resp.json()
    assert body["data"]["ok"] is True
    assert body["data"]["monitor_id"] == monitor_id


async def test_push_ping_unknown_token_returns_404(client: AsyncClient) -> None:
    resp = await client.post(f"/v1/push/{secrets.token_urlsafe(32)}")
    assert resp.status_code == 404
